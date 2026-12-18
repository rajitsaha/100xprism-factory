"""The machine side (login, push, sync), the Supabase Auth client and the portal's data helpers."""

import http.server
import io
import json
import os
import threading
import urllib.error
import urllib.request

import pytest

from prism_ledger import cli, connect


# ----------------------------------------------------------------- device file and portal URL
def test_device_file_is_private_and_never_followed(tmp_path):
    path = connect.save_device("https://p.example", "plt_x", "d1")
    assert oct(path.stat().st_mode)[-3:] == "600" and connect.load_device()["device"] == "d1"
    path.write_text("not json")
    assert connect.load_device() is None
    path.write_text(json.dumps({"token": "t"}))
    assert connect.load_device() is None  # no portal
    path.unlink()
    target = tmp_path / "elsewhere.json"
    target.write_text(json.dumps({"token": "t", "portal": "https://p.example"}))
    path.symlink_to(target)
    with pytest.raises(connect.ConnectError, match="symlink"):
        connect.load_device()
    with pytest.raises(connect.ConnectError, match="symlink"):
        connect.save_device("https://p.example", "t", "d")
    with pytest.raises(connect.ConnectError, match="symlink"):
        connect.logout()
    path.unlink()
    assert connect.logout()["removed"] is False


@pytest.mark.parametrize("value,ok", [
    ("https://p.vercel.app", "https://p.vercel.app"), ("https://p.vercel.app/", "https://p.vercel.app"),
    ("http://localhost:8800", "http://localhost:8800"), ("http://p.example", None), ("https://p.example/x", None),
    ("https://u:p@p.example", None), ("https://p.example?x=1", None), ("ftp://p.example", None), ("https://", None),
])
def test_portal_url(value, ok):
    if ok:
        assert connect.portal_url(value) == ok
    else:
        with pytest.raises(connect.ConnectError):
            connect.portal_url(value)


# ----------------------------------------------------------------- HTTP and retries
@pytest.fixture
def stub_server():
    answers = []

    class Handler(http.server.BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def do_POST(self):
            self.rfile.read(int(self.headers.get("Content-Length") or 0))
            status, body = answers.pop(0)
            self.send_response(status)
            self.end_headers()
            self.wfile.write(body)

    server = http.server.HTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{server.server_address[1]}", answers
    server.shutdown()
    server.server_close()


def test_request_and_retries(stub_server):
    url, answers = stub_server
    answers += [(200, b'{"ok": 1}'), (404, b'{"error": "x"}'), (500, b"oops"), (502, b""), (200, b"{}")]
    assert connect._request("POST", url + "/a", {"x": 1}, token="t") == (200, {"ok": 1})
    assert connect._request("POST", url + "/a", {}) == (404, {"error": "x"})
    slept = []
    assert connect._call("POST", url + "/a", {}, delays=(1, 2), sleep=slept.append) == (200, {})
    assert slept == [1, 2]
    with pytest.raises(connect.ConnectError, match="unreachable"):
        connect._call("POST", "http://127.0.0.1:1/x", {}, delays=(), sleep=slept.append)
    answers += [(503, b"{}")]
    assert connect._call("POST", url + "/a", {}, delays=(), sleep=slept.append) == (503, {})


def test_loopback_listener():
    listener = connect._Listener()
    try:
        base = f"http://127.0.0.1:{listener.port}"
        with pytest.raises(urllib.error.HTTPError):
            urllib.request.urlopen(base + "/other")
        assert b"connected" in urllib.request.urlopen(base + "/callback?request=r1&grant=g1").read()
        assert listener.wait("r1", 1) == "g1" and listener.wait("r2", 1) is None
    finally:
        listener.close()


def test_batches_and_login_errors(monkeypatch):
    rows = [["factory", "t", str(n), {"v": "x" * 100}] for n in range(30)]
    batches = list(connect._batches(rows, limit=1000))
    assert sum(len(b) for b in batches) == 30 and len(batches) > 1
    monkeypatch.setattr(connect, "_call", lambda *a, **k: (400, {"error": "bad_request"}))
    with pytest.raises(connect.ConnectError, match="bad_request"):
        connect.login("https://p.example", device_code=True)
    monkeypatch.setattr(connect, "_call", lambda *a, **k: (429, {}))
    with pytest.raises(connect.ConnectError, match="429"):
        connect.login("https://p.example", device_code=True)
    calls = iter([(200, {"id": "r", "user_code": "AB"}), (400, {"outcome": "account_pending"})])
    monkeypatch.setattr(connect, "_call", lambda *a, **k: next(calls))
    with pytest.raises(connect.ConnectError, match="not active"):
        connect.login("https://p.example", device_code=True)
    calls = iter([(200, {"id": "r", "user_code": "AB"}), (500, {})])
    monkeypatch.setattr(connect, "_call", lambda *a, **k: next(calls))
    with pytest.raises(connect.ConnectError, match="Login failed"):
        connect.login("https://p.example", device_code=True)


def test_push_errors(monkeypatch):
    connect.save_device("https://p.example", "plt_x", "d1")
    monkeypatch.setenv("TOKENS_SQLITE_PATH", "/nonexistent")
    monkeypatch.setattr(connect, "_call", lambda *a, **k: (500, {"error": "database_unavailable"}))
    with pytest.raises(connect.ConnectError, match="database_unavailable"):
        connect.push()
    monkeypatch.setattr(connect, "_call", lambda *a, **k: (418, {}))
    with pytest.raises(connect.ConnectError, match="418"):
        connect.push()


# ----------------------------------------------------------------- CLI
def test_cli_machine_commands(monkeypatch, capsys):
    monkeypatch.setattr(connect, "login", lambda portal, device_code=False: {"portal": portal, "code": device_code})
    monkeypatch.setattr(connect, "logout", lambda: {"removed": True})
    monkeypatch.setattr(connect, "push", lambda: {"pushed": True})
    assert cli.main(["login", "--portal", "https://p.example", "--device-code"]) == 0
    assert json.loads(capsys.readouterr().out) == {"portal": "https://p.example", "code": True}
    assert cli.main(["logout"]) == 0 and json.loads(capsys.readouterr().out) == {"removed": True}
    assert cli.main(["push"]) == 0 and json.loads(capsys.readouterr().out) == {"pushed": True}
    assert cli.main(["sync"]) == 0 and "not connected" in capsys.readouterr().err
    monkeypatch.setenv("PRISM_LEDGER_DATABASE_URL", "postgresql://x")
    monkeypatch.setattr(cli.c, "collect_with_retry", lambda url: {"collected": True})
    assert cli.main(["sync"]) == 0 and json.loads(capsys.readouterr().out) == {"collected": True}
    connect.save_device("https://p.example", "plt_x", "d1")
    assert cli.main(["sync"]) == 0 and json.loads(capsys.readouterr().out) == {"pushed": True}

    def fail():
        raise connect.ConnectError("nope")
    monkeypatch.setattr(connect, "push", fail)
    with pytest.raises(SystemExit, match="nope"):
        cli.main(["push"])


def test_cli_portal(monkeypatch):
    pytest.importorskip("uvicorn")
    import uvicorn
    ran = {}
    monkeypatch.setattr(uvicorn, "run", lambda app, host, port, log_level: ran.update(host=host, port=port))
    for key in ("PORTAL_DATABASE_URL", "SUPABASE_URL", "SUPABASE_PUBLISHABLE_KEY", "PORTAL_BASE_URL",
                "PORTAL_TOKEN_PEPPER"):
        monkeypatch.delenv(key, raising=False)
    with pytest.raises(SystemExit, match="Missing portal settings"):
        cli.main(["portal"])
    monkeypatch.setenv("PORTAL_DATABASE_URL", "postgresql://x")
    monkeypatch.setenv("SUPABASE_URL", "https://s.example")
    monkeypatch.setenv("SUPABASE_PUBLISHABLE_KEY", "pk")
    monkeypatch.setenv("PORTAL_BASE_URL", "http://localhost:8800")
    monkeypatch.setenv("PORTAL_TOKEN_PEPPER", "p" * 40)
    assert cli.main(["portal", "--port", "8899"]) == 0 and ran == {"host": "127.0.0.1", "port": 8899}


# ----------------------------------------------------------------- Supabase Auth client
class Opener:
    def __init__(self, answers):
        self.answers, self.requests = list(answers), []

    def __call__(self, req, timeout):
        self.requests.append((req.get_method(), req.full_url, req.data and json.loads(req.data), dict(req.headers)))
        status, body = self.answers.pop(0)
        if status >= 400:
            raise urllib.error.HTTPError(req.full_url, status, "x", {}, io.BytesIO(body))
        return io.BytesIO(body)


def test_supabase_client_calls():
    from prism_ledger.portal import supabase
    ok = (200, b'{"access_token": "a"}')
    opener = Opener([ok] * 13 + [(200, b"")])
    auth = supabase.Auth("https://ref.supabase.co/", "pk", opener=opener)
    auth.exchange("c", "v")
    auth.password("e", "p", "cap")
    auth.sign_up("e", "p", None, "https://portal/auth/confirm")
    auth.recover("e", "cap", "https://portal/auth/confirm")
    auth.verify("th", "email")
    auth.refresh("r")
    auth.user("acc")
    auth.set_password("acc", "p2")
    auth.enroll("acc", {})
    auth.challenge("acc", "f/1")
    auth.verify_factor("acc", "f1", "c1", "123456")
    auth.logout("acc")
    paths = [(m, u.split("/auth/v1", 1)[1]) for m, u, _, _ in opener.requests]
    assert paths[:3] == [("POST", "/token?grant_type=pkce"), ("POST", "/token?grant_type=password"),
                         ("POST", "/signup?redirect_to=https%3A%2F%2Fportal%2Fauth%2Fconfirm")]
    assert ("POST", "/factors/f%2F1/challenge") in paths and ("PUT", "/user") in paths
    assert opener.requests[1][2]["gotrue_meta_security"] == {"captcha_token": "cap"}
    assert "gotrue_meta_security" not in opener.requests[2][2]
    assert all(h["Apikey"] == "pk" for *_, h in opener.requests)
    assert opener.requests[6][3]["Authorization"] == "Bearer acc"
    assert auth.authorize_url("google", "https://portal/cb", "ch").startswith(
        "https://ref.supabase.co/auth/v1/authorize?provider=google&redirect_to=https%3A%2F%2Fportal%2Fcb")
    failing = supabase.Auth("https://ref.supabase.co", "pk", opener=Opener([(400, b'{"error_code": "weak_password"}'),
                                                                           (500, b"not json"), (401, b"{}")]))
    with pytest.raises(supabase.AuthError) as err:
        failing.sign_up("e", "p", None, "r")
    assert (err.value.status, err.value.code) == (400, "weak_password")
    with pytest.raises(supabase.AuthError, match="error"):
        failing.user("x")
    failing.logout("expired")  # already expired: nothing to revoke


def test_supabase_identity_and_claims():
    from prism_ledger.portal import supabase
    user = {"id": "u", "email": " Me@Corp.Example ", "email_confirmed_at": "t", "app_metadata": {"provider": "google"},
            "identities": [{"provider": "email"}, {"provider": "google", "identity_data": {"custom_claims": {"hd": "corp.example"}}}],
            "factors": [{"id": "f1", "factor_type": "totp", "status": "verified"},
                        {"id": "f2", "factor_type": "totp", "status": "unverified"}]}
    assert supabase.identity(user) == {"id": "u", "email": "me@corp.example", "verified": True, "provider": "google",
                                       "hd": "corp.example", "totp": ["f1"]}
    assert supabase.identity({"id": "u"}) == {"id": "u", "email": "", "verified": False, "provider": "email",
                                              "hd": None, "totp": []}
    assert supabase.claims("x.eyJhYWwiOiJhYWwyIn0.y") == {"aal": "aal2"}
    assert supabase.claims("garbage") == {}


# ----------------------------------------------------------------- portal data helpers
class FakePG:
    def __init__(self, rows):
        self.rows = rows

    def execute(self, *a):
        return self.rows


def test_uploaded_summaries_are_cleaned_before_charting():
    from prism_ledger.portal import data
    good = {"by_day": {"2026-12-01": 1, "<img>": 2, "0001-01-01": 3}, "by_skill_day_model": {"s": {"2026-12-01": {}, "x": {}},
            "bad": 1}, "first_fixed_day": "nope", "comp_by_day": "not a map"}
    rows = [("o1", {"session_key": "k1", "summary_json": json.dumps(good)}), ("o1", {"session_key": "k2", "summary_json": "{"}),
            ("o1", {"session_key": "k3", "summary_json": "[1]"}), ("o1", None),
            ("o2", {"session_key": "k4", "summary_json": json.dumps({"first_fixed_day": "2026-12-02"})})]
    out = data.session_summaries(FakePG(rows))
    assert [s["session_key"] for s in out] == ["k1", "k4"]
    assert out[0]["by_day"] == {"2026-12-01": 1} and out[0]["by_skill_day_model"] == {"s": {"2026-12-01": {}}}
    assert out[0]["first_fixed_day"] is None and out[1]["first_fixed_day"] == "2026-12-02" and out[1]["owner"] == "o2"
    report = data.sessions(FakePG(rows), None, None)
    assert report["totals"]["tokens"] == 0 and "suggestions" in report  # no usage in these summaries


def test_cache_evicts_oldest():
    from prism_ledger.portal import data
    cache = data.Cache(size=2)
    for n in range(3):
        cache.put(n, n)
    assert cache.get(0) is None and cache.get(1) == 1 and cache.get(2) == 2


def test_db_refuses_a_dirty_pooled_connection():
    from prism_ledger.portal.db import DB

    class Row:
        def __init__(self, value):
            self.value = value

        def fetchone(self):
            return self.value

    for value in ((False, ""), (True, '{"sub": "x"}')):
        with pytest.raises(RuntimeError, match="previous request"):
            DB._clean(type("PG", (), {"execute": lambda self, q, v=value: Row(v)})())
    assert os.environ.get("PORTAL_DATABASE_URL") is None
