"""The hosted portal (Starlette, ASGI). Deploy ``prism_ledger.portal.app:app``.

Every response carries a strict CSP and security headers. Browser sessions are opaque
server-side sessions (only a hash is stored); member data is read in a transaction as
``ledger_user`` with the member's claims, so Postgres decides what each request may see.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import html
import json
import re
import secrets
import time
import zlib
from datetime import date, datetime, timezone
from importlib import resources
from urllib.parse import urlencode

from starlette.applications import Starlette
from starlette.concurrency import run_in_threadpool
from starlette.requests import Request
from starlette.responses import HTMLResponse, RedirectResponse, Response
from starlette.routing import Route

from .. import ingest
from . import config as _config
from . import data, supabase
from .db import DB

MAX_BODY = 4_500_000          # Vercel's request limit
MAX_INFLATED = 50_000_000     # gzip bombs stop here
CODE_ALPHABET = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"
TOKEN = re.compile(r"^plt_([0-9a-f]{24})_([A-Za-z0-9_-]{32,64})$")
UUID = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$")
MESSAGES = {  # the only texts a redirect can ask a page to show
    "check-email": "Check your email for a link to confirm your address.",
    "reset-sent": "If an account exists for that email, a reset link is on its way.",
    "signed-out": "You are signed out.",
    "bad-login": "Email or password is incorrect, or the email is not confirmed yet.",
    "bad-captcha": "Please complete the check and try again.",
    "expired": "That link has expired. Try again.",
    "confirmed": "Your email is confirmed. Sign in to continue.",
    "other-browser": "Open the reset link in the browser where you asked for it, or ask for a new one.",
    "session-ended": "Your session ended. Sign in again.",
    "password-set": "Your password is updated.",
    "weak-password": "Use at least 12 characters, with letters and numbers.",
    "error": "Something went wrong. Try again.",
    "mfa-failed": "That code did not match. Try again.",
    "mfa-enrol-failed": "That code did not match. Delete the 100xPrism entry you just added to your "
                        "authenticator app, then scan the new code below.",
}
APP_PAGES = ("/", "/work", "/spend", "/ai", "/machines", "/connect", "/account", "/admin/members",
             "/admin/allowlist", "/admin/audit")
VIEW_AUDIT_SECONDS = 1800


def web_file(name: str) -> bytes:
    return resources.files("prism_ledger").joinpath("web", name).read_bytes()


def _hash(value: str) -> str:
    return hashlib.sha256(value.encode()).hexdigest()


def csp(turnstile: bool = False) -> str:
    cf = " https://challenges.cloudflare.com" if turnstile else ""
    return ("default-src 'none'; script-src 'self'" + cf + "; style-src 'self'; connect-src 'self'; "
            "img-src 'self' data:; font-src 'self'; frame-src" + (cf or " 'none'") + "; object-src 'none'; "
            "base-uri 'none'; form-action 'self'; frame-ancestors 'none'" +
            ("" if turnstile else "; require-trusted-types-for 'script'; trusted-types prism"))


class Portal:
    def __init__(self, cfg: _config.Config, db: DB | None = None, auth: supabase.Auth | None = None):
        self.cfg = cfg
        self.db = db or DB(cfg.database_url)
        self.auth = auth or supabase.Auth(cfg.supabase_url, cfg.supabase_key)
        self.cache = data.Cache()
        self.viewed: dict = {}
        self.cookie = "__Host-prism_session" if cfg.secure else "prism_session"
        self.form_cookie = "__Host-prism_form" if cfg.secure else "prism_form"
        self.pkce_cookie = "__Host-prism_pkce" if cfg.secure else "prism_pkce"
        self.reset_cookie = "__Host-prism_reset" if cfg.secure else "prism_reset"

    def reset_mark(self, email: str) -> str:
        """Binds a password-reset link to the browser that asked for it (and to that email)."""
        return hmac.new(self.cfg.token_pepper.encode(), b"reset:" + email.strip().lower().encode(),
                        hashlib.sha256).hexdigest()

    # ------------------------------------------------------------------ plumbing
    def headers(self, response: Response, turnstile: bool = False, cache: bool = False) -> Response:
        h = response.headers
        h["Content-Security-Policy"] = csp(turnstile)
        # Not "no-referrer": with it browsers send "Origin: null" on form posts, which same_origin refuses.
        h["Referrer-Policy"] = "same-origin"
        h["X-Content-Type-Options"] = "nosniff"
        h["X-Frame-Options"] = "DENY"
        h["Cross-Origin-Opener-Policy"] = "same-origin"
        h["Permissions-Policy"] = "camera=(), microphone=(), geolocation=(), payment=()"
        if self.cfg.secure:
            h["Strict-Transport-Security"] = "max-age=63072000; includeSubDomains"
        if not cache:
            h["Cache-Control"] = "no-store"
        return response

    def json(self, body, status: int = 200) -> Response:
        text = json.dumps(body, default=_json_default, separators=(",", ":"))
        return self.headers(Response(text, status_code=status, media_type="application/json"))

    def error(self, status: int, code: str) -> Response:
        return self.json({"error": code}, status)

    def redirect(self, to: str, status: int = 303) -> Response:
        return self.headers(RedirectResponse(to, status_code=status))

    def ip(self, request: Request) -> str:
        if self.cfg.trust_proxy:
            for name in ("x-vercel-forwarded-for", "x-real-ip"):  # set by the platform, not the client
                if request.headers.get(name):
                    return request.headers[name].split(",")[0].strip()[:64]
            forwarded = request.headers.get("x-forwarded-for", "")
            if forwarded:  # the rightmost entry is the one the trusted proxy added
                return forwarded.split(",")[-1].strip()[:64]
        return (request.client.host if request.client else "")[:64]

    def set_cookie(self, response: Response, name: str, value: str, max_age: int) -> None:
        response.set_cookie(name, value, max_age=max_age, path="/", secure=self.cfg.secure, httponly=True,
                            samesite="lax")

    def clear_cookie(self, response: Response, name: str) -> None:
        response.delete_cookie(name, path="/", secure=self.cfg.secure, httponly=True, samesite="lax")

    def same_origin(self, request: Request) -> bool:
        origin = request.headers.get("origin")
        return origin is not None and origin.rstrip("/") == self.cfg.base_url

    async def body(self, request: Request, limit: int = MAX_BODY):
        """JSON body, optionally gzip; bounded before and after inflating."""
        if int(request.headers.get("content-length") or 0) > limit:
            return None, self.error(413, "too_large")
        raw = b""
        async for chunk in request.stream():
            raw += chunk
            if len(raw) > limit:
                return None, self.error(413, "too_large")
        if request.headers.get("content-encoding") == "gzip":
            inflater = zlib.decompressobj(16 + zlib.MAX_WBITS)
            try:
                raw = inflater.decompress(raw, MAX_INFLATED)
            except zlib.error:
                return None, self.error(400, "bad_gzip")
            if inflater.unconsumed_tail:
                return None, self.error(413, "too_large")
        try:
            return json.loads(raw or b"{}"), None
        except ValueError:
            return None, self.error(400, "bad_json")

    # ------------------------------------------------------------------ pages
    def page(self, name: str, request: Request | None = None, turnstile: bool = False, **values) -> Response:
        text = web_file(name).decode()
        values.setdefault("message", MESSAGES.get(request.query_params.get("m", ""), "") if request else "")
        values.setdefault("site_key", self.cfg.turnstile_site_key)
        values.setdefault("version", _version())
        for key, value in values.items():
            text = text.replace("{{" + key + "}}", html.escape(str(value), quote=True))
        response = self.headers(HTMLResponse(text), turnstile=turnstile)
        return response

    def form_page(self, name: str, request: Request) -> Response:
        token = secrets.token_urlsafe(24)
        response = self.page(name, request, turnstile=bool(self.cfg.turnstile_site_key), form=token,
                             captcha="on" if self.cfg.turnstile_site_key else "off")
        self.set_cookie(response, self.form_cookie, token, 3600)
        return response

    def form_ok(self, request: Request, form) -> bool:
        cookie = request.cookies.get(self.form_cookie, "")
        return self.same_origin(request) and bool(cookie) and hmac.compare_digest(cookie, str(form.get("form", "")))

    # ------------------------------------------------------------------ sessions
    def session(self, request: Request):
        token = request.cookies.get(self.cookie)
        if not token:
            return None
        with self.db.login() as pg:
            row = pg.execute("SELECT * FROM ledger.session_get(%s, make_interval(mins => %s))",
                             (_hash(token), self.cfg.idle_minutes)).fetchone()
        if row is None:
            return None
        uid, aal, csrf, email, role, status = row
        return {"token": token, "uid": str(uid), "aal": aal, "csrf": csrf, "email": email, "role": role,
                "status": status, "admin": role == "admin" and aal == "aal2"}

    def start_session(self, tokens: dict) -> tuple[Response, dict]:
        """After Supabase verified a sign-in: membership, a portal session, and where to go next."""
        access = tokens["access_token"]
        user = self.auth.user(access)  # confirm the user with Supabase itself
        ident = supabase.identity(user)
        aal = supabase.claims(access).get("aal", "aal1")
        with self.db.login() as pg:
            role, status = pg.execute("SELECT * FROM ledger.ensure_member(%s, %s, %s, %s, %s)",
                                      (ident["id"], ident["email"], ident["verified"], ident["provider"],
                                       ident["hd"])).fetchone()
            token = secrets.token_urlsafe(32)
            pg.execute("SELECT ledger.session_create(%s, %s, %s, %s, %s, %s, make_interval(hours => %s))",
                       (_hash(token), ident["id"], aal, secrets.token_urlsafe(24), access, tokens.get("refresh_token"),
                        self.cfg.session_hours))
        to = "/" if status == "active" else "/pending" if status == "pending" else "/suspended"
        if status == "active" and role == "admin" and aal != "aal2":
            to = "/mfa"
        response = self.redirect(to)
        self.set_cookie(response, self.cookie, token, self.cfg.session_hours * 3600)
        return response, {"role": role, "status": status}

    def guard_page(self, request: Request):
        s = self.session(request)
        if s is None:
            return None, self.redirect("/sign-in?m=session-ended" if request.cookies.get(self.cookie) else "/sign-in")
        if s["status"] == "pending":
            return None, self.redirect("/pending")
        if s["status"] != "active":
            return None, self.redirect("/suspended")
        return s, None

    def guard_api(self, request: Request, write: bool = False, admin: bool = False):
        s = self.session(request)
        if s is None:
            return None, self.error(401, "signed_out")
        if s["status"] != "active":
            return None, self.error(403, s["status"])
        if write and not (self.same_origin(request)
                          and hmac.compare_digest(request.headers.get("x-csrf-token", ""), s["csrf"])):
            return None, self.error(403, "csrf")
        if admin and not s["admin"]:
            return None, self.error(403, "admin_only" if s["role"] != "admin" else "needs_mfa")
        return s, None

    def scope(self, request: Request, s: dict):
        """``me`` (default), ``all`` or a member id; anything but ``me`` needs an admin with 2FA."""
        scope = request.query_params.get("scope", "me")
        if scope == "me":
            return None, None
        if scope != "all" and not UUID.match(scope):
            return None, self.error(400, "bad_scope")
        if not s["admin"]:
            return None, self.error(403, "admin_only")
        return scope, None

    def audit_view(self, pg, s: dict, scope: str | None):
        """Record an admin view; returns the key to mark once the transaction has committed."""
        if scope is None:
            return None
        key = (s["token"], scope)
        if time.monotonic() - self.viewed.get(key, -1e9) > VIEW_AUDIT_SECONDS:
            pg.execute("SELECT ledger.audit_admin_view(%s)", (scope,))
            return key
        return None

    def mark_viewed(self, key) -> None:
        if key is not None:
            self.viewed[key] = time.monotonic()


def _json_default(value):
    from decimal import Decimal
    if isinstance(value, Decimal):
        return float(value)
    if isinstance(value, (datetime, date)):
        return value.isoformat()
    return str(value)


def _version() -> str:
    from importlib.metadata import PackageNotFoundError, version
    try:
        return version("prism-ledger")
    except PackageNotFoundError:
        return "dev"


def _days(request: Request):
    value = request.query_params.get("days", "30")
    if value == "all":
        return None
    days = int(value)
    if not 1 <= days <= 3650:
        raise ValueError("days")
    return days


def _user_code() -> str:
    raw = "".join(secrets.choice(CODE_ALPHABET) for _ in range(8))
    return f"{raw[:4]}-{raw[4:]}"


def _password_ok(password: str) -> bool:
    return len(password) >= 12 and any(c.isalpha() for c in password) and any(c.isdigit() for c in password)


def build(cfg: _config.Config | None = None, db: DB | None = None, auth: supabase.Auth | None = None) -> Starlette:
    P = Portal(cfg or _config.load(), db, auth)

    async def run(fn, *args, **kwargs):
        return await run_in_threadpool(fn, *args, **kwargs)

    # ---------------------------------------------------------------- public pages and sign-in
    async def healthz(request):
        return P.json({"service": "prism-ledger-portal", "ok": True, "version": _version()})

    async def static(request):
        name = request.path_params["name"]
        if not re.match(r"^[a-z0-9-]+(/[a-z0-9-]+)*\.(js|css|svg)$", name):
            return P.error(404, "not_found")
        try:
            body = await run(web_file, "static/" + name)
        except (FileNotFoundError, IsADirectoryError, OSError):
            return P.error(404, "not_found")
        kind = {"js": "text/javascript", "css": "text/css", "svg": "image/svg+xml"}[name.rsplit(".", 1)[1]]
        response = P.headers(Response(body, media_type=kind), cache=True)
        response.headers["Cache-Control"] = "public, max-age=31536000, immutable"
        # Vercel's edge keeps a copy near the visitor; every deployment starts with an empty one.
        response.headers["Vercel-CDN-Cache-Control"] = "max-age=31536000"
        return response

    async def sign_in(request):
        return P.form_page("signin.html", request)

    async def sign_up(request):
        return P.form_page("signup.html", request)

    async def reset_page(request):
        return P.form_page("reset.html", request)

    async def password_login(request):
        form = await request.form()
        if not P.form_ok(request, form):
            return P.redirect("/sign-in?m=error")
        try:
            tokens = await run(P.auth.password, str(form.get("email", "")).strip(), str(form.get("password", "")),
                               form.get("cf-turnstile-response"))
        except supabase.AuthError as exc:
            return P.redirect("/sign-in?m=" + ("bad-captcha" if "captcha" in exc.code else "bad-login"))
        response, _ = await run(P.start_session, tokens)
        return response

    async def sign_up_post(request):
        form = await request.form()
        if not P.form_ok(request, form):
            return P.redirect("/sign-up?m=error")
        password = str(form.get("password", ""))
        if not _password_ok(password):
            return P.redirect("/sign-up?m=weak-password")
        try:
            await run(P.auth.sign_up, str(form.get("email", "")).strip(), password, form.get("cf-turnstile-response"),
                      f"{P.cfg.base_url}/auth/confirm")
        except supabase.AuthError as exc:
            if "captcha" in exc.code:
                return P.redirect("/sign-up?m=bad-captcha")
            if "weak" in exc.code:
                return P.redirect("/sign-up?m=weak-password")
        return P.redirect("/sign-in?m=check-email")  # the same answer whether or not the email exists

    async def reset_post(request):
        form = await request.form()
        if not P.form_ok(request, form):
            return P.redirect("/reset-password?m=error")
        email = str(form.get("email", "")).strip()
        try:
            await run(P.auth.recover, email, form.get("cf-turnstile-response"), f"{P.cfg.base_url}/auth/confirm")
        except supabase.AuthError as exc:
            if "captcha" in exc.code:
                return P.redirect("/reset-password?m=bad-captcha")
        response = P.redirect("/sign-in?m=reset-sent")
        P.set_cookie(response, P.reset_cookie, P.reset_mark(email), 3600)
        return response

    async def confirm(request):
        """Email links (Supabase template: {{ .SiteURL }}/auth/confirm?token_hash={{ .TokenHash }}&type=…)."""
        kind = request.query_params.get("type", "")
        token_hash = request.query_params.get("token_hash", "")
        if kind not in ("email", "signup", "recovery") or not token_hash:
            return P.redirect("/sign-in?m=expired")
        if kind == "recovery" and not request.cookies.get(P.reset_cookie):
            return P.redirect("/sign-in?m=other-browser")  # before the link is used up
        try:
            tokens = await run(P.auth.verify, token_hash, kind)
        except supabase.AuthError:
            return P.redirect("/sign-in?m=expired")
        if kind != "recovery":
            # Confirming an address never signs anyone in: a link someone else sent cannot put this
            # browser into their account (and a machine approved here would upload to it).
            return P.redirect("/sign-in?m=confirmed")
        user = await run(P.auth.user, tokens["access_token"])
        if not hmac.compare_digest(request.cookies.get(P.reset_cookie, ""), P.reset_mark(user.get("email") or "")):
            await run(P.auth.logout, tokens["access_token"])
            return P.redirect("/sign-in?m=other-browser")
        response, state = await run(P.start_session, tokens)
        P.clear_cookie(response, P.reset_cookie)
        if state["status"] == "active":
            response.headers["location"] = "/new-password"
        return response

    async def new_password_page(request):
        s, denied = await run(P.guard_page, request)
        if denied:
            return denied
        return P.page("newpassword.html", request, csrf=s["csrf"])

    async def new_password(request):
        form = await request.form()
        s, denied = await run(P.guard_page, request)
        if denied:
            return denied
        if not (P.same_origin(request) and hmac.compare_digest(str(form.get("csrf", "")), s["csrf"])):
            return P.redirect("/new-password?m=error")
        password = str(form.get("password", ""))
        if not _password_ok(password):
            return P.redirect("/new-password?m=weak-password")

        def change():
            with P.db.login() as pg:
                access = pg.execute("SELECT access FROM ledger.session_tokens(%s)", (_hash(s["token"]),)).fetchone()
            P.auth.set_password(access[0], password)

        try:
            await run(change)
        except supabase.AuthError:
            return P.redirect("/new-password?m=weak-password")
        return P.redirect("/?m=password-set")

    async def google(request):
        verifier = secrets.token_urlsafe(48)
        challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
        response = P.redirect(P.auth.authorize_url("google", f"{P.cfg.base_url}/auth/callback", challenge), 302)
        P.set_cookie(response, P.pkce_cookie, verifier, 600)
        return response

    async def callback(request):
        verifier = request.cookies.get(P.pkce_cookie)
        code = request.query_params.get("code")
        if not verifier or not code:
            return P.redirect("/sign-in?m=expired")
        try:
            tokens = await run(P.auth.exchange, code, verifier)
        except supabase.AuthError:
            return P.redirect("/sign-in?m=expired")
        response, _ = await run(P.start_session, tokens)
        P.clear_cookie(response, P.pkce_cookie)
        return response

    async def logout(request):
        form = await request.form()
        s = await run(P.session, request)
        if s and P.same_origin(request) and hmac.compare_digest(str(form.get("csrf", "")), s["csrf"]):
            def end():
                with P.db.login() as pg:
                    row = pg.execute("SELECT access FROM ledger.session_tokens(%s)", (_hash(s["token"]),)).fetchone()
                    pg.execute("SELECT ledger.session_delete(%s)", (_hash(s["token"]),))
                if row and row[0]:
                    P.auth.logout(row[0])
            await run(end)
        response = P.redirect("/sign-in?m=signed-out")
        P.clear_cookie(response, P.cookie)
        response.headers["Clear-Site-Data"] = '"cache", "storage"'
        return response

    async def mfa_page(request):
        s = await run(P.session, request)
        if s is None or s["status"] != "active":
            return P.redirect("/sign-in")
        if s["aal"] == "aal2":
            return P.redirect("/")

        def prepare():
            with P.db.login() as pg:
                access = pg.execute("SELECT access FROM ledger.session_tokens(%s)", (_hash(s["token"]),)).fetchone()[0]
            user = P.auth.user(access)
            factors = supabase.identity(user)["totp"]
            if factors:
                return {"factor": factors[0], "qr": "", "secret": "", "enrol": "off"}
            enrolled = P.auth.enroll(access, user)
            totp = enrolled.get("totp") or {}
            values = {"factor": enrolled["id"], "qr": supabase.qr_image(totp.get("qr_code", "")),
                      "secret": totp.get("secret", ""), "enrol": "on"}
            if request.query_params.get("m") == "mfa-failed":  # the code scanned before no longer works
                values["message"] = MESSAGES["mfa-enrol-failed"]
            return values

        try:
            values = await run(prepare)
        except supabase.AuthError:
            return P.redirect("/sign-in?m=session-ended")
        return P.page("mfa.html", request, csrf=s["csrf"], **values)

    async def mfa_verify(request):
        form = await request.form()
        s = await run(P.session, request)
        if s is None:
            return P.redirect("/sign-in?m=session-ended" if request.cookies.get(P.cookie) else "/sign-in")
        if not (P.same_origin(request) and hmac.compare_digest(str(form.get("csrf", "")), s["csrf"])):
            return P.redirect("/sign-in?m=error")

        def verify():
            with P.db.login() as pg:
                access = pg.execute("SELECT access FROM ledger.session_tokens(%s)", (_hash(s["token"]),)).fetchone()[0]
            factor = str(form.get("factor", ""))
            challenge = P.auth.challenge(access, factor)
            tokens = P.auth.verify_factor(access, factor, challenge["id"], re.sub(r"\D", "", str(form.get("code", ""))))
            aal = supabase.claims(tokens["access_token"]).get("aal", "aal1")
            with P.db.login() as pg:
                pg.execute("SELECT ledger.session_update(%s, %s, %s, %s)",
                           (_hash(s["token"]), aal, tokens["access_token"], tokens.get("refresh_token")))
            return aal

        try:
            aal = await run(verify)
        except (supabase.AuthError, KeyError, TypeError):
            return P.redirect("/mfa?m=mfa-failed")
        return P.redirect("/" if aal == "aal2" else "/mfa?m=mfa-failed")

    async def status_page(request):
        s = await run(P.session, request)
        if s is None:
            return P.redirect("/sign-in")
        if s["status"] == "active":
            return P.redirect("/")
        name = "pending.html" if s["status"] == "pending" else "suspended.html"
        return P.page(name, request, email=s["email"], csrf=s["csrf"], status=s["status"])

    async def app_page(request):
        s, denied = await run(P.guard_page, request)
        if denied:
            return denied
        if request.url.path.startswith("/admin") and s["role"] == "admin" and s["aal"] != "aal2":
            return P.redirect("/mfa")
        return P.page("app.html", request)

    # ---------------------------------------------------------------- member APIs
    async def me(request):
        s, denied = await run(P.guard_api, request)
        if denied:
            return denied
        return P.json({"mode": "hosted", "csrf": s["csrf"], "user": {
            "id": s["uid"], "email": s["email"], "role": s["role"], "status": s["status"], "aal": s["aal"]},
            "admin": s["admin"], "needs_mfa": s["role"] == "admin" and s["aal"] != "aal2"})

    def _read(request, s, scope, fn, *args):
        with P.db.member(s["uid"], s["aal"], scope) as pg:
            viewed = P.audit_view(pg, s, scope)
            key = (s["uid"], scope, fn.__name__, args, data.version(pg))
            cached = P.cache.get(key)
            if cached is None:
                cached = P.cache.put(key, fn(pg, *args))
        P.mark_viewed(viewed)  # only after the audit row committed
        return {**cached, "viewing": scope or "me"}

    async def summary(request):
        s, denied = await run(P.guard_api, request)
        if denied:
            return denied
        scope, denied = P.scope(request, s)
        if denied:
            return denied
        try:
            days = _days(request)
        except ValueError:
            return P.error(400, "bad_days")
        repo = request.query_params.get("repo") or None
        return P.json(await run(_read, request, s, scope, data.summary, days, repo))

    async def sessions(request):
        s, denied = await run(P.guard_api, request)
        if denied:
            return denied
        scope, denied = P.scope(request, s)
        if denied:
            return denied
        try:
            days = _days(request)
        except ValueError:
            return P.error(400, "bad_days")
        project = request.query_params.get("project") or None
        return P.json(await run(_read, request, s, scope, data.sessions, days, project))

    async def machines(request):
        s, denied = await run(P.guard_api, request)
        if denied:
            return denied
        scope, denied = P.scope(request, s)
        if denied:
            return denied

        def load():
            with P.db.member(s["uid"], s["aal"], scope) as pg:
                viewed = P.audit_view(pg, s, scope)
                devices = [dict(zip(("id", "owner", "name", "os", "cli_version", "created_at", "last_used_at",
                                     "last_ip", "revoked_at"), r, strict=True)) for r in pg.execute(
                    """SELECT id, user_id::text, name, os, cli_version, created_at, last_used_at, last_ip, revoked_at
                       FROM ledger.devices ORDER BY created_at DESC""")]
                wanted = s["uid"] if scope is None else None if scope == "all" else scope
                if wanted is not None:  # one person's machines: theirs only, as audited
                    devices = [d for d in devices if d["owner"] == wanted]
                seen = [dict(zip(("owner", "host", "source", "last_seen"), r, strict=True)) for r in pg.execute(
                    """SELECT owner_id::text, host, source, max(last_seen) FROM ledger.sources_seen
                       GROUP BY 1, 2, 3 ORDER BY 4 DESC""")]
            P.mark_viewed(viewed)
            return {"devices": devices, "uploads": seen, "viewing": scope or "me"}

        return P.json(await run(load))

    async def machine_update(request):
        s, denied = await run(P.guard_api, request, True)
        if denied:
            return denied
        body, bad = await P.body(request, 10_000)
        if bad:
            return bad

        def update():
            with P.db.member(s["uid"], s["aal"]) as pg:
                return pg.execute("SELECT ledger.device_update(%s, %s, %s)",
                                  (request.path_params["id"], body.get("name"), bool(body.get("revoke")))).fetchone()[0]

        return P.json({"ok": True}) if await run(update) else P.error(404, "not_found")

    async def views_of_me(request):
        s, denied = await run(P.guard_api, request)
        if denied:
            return denied

        def load():
            with P.db.member(s["uid"], s["aal"]) as pg:
                return [{"at": str(at), "scope": target} for at, target in pg.execute(
                    """SELECT at, target FROM ledger.audit WHERE action = 'admin.view'
                       AND (target = %s OR target = 'all') ORDER BY id DESC LIMIT 200""", (s["uid"],))]

        return P.json({"views": await run(load)})

    # ---------------------------------------------------------------- admin APIs
    async def members(request):
        s, denied = await run(P.guard_api, request, admin=True)
        if denied:
            return denied

        def load():
            with P.db.member(s["uid"], s["aal"], "all") as pg:
                rows = pg.execute("""SELECT m.user_id::text, m.email, m.provider, m.role, m.status, m.requested_at,
                                            m.decided_at,
                                            (SELECT count(*) FROM ledger.devices d
                                              WHERE d.user_id = m.user_id AND d.revoked_at IS NULL),
                                            (SELECT max(last_seen) FROM ledger.sources_seen s WHERE s.owner_id = m.user_id)
                                     FROM ledger.members m ORDER BY m.status = 'pending' DESC, m.requested_at""")
                cols = ("id", "email", "provider", "role", "status", "requested_at", "decided_at", "machines",
                        "last_upload")
                return [dict(zip(cols, r, strict=True)) for r in rows]

        return P.json({"members": await run(load)})

    async def member_update(request):
        s, denied = await run(P.guard_api, request, True, True)
        if denied:
            return denied
        body, bad = await P.body(request, 10_000)
        if bad:
            return bad
        target = request.path_params["uid"]
        if not UUID.match(target) or body.get("role") not in ("user", "admin") or body.get("status") not in (
                "pending", "active", "declined", "suspended"):
            return P.error(400, "bad_request")

        def update():
            import psycopg
            try:
                with P.db.member(s["uid"], s["aal"]) as pg:
                    pg.execute("SELECT ledger.admin_set_member(%s, %s, %s)", (target, body["role"], body["status"]))
            except psycopg.errors.CheckViolation:
                return "last_admin"
            except psycopg.errors.NoDataFound:
                return "not_found"
            return None

        problem = await run(update)
        return P.error(409 if problem == "last_admin" else 404, problem) if problem else P.json({"ok": True})

    async def member_delete(request):
        s, denied = await run(P.guard_api, request, True, True)
        if denied:
            return denied
        target = request.path_params["uid"]
        if not UUID.match(target):
            return P.error(400, "bad_request")

        def delete():
            import psycopg
            try:
                with P.db.member(s["uid"], s["aal"]) as pg:
                    pg.execute("SELECT ledger.delete_member_data(%s)", (target,))
            except psycopg.errors.CheckViolation:
                return False
            return True

        return P.json({"ok": True}) if await run(delete) else P.error(409, "cannot_delete_self")

    async def allowlist(request):
        write = request.method == "POST"
        s, denied = await run(P.guard_api, request, write, True)
        if denied:
            return denied
        body = {}
        if write:
            body, bad = await P.body(request, 10_000)
            if bad:
                return bad
            if body.get("kind") not in ("email", "domain") or not isinstance(body.get("value"), str) or not (
                    3 <= len(body["value"]) <= 254):
                return P.error(400, "bad_request")

        def go():
            with P.db.member(s["uid"], s["aal"]) as pg:
                if write:
                    pg.execute("SELECT ledger.admin_allow(%s, %s, %s)", (body["kind"], body["value"],
                                                                         body.get("allow", True) is not False))
                return [{"kind": k, "value": v, "added_at": str(at)} for k, v, at in pg.execute(
                    "SELECT kind, value, added_at FROM ledger.allowed_emails ORDER BY kind, value")]

        return P.json({"allowed": await run(go)})

    async def audit(request):
        s, denied = await run(P.guard_api, request, admin=True)
        if denied:
            return denied

        def load():
            with P.db.member(s["uid"], s["aal"]) as pg:
                rows = pg.execute("""SELECT a.id, a.at, a.action, a.target, a.detail, m.email FROM ledger.audit a
                                     LEFT JOIN ledger.members m ON m.user_id = a.actor ORDER BY a.id DESC LIMIT 500""")
                return [dict(zip(("id", "at", "action", "target", "detail", "actor"), r, strict=True)) for r in rows]

        return P.json({"audit": await run(load)})

    # ---------------------------------------------------------------- machine sign-in
    async def device_request(request):
        body, bad = await P.body(request, 10_000)
        if bad:
            return bad
        mode = body.get("mode")
        port = body.get("port")
        if mode not in ("loopback", "device") or not isinstance(body.get("verifier_hash"), str) or not re.match(
                r"^[0-9a-f]{64}$", body["verifier_hash"]) or not isinstance(body.get("machine"), str) or not (
                1 <= len(body["machine"]) <= 100):
            return P.error(400, "bad_request")
        if mode == "loopback" and not (isinstance(port, int) and 1024 <= port <= 65535):
            return P.error(400, "bad_port")
        rid, code = secrets.token_urlsafe(18), _user_code()

        def create():
            import psycopg
            try:
                with P.db.login() as pg:
                    pg.execute("SELECT ledger.device_request_create(%s, %s, %s, %s, %s, %s, %s, %s, %s, '10 minutes')",
                               (rid, mode, body["verifier_hash"], code, body["machine"], str(body.get("os") or "")[:60],
                                str(body.get("cli_version") or "")[:40], P.ip(request),
                                port if mode == "loopback" else None))
            except psycopg.errors.ConfigurationLimitExceeded:
                return False
            return True

        if not await run(create):
            return P.error(429, "too_many_requests")
        out = {"id": rid, "user_code": code, "expires_in": 600}
        if mode == "loopback":
            out["approve_url"] = f"{P.cfg.base_url}/connect?{urlencode({'request': rid})}"
        return P.json(out)

    async def device_show(request):
        s, denied = await run(P.guard_api, request)
        if denied:
            return denied
        rid, code = request.query_params.get("request"), request.query_params.get("code")

        def show():
            with P.db.member(s["uid"], s["aal"]) as pg:
                row = pg.execute("SELECT * FROM ledger.device_request_show(%s, %s)", (rid, code)).fetchone()
            if row is None:
                return None
            cols = ("id", "mode", "user_code", "machine", "os", "cli_version", "ip", "requested_at", "expires_at",
                    "decision", "port")
            out = dict(zip(cols, row, strict=True))
            out.pop("port")
            out["expired"] = out["expires_at"] < datetime.now(timezone.utc)
            # A request from another network may be someone else's machine asking to upload into this
            # account (a code sent to you to type in): the page warns before you approve.
            out["same_network"] = bool(out["ip"]) and out["ip"] == P.ip(request)
            return out

        shown = await run(show)
        return P.json(shown) if shown else P.error(404, "not_found")

    async def device_decide(request):
        s, denied = await run(P.guard_api, request, True)
        if denied:
            return denied
        body, bad = await P.body(request, 10_000)
        if bad:
            return bad
        rid, approve = str(body.get("id", "")), body.get("approve") is True
        grant = secrets.token_urlsafe(24) if approve else None

        code = body.get("code") if isinstance(body.get("code"), str) else None

        def decide():
            with P.db.member(s["uid"], s["aal"]) as pg:
                # Found the way the page found it: a loopback request by id, a device code only by its code.
                row = pg.execute("SELECT id, mode, port FROM ledger.device_request_show(%s, %s)",
                                 (None if code else rid, code)).fetchone()
                if row is None or row[0] != rid:
                    return None, None, None
                decision = pg.execute("SELECT ledger.device_request_decide(%s, %s, %s, %s)",
                                      (rid, code, approve, _hash(grant) if grant else None)).fetchone()[0]
                return decision, row[1], row[2]

        decision, mode, port = await run(decide)
        if decision is None:
            return P.error(404, "not_found")
        out = {"decision": decision}
        if decision == "approved" and approve and mode == "loopback":
            out["redirect"] = f"http://127.0.0.1:{int(port)}/callback?{urlencode({'request': rid, 'grant': grant})}"
        return P.json(out)

    async def device_redeem(request):
        body, bad = await P.body(request, 10_000)
        if bad:
            return bad
        if not all(isinstance(body.get(k), str) for k in ("id", "verifier")):
            return P.error(400, "bad_request")
        device_id, secret = secrets.token_hex(12), secrets.token_urlsafe(32)
        token = f"plt_{device_id}_{secret}"
        mac = hmac.new(P.cfg.token_pepper.encode(), token.encode(), hashlib.sha256).hexdigest()
        grant = body.get("grant")

        def redeem():
            with P.db.login() as pg:
                return pg.execute("SELECT * FROM ledger.device_redeem(%s, %s, %s, %s, %s)",
                                  (body["id"], _hash(body["verifier"]), _hash(grant) if isinstance(grant, str) else None,
                                   device_id, mac)).fetchone()

        outcome, uid, machine = await run(redeem)
        if outcome != "approved":
            return P.json({"outcome": outcome}, 200 if outcome == "waiting" else 400)
        return P.json({"outcome": outcome, "token": token, "device_id": device_id, "machine": machine})

    # ---------------------------------------------------------------- uploads
    def device(request):
        match = TOKEN.match(request.headers.get("authorization", "").removeprefix("Bearer ").strip())
        if not match:
            return None
        token = match.group(0)
        with P.db.login() as pg:
            row = pg.execute("SELECT * FROM ledger.device_lookup(%s, '90 days')", (match.group(1),)).fetchone()
            if row is None:
                return None
            uid, name, stored = row
            mac = hmac.new(P.cfg.token_pepper.encode(), token.encode(), hashlib.sha256).hexdigest()
            if not hmac.compare_digest(mac, stored):
                return None
            pg.execute("SELECT ledger.device_touch(%s, %s)", (match.group(1), P.ip(request)))
        return {"id": match.group(1), "owner": str(uid), "host": name}

    async def upload(request):
        step = request.path_params["step"]
        if step not in ("begin", "rows", "commit"):
            return P.error(404, "not_found")
        dev = await run(device, request)  # authenticate before reading the body
        if dev is None:
            return P.error(401, "bad_token")
        body, bad = await P.body(request)
        if bad:
            return bad

        def go():
            with P.db.member(dev["owner"]) as pg:
                if step == "begin":
                    return ingest.begin(pg, dev["owner"], dev["host"], dev["id"], body.get("manifest"))
                if step == "rows":
                    return ingest.rows(pg, dev["owner"], str(body.get("ingest", "")), body.get("rows"))
                return ingest.commit(pg, dev["owner"], str(body.get("ingest", "")), dev["id"])

        try:
            return P.json(await run(go))
        except ingest.IngestError as exc:
            return P.error(exc.status, str(exc))

    async def cron_purge(request):
        if not P.cfg.cron_secret or not hmac.compare_digest(request.headers.get("authorization", ""),
                                                            f"Bearer {P.cfg.cron_secret}"):
            return P.error(401, "unauthorized")

        def purge():
            with P.db.login() as pg:
                return pg.execute("SELECT ledger.purge_history(make_interval(days => %s))",
                                  (P.cfg.history_days,)).fetchone()[0]

        return P.json({"purged": await run(purge)})

    routes = [
        Route("/healthz", healthz), Route("/static/{name:path}", static),
        Route("/sign-in", sign_in), Route("/sign-up", sign_up), Route("/reset-password", reset_page),
        Route("/auth/password", password_login, methods=["POST"]), Route("/auth/sign-up", sign_up_post, methods=["POST"]),
        Route("/auth/reset", reset_post, methods=["POST"]), Route("/auth/confirm", confirm),
        Route("/new-password", new_password_page), Route("/auth/new-password", new_password, methods=["POST"]),
        Route("/auth/google", google), Route("/auth/callback", callback),
        Route("/auth/logout", logout, methods=["POST"]), Route("/mfa", mfa_page),
        Route("/auth/mfa", mfa_verify, methods=["POST"]),
        Route("/pending", status_page), Route("/suspended", status_page),
        *[Route(path, app_page) for path in APP_PAGES], Route("/work/{rest:path}", app_page),
        Route("/api/me", me), Route("/api/summary", summary), Route("/api/sessions", sessions),
        Route("/api/machines", machines), Route("/api/machines/{id}", machine_update, methods=["POST"]),
        Route("/api/account/views", views_of_me),
        Route("/api/admin/members", members), Route("/api/admin/members/{uid}", member_update, methods=["POST"]),
        Route("/api/admin/members/{uid}/delete", member_delete, methods=["POST"]),
        Route("/api/admin/allowlist", allowlist, methods=["GET", "POST"]), Route("/api/admin/audit", audit),
        Route("/api/devices/request", device_request, methods=["POST"]), Route("/api/devices/show", device_show),
        Route("/api/devices/decide", device_decide, methods=["POST"]),
        Route("/api/devices/redeem", device_redeem, methods=["POST"]),
        Route("/api/ingest/{step}", upload, methods=["POST"]), Route("/api/cron/purge", cron_purge),
    ]

    async def server_error(request, exc):
        import psycopg
        if isinstance(exc, psycopg.OperationalError):
            return P.error(503, "database_unavailable")
        return P.error(500, type(exc).__name__)

    async def not_found(request, exc):
        return P.error(getattr(exc, "status_code", 404), "not_found")

    app = Starlette(routes=routes, exception_handlers={Exception: server_error, 404: not_found, 405: not_found})
    app.state.portal = P
    return app


def __getattr__(name):  # ``prism_ledger.portal.app:app`` builds from the environment on first use
    if name == "app":
        globals()["app"] = build()
        return globals()["app"]
    raise AttributeError(name)

