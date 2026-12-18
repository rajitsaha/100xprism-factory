"""Supabase Auth (GoTrue) over HTTPS, server side only. The browser never sees a Supabase token.

Only the project's publishable key is used: it is public by design and grants nothing on
schema ``ledger``. The portal never holds the service-role key or the JWT secret.
"""

from __future__ import annotations

import base64
import json
import urllib.error
import urllib.parse
import urllib.request

TIMEOUT = 15


class AuthError(Exception):
    """Supabase refused the request. ``code`` is Supabase's error code, safe to branch on."""

    def __init__(self, status: int, code: str):
        super().__init__(code)
        self.status = status
        self.code = code


# CAPTCHA (Cloudflare Turnstile) is verified by Supabase itself (Authentication > Bot protection):
# the portal passes the browser's single-use token through and never verifies it a second time.


FACTOR_NAME = "100xPrism portal"


class Auth:
    def __init__(self, url: str, key: str, opener=None):
        self.url = url.rstrip("/") + "/auth/v1"
        self.key = key
        self.opener = opener or urllib.request.urlopen

    def _call(self, method: str, path: str, body=None, token: str | None = None, query: dict | None = None):
        url = self.url + path + (("?" + urllib.parse.urlencode(query)) if query else "")
        headers = {"apikey": self.key, "Accept": "application/json"}
        data = None
        if body is not None:
            data = json.dumps(body).encode()
            headers["Content-Type"] = "application/json"
        if token:
            headers["Authorization"] = f"Bearer {token}"
        req = urllib.request.Request(url, data=data, method=method, headers=headers)
        try:
            with self.opener(req, timeout=TIMEOUT) as resp:
                raw = resp.read()
                return json.loads(raw) if raw else {}
        except urllib.error.HTTPError as exc:
            try:
                payload = json.loads(exc.read() or b"{}")
            except ValueError:
                payload = {}
            code = payload.get("error_code") or payload.get("code") or payload.get("error") or "error"
            raise AuthError(exc.code, str(code)[:60]) from None

    # ---- sign-in
    def authorize_url(self, provider: str, redirect_to: str, challenge: str) -> str:
        return self.url + "/authorize?" + urllib.parse.urlencode({
            "provider": provider, "redirect_to": redirect_to, "code_challenge": challenge,
            "code_challenge_method": "s256"})

    def exchange(self, code: str, verifier: str) -> dict:
        return self._call("POST", "/token", {"auth_code": code, "code_verifier": verifier},
                          query={"grant_type": "pkce"})

    def password(self, email: str, password: str, captcha: str | None) -> dict:
        return self._call("POST", "/token", {"email": email, "password": password, **_captcha(captcha)},
                          query={"grant_type": "password"})

    def sign_up(self, email: str, password: str, captcha: str | None, redirect_to: str) -> dict:
        return self._call("POST", "/signup", {"email": email, "password": password, **_captcha(captcha)},
                          query={"redirect_to": redirect_to})

    def recover(self, email: str, captcha: str | None, redirect_to: str) -> dict:
        return self._call("POST", "/recover", {"email": email, **_captcha(captcha)}, query={"redirect_to": redirect_to})

    def verify(self, token_hash: str, kind: str) -> dict:
        return self._call("POST", "/verify", {"token_hash": token_hash, "type": kind})

    def refresh(self, refresh_token: str) -> dict:
        return self._call("POST", "/token", {"refresh_token": refresh_token}, query={"grant_type": "refresh_token"})

    def user(self, access: str) -> dict:
        return self._call("GET", "/user", token=access)

    def set_password(self, access: str, password: str) -> dict:
        return self._call("PUT", "/user", {"password": password}, token=access)

    def logout(self, access: str) -> None:
        try:
            self._call("POST", "/logout", {}, token=access)
        except AuthError:
            pass  # already expired: nothing to revoke

    # ---- second factor (TOTP)
    def enroll(self, access: str, user: dict) -> dict:
        """Start a new enrolment, replacing ``user``'s unfinished ones.

        Supabase refuses a second factor with the same name, even an unverified one, and never
        shows a secret twice: without this, reloading the page or mistyping a code would fail.
        """
        for f in user.get("factors") or []:
            if f.get("friendly_name") == FACTOR_NAME and f.get("status") == "unverified":
                try:
                    self._call("DELETE", f"/factors/{urllib.parse.quote(f['id'], safe='')}", token=access)
                except AuthError as exc:
                    if exc.status != 404:  # 404: already expired or replaced
                        raise
        return self._call("POST", "/factors", {"factor_type": "totp", "friendly_name": FACTOR_NAME}, token=access)

    def challenge(self, access: str, factor_id: str) -> dict:
        return self._call("POST", f"/factors/{urllib.parse.quote(factor_id, safe='')}/challenge", {}, token=access)

    def verify_factor(self, access: str, factor_id: str, challenge_id: str, code: str) -> dict:
        return self._call("POST", f"/factors/{urllib.parse.quote(factor_id, safe='')}/verify",
                          {"challenge_id": challenge_id, "code": code}, token=access)


def qr_image(svg: str) -> str:
    """An <img> source for the QR code: Supabase's API returns bare SVG markup, not a data URL."""
    if not svg or svg.startswith("data:"):
        return svg
    return "data:image/svg+xml;base64," + base64.b64encode(svg.encode()).decode()


def _captcha(token: str | None) -> dict:
    return {"gotrue_meta_security": {"captcha_token": token}} if token else {}


def claims(access: str) -> dict:
    """The payload of an access token this server just received from Supabase over TLS.

    Not a verification: callers use it only for tokens Supabase itself returned, and confirm
    the user with :meth:`Auth.user`.
    """
    try:
        payload = access.split(".")[1]
        return json.loads(base64.urlsafe_b64decode(payload + "=" * (-len(payload) % 4)))
    except (IndexError, ValueError):
        return {}


def identity(user: dict) -> dict:
    """What membership needs from a Supabase user: id, email, whether verified, provider, Google domain."""
    provider = (user.get("app_metadata") or {}).get("provider") or "email"
    hd = None
    for ident in user.get("identities") or []:
        if ident.get("provider") == "google":
            data = ident.get("identity_data") or {}
            hd = data.get("hd") or (data.get("custom_claims") or {}).get("hd")
    return {"id": user.get("id"), "email": (user.get("email") or "").strip().lower(),
            "verified": bool(user.get("email_confirmed_at")), "provider": provider, "hd": hd,
            "totp": [f["id"] for f in user.get("factors") or []
                     if f.get("factor_type") == "totp" and f.get("status") == "verified"]}
