"""The web front end: CSP-safe pages, the server contract's placeholders, and the local server."""

from __future__ import annotations

import http.client
import json
import re
import socket
import threading
import time
from pathlib import Path

import pytest

from prism_ledger import dashboard

WEB = Path(dashboard.__file__).with_name("web")
STATIC = WEB / "static"
STATIC_NAME = re.compile(r"^[a-z0-9-]+(/[a-z0-9-]+)*\.(js|css|svg)$")
DEFAULTS = {"message", "site_key", "version"}  # every page (Portal.page setdefault)
PLACEHOLDERS = {
    "signin.html": {"form", "captcha"}, "signup.html": {"form", "captcha"}, "reset.html": {"form", "captcha"},
    "newpassword.html": {"csrf"}, "mfa.html": {"csrf", "factor", "qr", "secret", "enrol"},
    "pending.html": {"email", "csrf", "status"}, "suspended.html": {"email", "csrf", "status"}, "app.html": set(),
}
PRIVACY = ("Your data is visible to you and to this portal's admins. Uploaded: spend, tokens, task status and "
           "dependencies. Never uploaded: prompts, transcripts, plan text, file paths.")


def pages():
    return sorted(WEB.glob("*.html"))


def static_files():
    return sorted(p for p in STATIC.rglob("*") if p.is_file())


def test_every_page_the_contract_names_exists():
    assert {p.name for p in pages()} == set(PLACEHOLDERS)
    portal = (Path(dashboard.__file__).parent / "portal" / "app.py").read_text()
    for name in set(re.findall(r'"([a-z]+\.html)"', portal)):
        assert (WEB / name).is_file(), name


@pytest.mark.parametrize("page", pages(), ids=lambda p: p.name)
def test_pages_have_no_inline_script_style_or_handlers(page):
    text = page.read_text()
    assert not re.search(r"<script(?![^>]*\ssrc=)[^>]*>", text, re.I), "inline <script>"
    assert not re.search(r"<style", text, re.I)
    assert not re.search(r"\sstyle\s*=", text, re.I)
    assert not re.search(r"\son[a-z]+\s*=", text, re.I)
    assert not re.search(r"javascript:", text, re.I)
    for ref in re.findall(r'(?:src|href)="/static/([^"?]+)', text):
        assert STATIC_NAME.match(ref) and (STATIC / ref).is_file(), ref


@pytest.mark.parametrize("page", pages(), ids=lambda p: p.name)
def test_pages_use_only_placeholders_the_server_fills(page):
    used = set(re.findall(r"\{\{(\w+)\}\}", page.read_text()))
    assert used <= DEFAULTS | PLACEHOLDERS[page.name], used - DEFAULTS - PLACEHOLDERS[page.name]
    assert not re.search(r"\{\{[^}]*\W[^}]*\}\}", page.read_text())  # no {{ if }} / loops: plain names only


def test_sign_in_pages_follow_the_contract():
    signin = (WEB / "signin.html").read_text()
    assert PRIVACY in signin
    assert 'action="/auth/password"' in signin and 'href="/auth/google"' in signin
    assert 'href="/sign-up"' in signin and 'href="/reset-password"' in signin
    for name, action, fields in (("signin.html", "/auth/password", ("email", "password", "form")),
                                 ("signup.html", "/auth/sign-up", ("email", "password", "form")),
                                 ("reset.html", "/auth/reset", ("email", "form")),
                                 ("newpassword.html", "/auth/new-password", ("password", "csrf")),
                                 ("mfa.html", "/auth/mfa", ("factor", "code", "csrf")),
                                 ("pending.html", "/auth/logout", ("csrf",)), ("suspended.html", "/auth/logout", ("csrf",))):
        text = (WEB / name).read_text()
        assert f'method="post" action="{action}"' in text, name
        for field in fields:
            assert f'name="{field}"' in text, (name, field)
    for name in ("signin.html", "signup.html", "reset.html"):
        text = (WEB / name).read_text()
        assert 'class="cf-turnstile" data-sitekey="{{site_key}}"' in text
        assert 'data-captcha="{{captcha}}"' in text and "/static/captcha.js" in text
    assert "12 characters" in (WEB / "signup.html").read_text()
    assert "Use a different Google account" in (WEB / "pending.html").read_text()
    app = (WEB / "app.html").read_text()
    assert '<script type="module" src="/static/app.js?v={{version}}"></script>' in app
    assert 'href="/static/app.css?v={{version}}"' in app
    assert app.index("<header") < app.index("<main") and "</header>" in app.split("<main")[0]  # header not inside main


def test_captcha_script_loads_turnstile_only_when_on():
    text = (STATIC / "captcha.js").read_text()
    assert 'dataset.captcha !== "on"' in text and "https://challenges.cloudflare.com/turnstile/v0/api.js" in text
    assert "innerHTML" not in text


def test_static_names_match_the_servers_rule():
    for path in static_files():
        assert STATIC_NAME.match(path.relative_to(STATIC).as_posix()), path


@pytest.mark.parametrize("path", [p for p in static_files() if p.suffix == ".js"], ids=lambda p: p.name)
def test_scripts_are_trusted_types_and_csp_safe(path):
    text = path.read_text()
    assert not re.search(r"\beval\s*\(|new\s+Function\b|document\.write|insertAdjacentHTML|outerHTML\s*=", text)
    assert not re.search(r"setAttribute\(\s*[\"'](style|on[a-z]+)[\"']", text)
    assert not re.search(r"\sstyle\s*=\s*[\"'\\]", text), "style attribute in generated markup"
    assert not re.search(r"\son[a-z]+\s*=\s*[\"'\\]", text), "event handler attribute in generated markup"
    assert not re.search(r"window\.confirm|\bconfirm\(|\balert\(|\bprompt\(", text)
    if path.name != "dom.js":
        assert "innerHTML" not in text, "innerHTML only through dom.js setHTML"
    else:
        assert len(re.findall(r"\.innerHTML\s*=", text)) == 1 and 'createPolicy("prism"' in text
    # every module a script loads exists
    for rel in re.findall(r"import\(`(\.{1,2}/[a-z0-9/-]+\.js)\$\{v\}`\)", text):
        assert (path.parent / rel).resolve().is_file(), rel


def test_every_route_has_a_page_module():
    router = (STATIC / "router.js").read_text()
    names = set(re.findall(r'/, "([a-z-]+)"\]', router)) | {"not-found"}
    assert {"overview", "work", "epic", "spend", "ai", "machines", "connect", "account", "admin-members",
            "admin-allowlist", "admin-audit"} <= names
    for name in names:
        assert (STATIC / "pages" / f"{name}.js").is_file(), name


def test_css_keeps_link_and_toggle_contrast():
    css = (STATIC / "app.css").read_text()
    assert "#257de0" not in css.split("a {")[1].split("}")[0]  # links are not the old 4.1:1 blue
    assert "prefers-reduced-motion" in css and ":focus-visible" in css


def _contrast(a: str, b: str) -> float:
    def lum(h):
        c = [int(h[i:i + 2], 16) / 255 for i in (1, 3, 5)]
        c = [x / 12.92 if x <= 0.03928 else ((x + 0.055) / 1.055) ** 2.4 for x in c]
        return 0.2126 * c[0] + 0.7152 * c[1] + 0.0722 * c[2]
    hi, lo = sorted((lum(a), lum(b)), reverse=True)
    return (hi + 0.05) / (lo + 0.05)


def test_palette_contrast_in_both_themes():
    css = (STATIC / "app.css").read_text()
    themes = re.findall(r"color-scheme: (light|dark);(.*?)\}", css, re.S)
    assert {t for t, _ in themes} == {"light", "dark"}
    for theme, block in themes:
        var = dict(re.findall(r"--([a-z0-9-]+): (#[0-9a-f]{6})", block))
        for surface in ("surface-1", "bg", "surface-2"):
            for text in ("text-primary", "text-secondary", "link"):
                assert _contrast(var[text], var[surface]) >= 4.5, (theme, text, surface)
        assert _contrast(var["on-accent"], var["accent"]) >= 4.5, theme      # the selected toggle
        for part in ("focus", "node-line", "control-line"):
            assert _contrast(var[part], var["surface-1"]) >= 3, (theme, part)  # non-text 3:1
        for status in ("good", "bad", "warn"):
            assert _contrast(var[status], var["surface-1"]) >= 4.5, (theme, status)
        assert _contrast(var["warn"], var["warn-bg"]) >= 4.5, theme


# ----------------------------------------------------------------- the local server


@pytest.fixture
def local_server(tmp_path, monkeypatch):
    monkeypatch.setenv("FACTORY_SQLITE_PATH", str(tmp_path / "missing-factory.db"))
    monkeypatch.setenv("TOKENS_SQLITE_PATH", str(tmp_path / "missing-tokens.db"))
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    threading.Thread(target=dashboard.serve, args=(None, port), daemon=True).start()
    for _ in range(100):
        if dashboard._dashboard_running(port):
            break
        time.sleep(0.05)
    return port


def _get(port, path, host=None):
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
    conn.request("GET", path, headers={"Host": host or f"127.0.0.1:{port}"})
    r = conn.getresponse()
    return r.status, dict(r.getheaders()), r.read()


def test_local_server_serves_the_app_and_its_files(local_server):
    port = local_server
    for path in ("/", "/work", "/work/acme/app/EPIC-1", "/spend", "/ai", "/admin/members", "/account"):
        status, headers, body = _get(port, path)
        assert status == 200, path
        assert headers["Content-Type"] == "text/html; charset=utf-8"
        assert headers["Content-Security-Policy"] == dashboard.CSP
        assert "require-trusted-types-for 'script'; trusted-types prism" in headers["Content-Security-Policy"]
        assert headers["X-Content-Type-Options"] == "nosniff"
        assert b"/static/app.js?v=" in body and b"{{" not in body
    status, headers, body = _get(port, "/static/app.js")
    assert status == 200 and headers["Content-Type"].startswith("text/javascript") and b"import" in body
    assert _get(port, "/static/pages/epic.js")[0] == 200
    assert _get(port, "/static/app.css")[1]["Content-Type"].startswith("text/css")
    assert _get(port, "/static/logo.svg")[1]["Content-Type"] == "image/svg+xml"
    for bad in ("/static/../dashboard.py", "/static/%2e%2e/dashboard.py", "/static/App.js", "/static/missing.js",
                "/static/app.js.map", "/static/pages", "/static/", "/nope", "/admin", "/api/nope"):
        assert _get(port, bad)[0] == 404, bad


def test_local_server_health_and_identity(local_server):
    port = local_server
    status, headers, body = _get(port, "/healthz")
    assert status == 200 and json.loads(body)["service"] == "prism-ledger-dashboard"
    assert "Content-Security-Policy" not in headers
    status, _, body = _get(port, "/api/me")
    assert status == 200 and json.loads(body) == {"mode": "local"}
    for path in ("/", "/healthz", "/api/me", "/static/app.js"):
        assert _get(port, path, host=f"evil.example:{port}")[0] == 403  # DNS rebinding
    assert dashboard._dashboard_running(port)


def test_running_detection_ignores_lookalikes(monkeypatch):
    answers = {"/healthz": (200, "application/json", b"not json"), "/": (200, "text/html; charset=utf-8", b"<p>other</p>")}
    monkeypatch.setattr(dashboard, "_get", lambda port, path: answers[path])
    assert dashboard._dashboard_running(1) is False
    answers["/healthz"] = (200, "application/json", b'{"service": "something-else"}')
    assert dashboard._dashboard_running(1) is False
    answers["/healthz"] = (200, "application/json", b"[1]")
    answers["/"] = None
    assert dashboard._dashboard_running(1) is False


def test_static_file_rules(monkeypatch, tmp_path):
    assert dashboard.static_file("../x.js") is None
    assert dashboard.static_file("x.py") is None
    assert dashboard.static_file("missing-file.js") is None
    assert dashboard.static_file("app.css")[1].startswith("text/css")
    monkeypatch.setattr(dashboard, "WEB", tmp_path)
    assert dashboard.static_file("app.js") is None


def test_version_falls_back_to_dev(monkeypatch):
    import importlib.metadata as md

    def missing(name):
        raise md.PackageNotFoundError(name)
    monkeypatch.setattr(md, "version", missing)
    assert dashboard._version() == "dev"
    assert b"version dev" in dashboard.app_page()
