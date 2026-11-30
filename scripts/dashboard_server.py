"""Serve the factory console on authenticated loopback HTTP."""
import hmac
import json
import secrets
import time
import webbrowser
from http.cookies import CookieError, SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlsplit

COOKIE = "prism_factory_session"
PAGE = Path(__file__).resolve().parent / "dashboard" / "index.html"


class DashboardServer(ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self, port, snapshot):
        self.snapshot = snapshot
        self.token = secrets.token_urlsafe(32)
        self.session = secrets.token_urlsafe(32)
        self.page = PAGE.read_text(encoding="utf-8")
        super().__init__(("127.0.0.1", port), DashboardHandler)
        self.host = f"127.0.0.1:{self.server_port}"
        self.origin = f"http://{self.host}"

    @property
    def url(self):
        return f"{self.origin}/#token={self.token}"


class DashboardHandler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def reply(self, status, payload, *, page=False, cookie=None):
        nonce = secrets.token_urlsafe(24)
        body = payload.replace("<script>", f'<script nonce="{nonce}">') if page else json.dumps(payload)
        data = body.encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "text/html; charset=utf-8" if page else "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("Content-Security-Policy",
                         f"default-src 'none'; script-src 'nonce-{nonce}'; style-src 'unsafe-inline'; "
                         "img-src 'self' data:; connect-src 'self'; frame-ancestors 'none'; base-uri 'none'")
        if cookie:
            self.send_header("Set-Cookie", cookie)
        self.end_headers()
        self.wfile.write(data)

    def valid_host(self):
        if self.headers.get_all("Host") == [self.server.host]:
            return True
        self.reply(403, {"error": "invalid host"})
        return False

    def authenticated(self):
        try:
            cookie = SimpleCookie(self.headers.get("Cookie", "")).get(COOKIE)
            return bool(cookie and cookie.value.isascii() and hmac.compare_digest(cookie.value, self.server.session))
        except CookieError:
            return False

    def do_GET(self):
        if not self.valid_host():
            return
        path = urlsplit(self.path).path
        if path == "/":
            self.reply(200, self.server.page, page=True)
        elif path == "/api/factory":
            if not self.authenticated():
                self.reply(401, {"error": "authentication required"})
                return
            try:
                snapshot = self.server.snapshot()
            except Exception:
                self.reply(503, {"error": "factory data unavailable"})
                return
            self.reply(200, snapshot)
        else:
            self.reply(404, {"error": "not found"})

    def do_POST(self):
        if not self.valid_host():
            return
        if self.headers.get_all("Origin") != [self.server.origin]:
            self.reply(403, {"error": "invalid origin"})
            return
        if self.path != "/api/session":
            self.reply(404, {"error": "not found"})
            return
        try:
            length = int(self.headers.get("Content-Length", "0"))
            if not 0 <= length <= 4096 or self.headers.get("Transfer-Encoding"):
                raise ValueError("body limit")
            self.connection.settimeout(5)
            body = json.loads(self.rfile.read(length) or b"{}")
            token = body.get("token") if isinstance(body, dict) else None
        except (OSError, ValueError):
            self.reply(400, {"error": "invalid request"})
            return
        valid = isinstance(token, str) and token.isascii() and hmac.compare_digest(token, self.server.token)
        if not valid and not self.authenticated():
            self.reply(401, {"error": "invalid credential"})
            return
        attributes = "HttpOnly; SameSite=Strict; Path=/"
        self.reply(200, {"authenticated": True}, cookie=f"{COOKIE}={self.server.session}; {attributes}")


def serve(port, *, open_browser=True, demo=False, pilot=None):
    if demo:
        from rollout_demo import run_demo

        runs = [run_demo(name) for name in ("healthy", "rollback")]

        def snapshot():
            return {"generated": time.time(), "factories": [], "stack": {}, "demo_runs": runs}
    else:
        from _factory_live import live_snapshot

        def snapshot():
            data = live_snapshot()
            if pilot is not None:
                from staging_pilot import snapshot as pilot_snapshot
                data["pilot"] = pilot_snapshot(pilot)
            return data

    with DashboardServer(port, snapshot) as server:
        url = server.url.replace("/#", "/?demo=1#", 1) if demo else server.url
        if pilot is not None:
            url = url.replace("/#", "/?pilot=1#", 1)
        if open_browser and webbrowser.open(url):
            print(f"Factory console listening on {server.origin}", flush=True)
        else:
            print(url, flush=True)
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            pass
    return 0
