"""The hosted portal end to end: real app, real Postgres (row-level security on), fake Supabase Auth."""

import base64
import gzip
import io
import json
import re
import secrets
import urllib.error
import uuid
from urllib.parse import parse_qs, urlparse

import pytest

pytest.importorskip("starlette")
pytest.importorskip("httpx")

from starlette.testclient import TestClient  # noqa: E402

from prism_ledger import collect as c  # noqa: E402
from prism_ledger import connect, migrate  # noqa: E402
from prism_ledger.portal import app as portal_app  # noqa: E402
from prism_ledger.portal import config, supabase  # noqa: E402
from prism_ledger.portal.db import DB  # noqa: E402
from test_lineage import OWNER, env, factory, ledger, server  # noqa: E402,F401  (fixtures)

BASE = "https://portal.test"
ORIGIN = {"origin": BASE}
PASSWORD = secrets.token_urlsafe(32)
SVG = '<?xml version="1.0"?>\n<svg width="9" height="9" xmlns="http://www.w3.org/2000/svg"><rect style="fill:#000"/></svg>'


def jwt(uid, aal="aal1"):
    payload = base64.urlsafe_b64encode(json.dumps({"sub": uid, "aal": aal}).encode()).rstrip(b"=").decode()
    return f"h.{payload}.{secrets.token_hex(4)}"


class FakeAuth:
    """Supabase Auth as the portal uses it."""

    def __init__(self):
        self.profiles, self.passwords, self.sessions, self.links, self.codes = {}, {}, {}, {}, {}
        self.logged_out = []

    def add(self, uid, email, confirmed=True, provider="email", hd=None, password=None):
        self.profiles[uid] = {"id": uid, "email": email, "email_confirmed_at": "t" if confirmed else None,
                              "app_metadata": {"provider": provider}, "factors": [],
                              "identities": [{"provider": "google", "identity_data": {"hd": hd}}] if hd else []}
        if password:
            self.passwords[email] = (password, uid)

    def tokens(self, uid, aal="aal1"):
        access = jwt(uid, aal)
        self.sessions[access] = uid
        return {"access_token": access, "refresh_token": "r-" + uid}

    def authorize_url(self, provider, redirect_to, challenge):
        return supabase.Auth("https://sb.test", "k").authorize_url(provider, redirect_to, challenge)

    def exchange(self, code, verifier):
        if code not in self.codes:
            raise supabase.AuthError(400, "bad_code")
        return self.tokens(self.codes.pop(code))

    def password(self, email, password, captcha):
        if captcha == "bad":
            raise supabase.AuthError(400, "captcha_failed")
        found = self.passwords.get(email)
        if not found or found[0] != password or not self.profiles[found[1]]["email_confirmed_at"]:
            raise supabase.AuthError(400, "invalid_credentials")
        return self.tokens(found[1])

    def sign_up(self, email, password, captcha, redirect_to):
        if captcha == "bad":
            raise supabase.AuthError(400, "captcha_failed")
        uid = str(uuid.uuid4())
        self.add(uid, email, confirmed=False, password=password)
        self.links[f"confirm-{email}"] = uid
        return {}

    def recover(self, email, captcha, redirect_to):
        if captcha == "bad":
            raise supabase.AuthError(400, "captcha_failed")
        if email in self.passwords:
            self.links[f"reset-{email}"] = self.passwords[email][1]
        return {}

    def verify(self, token_hash, kind):
        uid = self.links.pop(token_hash, None)
        if uid is None:
            raise supabase.AuthError(403, "otp_expired")
        self.profiles[uid]["email_confirmed_at"] = "t"
        return self.tokens(uid)

    def user(self, access):
        if access not in self.sessions:
            raise supabase.AuthError(401, "bad_jwt")
        return self.profiles[self.sessions[access]]

    def set_password(self, access, password):
        email = self.user(access)["email"]
        self.passwords[email] = (password, self.sessions[access])
        return {}

    def logout(self, access):
        self.logged_out.append(access)

    def enroll(self, access, user):
        assert user is self.user(access)
        return {"id": "factor-1", "totp": {"qr_code": SVG, "secret": "SECRET"}}  # bare SVG, as Supabase's API sends

    def challenge(self, access, factor_id):
        return {"id": "challenge-1"}

    def verify_factor(self, access, factor_id, challenge_id, code):
        if code != "123456":
            raise supabase.AuthError(422, "mfa_verification_failed")
        uid = self.sessions[access]
        self.profiles[uid]["factors"] = [{"id": factor_id, "factor_type": "totp", "status": "verified"}]
        return self.tokens(uid, "aal2")


def test_enrolling_again_replaces_only_this_portals_unfinished_factors():
    calls = []

    def opener(req, timeout):
        calls.append((req.get_method(), req.full_url.rsplit("/auth/v1", 1)[1]))
        if req.full_url.endswith("/expired"):
            raise urllib.error.HTTPError(req.full_url, 404, "gone", {}, io.BytesIO(b"{}"))
        return io.BytesIO(b'{"id": "new"}')

    name = supabase.FACTOR_NAME
    user = {"factors": [{"id": "stale", "friendly_name": name, "status": "unverified"},
                        {"id": "expired", "friendly_name": name, "status": "unverified"},
                        {"id": "done", "friendly_name": name, "status": "verified"},
                        {"id": "other", "friendly_name": "Another app", "status": "unverified"}]}
    assert supabase.Auth("https://sb.test", "k", opener).enroll("token", user) == {"id": "new"}
    assert calls == [("DELETE", "/factors/stale"), ("DELETE", "/factors/expired"), ("POST", "/factors")]


PAGE = "{{message}}|form={{form}}|csrf={{csrf}}|email={{email}}|factor={{factor}}|qr={{qr}}|enrol={{enrol}}|v={{version}}"


@pytest.fixture
def portal(ledger, monkeypatch):
    migrate.set_portal_password(ledger, PASSWORD)
    with DB(ledger).login() as pg:  # the owner's URL is not the portal's login; set up the admin's email
        pg.execute("UPDATE ledger.members SET email = 'admin@example.com' WHERE user_id = %s", (OWNER,))
    monkeypatch.setattr(portal_app, "web_file", lambda name: (PAGE if name.endswith(".html") else
                                                               "/* static */").encode())
    cfg = config.Config(database_url=ledger.replace("postgres:t@", f"portal_login:{PASSWORD}@", 1),
                        supabase_url="https://sb.test", supabase_key="pk", base_url=BASE,
                        token_pepper="p" * 40, cron_secret="cron-secret")
    auth = FakeAuth()
    auth.add(OWNER, "admin@example.com", password="admin-pass-1234")
    db = DB(cfg.database_url)
    yield portal_app.build(cfg, db=db, auth=auth), auth, ledger
    db.close()


def field(page: str, name: str) -> str:
    return page.split(f"{name}=", 1)[1].split("|", 1)[0]


def sign_in(app, email, password, captcha=None):
    client = TestClient(app, base_url=BASE, follow_redirects=False)
    form = field(client.get("/sign-in").text, "form")
    data = {"email": email, "password": password, "form": form}
    if captcha:
        data["cf-turnstile-response"] = captcha
    return client, client.post("/auth/password", data=data, headers=ORIGIN)


def api(client, path, body=None, csrf=None, method=None):
    if body is None and method is None:
        return client.get(path)
    headers = {**ORIGIN, **({"x-csrf-token": csrf} if csrf else {})}
    return client.post(path, json=body or {}, headers=headers)


def admin_client(app):
    client, r = sign_in(app, "admin@example.com", "admin-pass-1234")
    assert r.headers["location"] == "/mfa"  # an admin needs a second factor first
    page = client.get("/mfa").text
    assert "enrol=on" in page
    prefix, _, encoded = field(page, "qr").partition(",")
    assert prefix == "data:image/svg+xml;base64" and base64.b64decode(encoded).decode() == SVG
    csrf = field(page, "csrf")
    assert client.post("/auth/mfa", data={"factor": "factor-1", "code": "000000", "csrf": csrf},
                       headers=ORIGIN).headers["location"] == "/mfa?m=mfa-failed"
    assert "scan the new code below" in client.get("/mfa?m=mfa-failed").text
    assert client.post("/auth/mfa", data={"factor": "factor-1", "code": "123 456", "csrf": csrf},
                       headers=ORIGIN).headers["location"] == "/"
    me = client.get("/api/me").json()
    assert me["admin"] is True and me["user"]["aal"] == "aal2"
    return client, me["csrf"]


def test_headers_health_and_static(portal):
    app, _, _ = portal
    client = TestClient(app, base_url=BASE)
    r = client.get("/healthz")
    assert r.json()["service"] == "prism-ledger-portal"
    assert "trusted-types prism" in r.headers["content-security-policy"]
    assert r.headers["strict-transport-security"].startswith("max-age=")
    assert r.headers["x-frame-options"] == "DENY" and r.headers["cache-control"] == "no-store"
    script = client.get("/static/app.js").headers
    assert script["cache-control"].endswith("immutable") and "max-age" in script["vercel-cdn-cache-control"]
    assert "vercel-cdn-cache-control" not in r.headers  # only files that are the same for everyone
    assert client.get("/static/../x.js").status_code == 404
    assert client.get("/static/Bad.JS").status_code == 404
    assert client.get("/nope").json() == {"error": "not_found"}
    assert client.get("/api/me").status_code == 401
    anon = TestClient(app, base_url=BASE, follow_redirects=False)
    assert anon.get("/").headers["location"] == "/sign-in"
    assert anon.get("/pending").headers["location"] == "/sign-in"
    assert anon.get("/mfa").headers["location"] == "/sign-in"


def browser_origin(page):
    """The Origin header a browser sends when a form on ``page`` posts back to the same site.

    The page's own <meta> wins over the header; "no-referrer" turns a form post's Origin into "null".
    """
    meta = re.search(r'<meta name="referrer" content="([^"]+)">', page.text)
    policy = meta.group(1) if meta else page.headers["referrer-policy"]
    return {"origin": "null" if policy == "no-referrer" else BASE}


def test_forms_work_with_the_origin_a_browser_sends(portal):
    app, auth, _ = portal
    client = TestClient(app, base_url=BASE, follow_redirects=False)
    page = client.get("/sign-in")
    assert page.headers["referrer-policy"] == "same-origin"
    r = client.post("/auth/password", data={"email": "admin@example.com", "password": "admin-pass-1234",
                                            "form": field(page.text, "form")}, headers=browser_origin(page))
    assert r.headers["location"] == "/mfa"
    page = client.get("/mfa")
    data = {"factor": "factor-1", "code": "123456", "csrf": field(page.text, "csrf")}
    # Another site, or a page that hides its origin, is still refused, and the page says so.
    for origin in ("null", "https://evil.test"):
        assert client.post("/auth/mfa", data=data, headers={"origin": origin}).headers["location"] == "/sign-in?m=error"
    assert client.post("/auth/mfa", data=data, headers=browser_origin(page)).headers["location"] == "/"
    home = client.get("/")
    csrf = client.get("/api/me").json()["csrf"]
    client.post("/auth/logout", data={"csrf": csrf}, headers=browser_origin(home))
    assert len(auth.logged_out) == 1  # ended at Supabase too, not only in this browser
    old = {**browser_origin(page), "cookie": "__Host-prism_session=ended"}
    assert client.post("/auth/mfa", data=data, headers=old).headers["location"] == "/sign-in?m=session-ended"


def test_every_page_lets_forms_send_their_origin():
    from importlib import resources
    pages = [f for f in resources.files("prism_ledger").joinpath("web").iterdir() if f.name.endswith(".html")]
    assert len(pages) >= 8
    for page in pages:
        assert 'name="referrer" content="same-origin"' in page.read_text(), page.name


def test_connections_are_reused_without_carrying_an_identity(portal, monkeypatch):
    from prism_ledger.portal import db as portal_db
    _, _, ledger = portal
    db = DB(ledger.replace("postgres:t@", f"portal_login:{PASSWORD}@", 1))
    who = "SELECT pg_backend_pid(), current_user::text, coalesce(current_setting('request.jwt.claims', true), '')"
    with db.member(OWNER, "aal2", "all") as pg:
        pid, user, claims = pg.execute(who).fetchone()
        assert user == "ledger_user" and OWNER in claims
    with db.login() as pg:
        assert pg.execute(who).fetchone() == (pid, "portal_login", "")  # same connection, no identity

    with pytest.raises(ZeroDivisionError):  # an error never returns a connection for reuse
        with db.member(OWNER) as pg:
            raise ZeroDivisionError
    assert db._idle == [] and pg.closed

    with db.login() as pg:
        pid = pg.execute(who).fetchone()[0]
    import psycopg
    with psycopg.connect(ledger, autocommit=True) as admin:  # the pooler drops it while it is idle
        admin.execute("SELECT pg_terminate_backend(%s, 5000)", (pid,))
    with db.login() as pg:
        second = pg.execute(who).fetchone()[0]
    assert second != pid

    monkeypatch.setattr(portal_db, "IDLE_SECONDS", -1)  # idle for too long: replaced
    with db.login() as pg:
        assert pg.execute(who).fetchone()[0] != second
    monkeypatch.setattr(portal_db, "IDLE_SECONDS", 60)
    monkeypatch.setattr(portal_db, "KEEP", 1)  # at most this many stay open
    with db.login() as first, db.login() as other:
        pass
    assert len(db._idle) == 1 and sorted([first.closed, other.closed]) == [False, True]
    db.close()
    assert first.closed and other.closed


def test_an_unusable_connection_is_closed_not_retried_forever(monkeypatch):
    import psycopg
    opened = []

    class PG:
        def __init__(self, error):
            self.error, self.closed = error, False

        def execute(self, sql):
            raise self.error

        def close(self):
            self.closed = True

    db = DB("postgresql://unused")
    for error in (psycopg.OperationalError("gone"), RuntimeError("previous request")):
        monkeypatch.setattr(db, "_connect", lambda error=error: opened.append(PG(error)) or opened[-1])
        with pytest.raises(type(error)):
            with db.login():
                pass
    assert len(opened) == 2 and all(pg.closed for pg in opened)


def test_password_sign_in_rules(portal):
    app, auth, _ = portal
    client = TestClient(app, base_url=BASE, follow_redirects=False)
    form = field(client.get("/sign-in").text, "form")
    # No Origin, or a different form token: refused before Supabase is asked.
    assert client.post("/auth/password", data={"email": "a", "password": "b", "form": form}).headers[
        "location"] == "/sign-in?m=error"
    assert client.post("/auth/password", data={"email": "a", "password": "b", "form": "x"}, headers=ORIGIN).headers[
        "location"] == "/sign-in?m=error"
    _, r = sign_in(app, "admin@example.com", "wrong-password-1")
    assert r.headers["location"] == "/sign-in?m=bad-login"
    _, r = sign_in(app, "admin@example.com", "admin-pass-1234", captcha="bad")
    assert r.headers["location"] == "/sign-in?m=bad-captcha"
    page = TestClient(app, base_url=BASE).get("/sign-in?m=bad-login").text
    assert "Email or password is incorrect" in page
    assert "<script" not in TestClient(app, base_url=BASE).get("/sign-in?m=<script>").text


def test_admin_second_factor_and_scope(env, portal, monkeypatch):
    app, auth, ledger = portal
    env(factory(repo="github.com/a/a"), "a")
    c.collect(ledger)
    client, csrf = admin_client(app)
    assert client.get("/mfa", follow_redirects=False).headers["location"] == "/"
    mine = client.get("/api/summary?days=all").json()
    assert mine["viewing"] == "me" and mine["owners"] == [OWNER] and mine["kpi"]["invocations"] == 2
    assert client.get("/api/summary?days=nope").status_code == 400
    assert client.get("/api/summary?days=0").status_code == 400
    assert client.get("/api/summary?scope=bogus").status_code == 400
    assert client.get("/api/summary?days=all&scope=all").json()["viewing"] == "all"
    client.get("/api/summary?days=7&scope=all")  # within the audit window: recorded once
    assert client.get("/api/sessions?days=all&scope=all").json()["viewing"] == "all"
    assert client.get("/api/sessions?days=x").status_code == 400
    audit = client.get("/api/admin/audit").json()["audit"]
    assert [a["action"] for a in audit].count("admin.view") == 1
    assert client.get("/admin/members", follow_redirects=False).status_code == 200


def test_sign_up_pending_approval_and_member_isolation(env, portal, monkeypatch):
    app, auth, ledger = portal
    client = TestClient(app, base_url=BASE, follow_redirects=False)
    form = field(client.get("/sign-up").text, "form")
    assert client.post("/auth/sign-up", data={"email": "b@example.com", "password": "short", "form": form},
                       headers=ORIGIN).headers["location"] == "/sign-up?m=weak-password"
    assert client.post("/auth/sign-up", data={"email": "b@example.com", "password": "long-enough-123", "form": form,
                                              "cf-turnstile-response": "bad"},
                       headers=ORIGIN).headers["location"] == "/sign-up?m=bad-captcha"
    assert client.post("/auth/sign-up", data={"email": "b@example.com", "password": "long-enough-123", "form": "x"},
                       headers=ORIGIN).headers["location"] == "/sign-up?m=error"
    assert client.post("/auth/sign-up", data={"email": "b@example.com", "password": "long-enough-123", "form": form},
                       headers=ORIGIN).headers["location"] == "/sign-in?m=check-email"
    _, r = sign_in(app, "b@example.com", "long-enough-123")  # not confirmed yet
    assert r.headers["location"] == "/sign-in?m=bad-login"
    assert client.get("/auth/confirm?type=signup&token_hash=nope").headers["location"] == "/sign-in?m=expired"
    assert client.get("/auth/confirm?type=weird&token_hash=x").headers["location"] == "/sign-in?m=expired"
    r = client.get("/auth/confirm?type=signup&token_hash=confirm-b@example.com")
    # Confirming never signs in: a link someone else sent cannot put this browser into their account.
    assert r.headers["location"] == "/sign-in?m=confirmed" and app.state.portal.cookie not in client.cookies
    client, r = sign_in(app, "b@example.com", "long-enough-123")
    assert r.headers["location"] == "/pending"
    assert "email=b@example.com" in client.get("/pending").text
    assert client.get("/", ).headers["location"] == "/pending"
    assert client.get("/api/summary").json() == {"error": "pending"}
    b_id = next(uid for uid, p in auth.profiles.items() if p["email"] == "b@example.com")

    admin, csrf = admin_client(app)
    members = admin.get("/api/admin/members").json()["members"]
    assert [m["status"] for m in members if m["email"] == "b@example.com"] == ["pending"]
    assert api(admin, f"/api/admin/members/{b_id}", {"role": "user", "status": "active"}).status_code == 403  # csrf
    assert api(admin, f"/api/admin/members/{b_id}", {"role": "x", "status": "active"}, csrf).status_code == 400
    assert api(admin, f"/api/admin/members/{uuid.uuid4()}", {"role": "user", "status": "active"}, csrf).status_code == 404
    assert api(admin, f"/api/admin/members/{OWNER}", {"role": "user", "status": "active"}, csrf).json() == {
        "error": "last_admin"}
    assert api(admin, f"/api/admin/members/{b_id}", {"role": "user", "status": "active"}, csrf).json() == {"ok": True}

    assert client.get("/pending").headers["location"] == "/"
    me = client.get("/api/me").json()
    assert me["user"]["status"] == "active" and me["admin"] is False
    assert client.get("/api/summary?scope=all").json() == {"error": "admin_only"}
    assert client.get("/api/admin/members").json() == {"error": "admin_only"}
    env(factory(repo="github.com/a/a"), "a")
    c.collect(ledger)  # the admin's data
    assert client.get("/api/summary?days=all").json()["kpi"]["invocations"] == 0  # B sees none of it
    assert client.get("/api/sessions?days=all").json()["totals"]["sessions"] == 0

    assert api(admin, f"/api/admin/members/{b_id}", {"role": "user", "status": "suspended"}, csrf).json() == {"ok": True}
    assert client.get("/api/me").status_code == 401  # suspending ends their sessions
    assert api(admin, f"/api/admin/members/{OWNER}/delete", {}, csrf).json() == {"error": "cannot_delete_self"}
    assert api(admin, "/api/admin/members/nope/delete", {}, csrf).status_code == 400
    assert api(admin, f"/api/admin/members/{b_id}/delete", {}, csrf).json() == {"ok": True}
    assert api(admin, f"/api/admin/members/{b_id}", {"role": "user", "status": "active"}, csrf).status_code == 404


def test_allowlist_google_and_status_pages(portal):
    app, auth, _ = portal
    admin, csrf = admin_client(app)
    allowed = api(admin, "/api/admin/allowlist", {"kind": "domain", "value": "corp.example"}, csrf).json()["allowed"]
    assert [(a["kind"], a["value"]) for a in allowed] == [("domain", "corp.example")]
    assert admin.get("/api/admin/allowlist").json()["allowed"] == allowed
    assert api(admin, "/api/admin/allowlist", {"kind": "x", "value": "a"}, csrf).status_code == 400
    assert api(admin, "/api/admin/allowlist", {"kind": "email", "value": "x"}, csrf).status_code == 400

    google = TestClient(app, base_url=BASE, follow_redirects=False)
    r = google.get("/auth/google")
    target = urlparse(r.headers["location"])
    assert target.netloc == "sb.test" and parse_qs(target.query)["provider"] == ["google"]
    assert parse_qs(target.query)["code_challenge_method"] == ["s256"]
    assert google.get("/auth/callback?code=missing").headers["location"] == "/sign-in?m=expired"
    g = str(uuid.uuid4())
    auth.add(g, "g@corp.example", provider="google", hd="corp.example")
    auth.codes["c1"] = g
    google.get("/auth/google")
    assert google.get("/auth/callback?code=c1").headers["location"] == "/"  # Workspace domain: active at once
    assert TestClient(app, base_url=BASE, follow_redirects=False).get("/auth/callback?code=x").headers[
        "location"] == "/sign-in?m=expired"  # no PKCE cookie

    s = str(uuid.uuid4())
    auth.add(s, "s@corp.example", provider="google", hd="other.example")
    auth.codes["c2"] = s
    stranger = TestClient(app, base_url=BASE, follow_redirects=False)
    stranger.get("/auth/google")
    assert stranger.get("/auth/callback?code=c2").headers["location"] == "/pending"
    assert api(admin, f"/api/admin/members/{s}", {"role": "user", "status": "declined"}, csrf).json() == {"ok": True}
    stranger.get("/auth/google")
    auth.codes["c3"] = s
    assert stranger.get("/auth/callback?code=c3").headers["location"] == "/suspended"
    page = stranger.get("/suspended").text
    assert "email=s@corp.example" in page and stranger.get("/pending").status_code == 200
    assert stranger.get("/work/github.com/o/r/EPIC-1").headers["location"] == "/suspended"
    csrf_s = field(page, "csrf")
    out = stranger.post("/auth/logout", data={"csrf": csrf_s}, headers=ORIGIN)
    assert out.headers["location"] == "/sign-in?m=signed-out" and out.headers["clear-site-data"]
    assert stranger.get("/suspended").headers["location"] == "/sign-in"


def test_reset_and_new_password(portal):
    app, auth, _ = portal
    client = TestClient(app, base_url=BASE, follow_redirects=False)
    form = field(client.get("/reset-password").text, "form")
    assert client.post("/auth/reset", data={"email": "admin@example.com", "form": "x"}, headers=ORIGIN).headers[
        "location"] == "/reset-password?m=error"
    assert client.post("/auth/reset", data={"email": "admin@example.com", "form": form, "cf-turnstile-response": "bad"},
                       headers=ORIGIN).headers["location"] == "/reset-password?m=bad-captcha"
    for email in ("nobody@example.com", "admin@example.com"):  # the same answer either way
        assert client.post("/auth/reset", data={"email": email, "form": form}, headers=ORIGIN).headers[
            "location"] == "/sign-in?m=reset-sent"
    # The link works only in the browser that asked for it, and only for that email.
    other = TestClient(app, base_url=BASE, follow_redirects=False)
    assert other.get("/auth/confirm?type=recovery&token_hash=reset-admin@example.com").headers[
        "location"] == "/sign-in?m=other-browser"  # refused before the link is used up
    asked_for_b = TestClient(app, base_url=BASE, follow_redirects=False)
    asked_for_b.cookies.set(app.state.portal.reset_cookie, app.state.portal.reset_mark("b@example.com"))
    auth.links["reset-again"] = OWNER
    assert asked_for_b.get("/auth/confirm?type=recovery&token_hash=reset-again").headers[
        "location"] == "/sign-in?m=other-browser"
    assert auth.logged_out and app.state.portal.cookie not in asked_for_b.cookies  # its session is revoked
    r = client.get("/auth/confirm?type=recovery&token_hash=reset-admin@example.com")
    assert r.headers["location"] == "/new-password"
    page = client.get("/new-password").text
    csrf = field(page, "csrf")
    assert client.post("/auth/new-password", data={"password": "new-pass-5678", "csrf": "x"},
                       headers=ORIGIN).headers["location"] == "/new-password?m=error"
    assert client.post("/auth/new-password", data={"password": "short", "csrf": csrf},
                       headers=ORIGIN).headers["location"] == "/new-password?m=weak-password"
    assert client.post("/auth/new-password", data={"password": "new-pass-5678", "csrf": csrf},
                       headers=ORIGIN).headers["location"] == "/?m=password-set"
    _, r = sign_in(app, "admin@example.com", "new-pass-5678")
    assert r.headers["location"] == "/mfa"
    anon = TestClient(app, base_url=BASE, follow_redirects=False)
    assert anon.get("/new-password").headers["location"] == "/sign-in"
    assert anon.post("/auth/new-password", data={"password": "x"}).headers["location"] == "/sign-in"
    assert anon.post("/auth/mfa", data={"csrf": "x"}).headers["location"] == "/sign-in"


def machine_client(app, monkeypatch):
    """Route prism-ledger's own HTTP calls (login, push) into the app."""
    client = TestClient(app, base_url=BASE)

    def request(method, url, body=None, token=None, timeout=60):
        headers = {"content-type": "application/json", "content-encoding": "gzip"}
        if token:
            headers["authorization"] = f"Bearer {token}"
        r = client.request(method, urlparse(url).path, content=gzip.compress(json.dumps(body).encode()),
                           headers=headers)
        return r.status_code, r.json()

    monkeypatch.setattr(connect, "_request", request)


def test_machine_login_push_and_revoke(env, portal, monkeypatch, tmp_path):
    app, auth, ledger = portal
    admin, csrf = admin_client(app)
    machine_client(app, monkeypatch)
    opened = []

    def approve(url):  # the member approves in the browser; the page then redirects to the loopback
        opened.append(url)
        rid = parse_qs(urlparse(url).query)["request"][0]
        shown = admin.get(f"/api/devices/show?request={rid}").json()
        assert shown["machine"] == "mac" and shown["mode"] == "loopback" and shown["expired"] is False
        assert shown["same_network"] is True  # the test client: the same address asked and approves
        out = api(admin, "/api/devices/decide", {"id": rid, "approve": True}, csrf).json()
        assert out["decision"] == "approved" and out["redirect"].startswith("http://127.0.0.1:")
        approve.grant = parse_qs(urlparse(out["redirect"]).query)["grant"][0]

    env(factory(repo="github.com/a/a"), "a")
    out = connect.login(BASE, open_browser=approve, wait=lambda rid, t: approve.grant)
    assert out["machine"] == "mac" and connect.load_device()["token"].startswith("plt_")
    assert oct(connect.device_file().stat().st_mode)[-3:] == "600"
    pushed = connect.push()
    assert pushed["rows_changed"] > 0 and pushed["rows_sent"] == pushed["rows_seen"]
    assert connect.push()["rows_sent"] == 0  # nothing changed: nothing sent
    assert admin.get("/api/summary?days=all").json()["kpi"]["invocations"] == 2
    machines = admin.get("/api/machines").json()
    device = machines["devices"][0]
    assert device["name"] == "mac" and machines["uploads"][0]["host"] == "mac"
    assert api(admin, f"/api/machines/{device['id']}", {"name": "laptop"}, csrf).json() == {"ok": True}
    assert api(admin, "/api/machines/nope", {"name": "x"}, csrf).status_code == 404
    assert api(admin, f"/api/machines/{device['id']}", {"revoke": True}, csrf).json() == {"ok": True}
    with pytest.raises(connect.ConnectError, match="no longer accepts"):
        connect.push()
    assert connect.logout() == {"removed": True, "path": str(connect.device_file())}
    with pytest.raises(connect.ConnectError, match="not connected"):
        connect.push()


def test_device_code_login_and_outcomes(env, portal, monkeypatch, capsys):
    app, auth, ledger = portal
    admin, csrf = admin_client(app)
    machine_client(app, monkeypatch)
    polls = []

    def sleep(seconds):  # while the CLI polls, the member types the code and approves
        polls.append(seconds)
        code = capsys.readouterr().out.split("enter this code: ")[1].split()[0]
        shown = admin.get(f"/api/devices/show?code={code}").json()
        # Its id alone is not enough: a device-code request is decided only with the typed code.
        assert api(admin, "/api/devices/decide", {"id": shown["id"], "approve": True}, csrf).status_code == 404
        out = api(admin, "/api/devices/decide", {"id": shown["id"], "code": code, "approve": True}, csrf).json()
        assert out == {"decision": "approved"}  # no loopback redirect for a device code

    out = connect.login(BASE, device_code=True, sleep=sleep)
    assert out["machine"] == "mac" and polls == [5]
    assert admin.get("/api/devices/show?code=NOPE-NOPE").status_code == 404
    with DB(ledger).login() as pg:  # a request from somewhere else is flagged for the approver
        pg.execute("SELECT ledger.device_request_create('far', 'device', %s, 'FARR-AWAY', 'their-box', '', '', "
                   "'203.0.113.9', NULL, '10 minutes')", ("0" * 64,))
    assert admin.get("/api/devices/show?code=FARR-AWAY").json()["same_network"] is False
    assert api(admin, "/api/devices/decide", {"id": "nope", "approve": False}, csrf).status_code == 404

    def deny(seconds):
        code = capsys.readouterr().out.split("enter this code: ")[1].split()[0]
        rid = admin.get(f"/api/devices/show?code={code}").json()["id"]
        api(admin, "/api/devices/decide", {"id": rid, "code": code, "approve": False}, csrf)

    with pytest.raises(connect.ConnectError, match="denied"):
        connect.login(BASE, device_code=True, sleep=deny)
    with pytest.raises(connect.ConnectError, match="expired"):
        connect.login(BASE, device_code=True, sleep=lambda s: None, timeout=-1)
    with pytest.raises(connect.ConnectError, match="expired"):
        connect.login(BASE, open_browser=lambda url: None, wait=lambda rid, t: None)


def test_upload_endpoint_guards(env, portal, monkeypatch):
    app, auth, ledger = portal
    client = TestClient(app, base_url=BASE)
    assert client.post("/api/ingest/begin", json={}).json() == {"error": "bad_token"}
    assert client.post("/api/ingest/begin", json={}, headers={"authorization": "Bearer plt_" + "0" * 24 + "_" + "x" * 40}
                       ).json() == {"error": "bad_token"}
    assert client.post("/api/ingest/other", json={}).status_code == 404
    assert client.post("/api/devices/request", json={"mode": "loopback", "verifier_hash": "0" * 64,
                                                     "machine": "m"}).json() == {"error": "bad_port"}
    assert client.post("/api/devices/request", json={"mode": "x"}).json() == {"error": "bad_request"}
    assert client.post("/api/devices/request", content=b"{", headers={"content-type": "application/json"}).json() == {
        "error": "bad_json"}
    assert client.post("/api/devices/request", content=b"not gzip", headers={"content-encoding": "gzip"}).json() == {
        "error": "bad_gzip"}
    bomb = gzip.compress(b"[" + b"0," * 30_000_000 + b"0]")
    assert client.post("/api/devices/request", content=bomb, headers={"content-encoding": "gzip"}).status_code == 413
    big = b"x" * 10_001
    assert client.post("/api/devices/request", content=big).status_code == 413
    assert client.post("/api/devices/redeem", json={"id": 1}).json() == {"error": "bad_request"}
    assert client.post("/api/devices/redeem", json={"id": "x", "verifier": "y"}).json() == {"outcome": "missing"}
    for _ in range(10):
        client.post("/api/devices/request", json={"mode": "device", "verifier_hash": "0" * 64, "machine": "m"})
    assert client.post("/api/devices/request", json={"mode": "device", "verifier_hash": "0" * 64,
                                                     "machine": "m"}).status_code == 429


def test_ingest_protocol_errors(env, portal, monkeypatch):
    app, auth, ledger = portal
    admin, csrf = admin_client(app)
    machine_client(app, monkeypatch)

    def approve(url):
        rid = parse_qs(urlparse(url).query)["request"][0]
        approve.grant = parse_qs(urlparse(api(admin, "/api/devices/decide", {"id": rid, "approve": True}, csrf).json()[
            "redirect"]).query)["grant"][0]

    env(factory(repo="github.com/a/a"), "a")
    connect.login(BASE, open_browser=approve, wait=lambda rid, t: approve.grant)
    token = connect.load_device()["token"]
    client = TestClient(app, base_url=BASE)
    auth_h = {"authorization": f"Bearer {token}"}

    def post(step, body):
        return client.post(f"/api/ingest/{step}", json=body, headers=auth_h)

    assert post("begin", {"manifest": {"other": []}}).status_code == 400
    assert post("begin", {"manifest": {"factory": "x"}}).status_code == 400
    assert post("begin", {"manifest": {"factory": [["repos", "1", "nothex", None, None]]}}).status_code == 400
    started = post("begin", {"manifest": c.manifest(c.gather())}).json()
    assert post("begin", {"manifest": {}}).status_code == 409  # one upload per machine at a time
    assert post("rows", {"ingest": "nope", "rows": []}).status_code == 404
    assert post("rows", {"ingest": started["ingest"], "rows": "x"}).status_code == 400
    assert post("rows", {"ingest": started["ingest"], "rows": [["factory", "repos", "999", {}]]}).status_code == 400
    assert post("rows", {"ingest": started["ingest"], "rows": [["factory", "repos"]]}).status_code == 400
    assert post("commit", {"ingest": started["ingest"]}).status_code == 409  # rows not sent yet
    sources = dict(c.gather())
    need = {tuple(k) for k in started["need"]}
    rows = [[n, t, pk, {**d, "lease_token": "secret"}] for n, items in sources.items() for t, pk, d in items
            if (n, t, pk) in need]
    assert post("rows", {"ingest": started["ingest"], "rows": rows}).json()["staged"] == len(rows)
    assert post("rows", {"ingest": started["ingest"], "rows": rows}).json()["staged"] == len(rows)  # again: no-op
    assert post("commit", {"ingest": started["ingest"]}).json()["rows_changed"] == len(rows)
    with DB(ledger).login() as pg:  # the owner's URL: the server stripped what the allowlist does not keep
        assert pg.execute("SELECT count(*) FROM ledger.raw_rows WHERE data ? 'lease_token'").fetchone()[0] == 0
        pg.execute("UPDATE ledger.ingest_sessions SET lease_until = now() - interval '1 minute'")
    again = post("begin", {"manifest": c.manifest(c.gather())}).json()
    assert again["need"] == []
    with DB(ledger).login() as pg:
        pg.execute("UPDATE ledger.ingest_sessions SET lease_until = now() - interval '1 minute'")
    assert post("commit", {"ingest": again["ingest"]}).status_code == 410
    assert post("begin", {"manifest": {"factory": [["repos", "1", "0" * 64, None, None]] * 500_001}}).status_code in (
        413, 400)


def test_account_views_cron_and_database_errors(portal):
    app, auth, ledger = portal
    admin, csrf = admin_client(app)
    admin.get("/api/summary?scope=all")
    assert admin.get("/api/account/views").json()["views"][0]["scope"] == "all"
    client = TestClient(app, base_url=BASE)
    assert client.get("/api/cron/purge").status_code == 401
    assert client.get("/api/cron/purge", headers={"authorization": "Bearer cron-secret"}).json() == {"purged": 0}
    broken = portal_app.build(config.Config(database_url="postgresql://nobody@127.0.0.1:1/x", supabase_url="https://s",
                                            supabase_key="k", base_url=BASE, token_pepper="p" * 40), auth=auth)
    bad = TestClient(broken, base_url=BASE, raise_server_exceptions=False)
    bad.cookies.set("__Host-prism_session", "x")
    assert bad.get("/api/me").json() == {"error": "database_unavailable"}


def test_config_from_environment():
    good = {"PORTAL_DATABASE_URL": "postgresql://x", "SUPABASE_URL": "https://ref.supabase.co",
            "SUPABASE_PUBLISHABLE_KEY": "pk", "PORTAL_BASE_URL": "https://p.vercel.app/", "PORTAL_TOKEN_PEPPER": "p" * 40,
            "PORTAL_TRUST_PROXY": "1", "TURNSTILE_SITE_KEY": "site"}
    cfg = config.load(good)
    assert cfg.base_url == "https://p.vercel.app" and cfg.trust_proxy and cfg.secure and cfg.history_days == 365
    assert config.load({**good, "PORTAL_BASE_URL": "http://localhost:8800"}).secure is False
    for broken, message in (({"SUPABASE_URL": ""}, "Missing"), ({"PORTAL_BASE_URL": "http://p.example"}, "https"),
                            ({"SUPABASE_URL": "http://s.example"}, "SUPABASE_URL"),
                            ({"PORTAL_TOKEN_PEPPER": "short"}, "PEPPER")):
        with pytest.raises(config.ConfigError, match=message):
            config.load({**good, **broken})


def test_machine_scope_client_ip_and_audit_marker(portal):
    import dataclasses

    from starlette.requests import Request
    app, auth, ledger = portal
    admin, csrf = admin_client(app)
    other = str(uuid.uuid4())
    with DB(ledger).login() as pg:  # the owner's URL: another member with a machine
        pg.execute("INSERT INTO ledger.members (user_id, email, provider, role, status) "
                   "VALUES (%s, 'o@example.com', 'email', 'user', 'active')", (other,))
        pg.execute("INSERT INTO ledger.devices (id, user_id, name, token_hmac) VALUES ('d-other', %s, 'their-mac', 'x'),"
                   " ('d-mine', %s, 'my-mac', 'y')", (other, OWNER))
    names = lambda scope: sorted(d["name"] for d in admin.get(f"/api/machines?scope={scope}").json()["devices"])  # noqa: E731
    assert names("me") == ["my-mac"] and names(other) == ["their-mac"] and names("all") == ["my-mac", "their-mac"]

    # A view is marked as recorded only once its audit row committed.
    P = app.state.portal
    P.viewed.clear()

    def boom(*a):
        raise RuntimeError("read failed")
    real = portal_app.data.sessions
    portal_app.data.sessions = boom
    try:
        with pytest.raises(RuntimeError):
            admin.get(f"/api/sessions?scope={other}")
    finally:
        portal_app.data.sessions = real
    assert not P.viewed  # rolled back: not marked
    admin.get(f"/api/sessions?scope={other}")
    audit = admin.get("/api/admin/audit").json()["audit"]
    assert [a["target"] for a in audit if a["action"] == "admin.view"].count(other) == 2  # machines, then sessions

    # Behind the platform's proxy, the client IP comes from what the proxy set, never the client's own claim.
    proxied = portal_app.Portal(dataclasses.replace(P.cfg, trust_proxy=True), P.db, auth)

    def ip(*headers):
        return proxied.ip(Request({"type": "http", "client": ("10.0.0.1", 1),
                                   "headers": [(k.encode(), v.encode()) for k, v in headers]}))
    assert ip(("x-forwarded-for", "6.6.6.6, 1.2.3.4")) == "1.2.3.4"
    assert ip(("x-forwarded-for", "6.6.6.6"), ("x-real-ip", "5.5.5.5")) == "5.5.5.5"
    assert ip(("x-vercel-forwarded-for", "4.4.4.4"), ("x-real-ip", "5.5.5.5")) == "4.4.4.4"
    assert ip() == "10.0.0.1" and P.ip(Request({"type": "http", "client": ("10.0.0.2", 1), "headers": [
        (b"x-forwarded-for", b"6.6.6.6")]})) == "10.0.0.2"  # not behind a proxy: headers ignored
