"""This machine and the hosted portal: ``prism-ledger login``, ``push`` and ``logout``.

A machine never holds a database credential. ``login`` asks the portal for an
upload-only device token, approved by a signed-in member in the browser:

- loopback (default): the browser returns a one-time grant to a listener on this
  machine's 127.0.0.1, so an approval link sent to someone else gives the sender nothing;
- device code (``--device-code``, for machines without a browser): the member types
  the code this command prints at the portal's /connect page.

``push`` uploads in three steps (see :mod:`prism_ledger.ingest`): a manifest, the
rows the portal asks for, and a commit.
"""

from __future__ import annotations

import gzip
import hashlib
import json
import os
import platform
import secrets
import stat
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path
from urllib.parse import urlparse

from . import collect as c

BATCH_BYTES = 3_500_000  # Vercel accepts 4.5 MB request bodies; stay well under it, gzipped
RETRY_DELAYS = (5, 30, 120)


class ConnectError(RuntimeError):
    pass


def device_file() -> Path:
    return Path.home() / ".config" / "prism-ledger" / "device.json"


def load_device() -> dict | None:
    path = device_file()
    if path.is_symlink():
        raise ConnectError(f"{path} is a symlink; refusing to read a device token through it.")
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) and data.get("token") and data.get("portal") else None


def save_device(portal: str, token: str, device_id: str) -> Path:
    path = device_file()
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.is_symlink():
        raise ConnectError(f"{path} is a symlink; refusing to write a device token through it.")
    tmp = path.with_suffix(".tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | getattr(os, "O_NOFOLLOW", 0), 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        json.dump({"portal": portal, "token": token, "device": device_id}, fh)
    os.chmod(tmp, stat.S_IRUSR | stat.S_IWUSR)
    os.replace(tmp, path)
    return path


def portal_url(value: str) -> str:
    """The portal's origin: https, or http only on this machine (local development)."""
    url = urlparse(value.strip())
    local = url.hostname in ("127.0.0.1", "localhost")
    if url.scheme != "https" and not (url.scheme == "http" and local):
        raise ConnectError("The portal URL must start with https://")
    if not url.hostname or url.path not in ("", "/") or url.query or url.fragment or url.username or url.password:
        raise ConnectError("Give the portal's address only, such as https://example.vercel.app")
    return f"{url.scheme}://{url.netloc}"


def _request(method: str, url: str, body=None, token: str | None = None, timeout: float = 60):
    data, headers = None, {"Accept": "application/json", "User-Agent": f"prism-ledger/{_version()}"}
    if body is not None:
        raw = json.dumps(body, separators=(",", ":")).encode()
        data = gzip.compress(raw)
        headers.update({"Content-Type": "application/json", "Content-Encoding": "gzip"})
    if token:
        headers["Authorization"] = f"Bearer {token}"
    req = urllib.request.Request(url, data=data, method=method, headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:  # noqa: S310 (https or loopback only)
            return resp.status, json.loads(resp.read() or b"{}")
    except urllib.error.HTTPError as exc:
        try:
            payload = json.loads(exc.read() or b"{}")
        except ValueError:
            payload = {}
        return exc.code, payload


def _call(method: str, url: str, body=None, token=None, delays=RETRY_DELAYS, sleep=time.sleep):
    """``_request`` with retries on network errors and 5xx (cold starts, a paused database)."""
    for attempt, delay in enumerate((*delays, None), start=1):
        try:
            status, payload = _request(method, url, body, token)
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            if delay is None:
                raise ConnectError(f"The portal is unreachable ({type(exc).__name__}).") from None
        else:
            if status < 500 or delay is None:
                return status, payload
        print(f"prism-ledger: the portal did not answer (attempt {attempt}); retrying in {delay}s", file=sys.stderr)
        sleep(delay)
    raise AssertionError("unreachable")


def _version() -> str:
    from importlib.metadata import PackageNotFoundError, version
    try:
        return version("prism-ledger")
    except PackageNotFoundError:
        return "unknown"


def _hash(value: str) -> str:
    return hashlib.sha256(value.encode()).hexdigest()


def _machine() -> dict:
    return {"machine": c.host(save=True), "os": f"{platform.system()} {platform.release()}"[:60],
            "cli_version": _version()}


OUTCOMES = {
    "denied": "The request was denied in the browser.",
    "expired": "The request expired (10 minutes). Run `prism-ledger login` again.",
    "account_pending": "Your portal account is not active yet. Ask an admin to approve it, then log in again.",
    "missing": "The portal no longer knows this request. Run `prism-ledger login` again.",
}


def login(portal: str, device_code: bool = False, open_browser=None, wait=None, sleep=time.sleep,
          timeout: float = 600) -> dict:
    """Connect this machine to ``portal``; saves the device token and returns its summary."""
    import webbrowser

    portal = portal_url(portal)
    verifier = secrets.token_urlsafe(32)
    body = {**_machine(), "verifier_hash": _hash(verifier), "mode": "device" if device_code else "loopback"}
    listener = None
    if not device_code:
        listener = _Listener()
        body["port"] = listener.port
    try:
        status, req = _call("POST", f"{portal}/api/devices/request", body)
        if status != 200:
            raise ConnectError(req.get("error") or f"The portal refused the request ({status}).")
        grant = None
        if device_code:
            print(f"Open {portal}/connect and enter this code: {req['user_code']}\n"
                  f"Check that the portal shows this machine ({body['machine']}). The code expires in 10 minutes.")
        else:
            print(f"Approve this machine in your browser. If it does not open, visit:\n  {req['approve_url']}\n"
                  f"The page should show the code {req['user_code']}.")
            (open_browser or webbrowser.open)(req["approve_url"])
            grant = (wait or listener.wait)(req["id"], timeout)
            if grant is None:
                raise ConnectError(OUTCOMES["expired"])
        deadline = time.monotonic() + timeout
        while True:
            status, out = _call("POST", f"{portal}/api/devices/redeem",
                                {"id": req["id"], "verifier": verifier, "grant": grant})
            outcome = out.get("outcome")
            if status == 200 and outcome == "approved":
                path = save_device(portal, out["token"], out["device_id"])
                return {"portal": portal, "device": out["device_id"], "machine": out.get("machine"),
                        "saved": str(path)}
            if outcome != "waiting":
                raise ConnectError(OUTCOMES.get(outcome) or out.get("error") or f"Login failed ({status}).")
            if time.monotonic() > deadline:
                raise ConnectError(OUTCOMES["expired"])
            sleep(5)
    finally:
        if listener:
            listener.close()


class _Listener:
    """One-shot loopback listener for the browser's redirect with the grant."""

    def __init__(self):
        import http.server
        import threading

        self.result = {}
        self.done = threading.Event()
        outer = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def do_GET(self):
                from urllib.parse import parse_qs
                url = urlparse(self.path)
                q = parse_qs(url.query)
                if url.path == "/callback" and q.get("request") and q.get("grant"):
                    outer.result = {"id": q["request"][0], "grant": q["grant"][0]}
                    outer.done.set()
                    body = b"<!doctype html><title>Connected</title><p>This machine is connected. You can close this tab."
                    self.send_response(200)
                else:
                    body = b"not found"
                    self.send_response(404)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

        self.server = http.server.HTTPServer(("127.0.0.1", 0), Handler)
        self.port = self.server.server_address[1]
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def wait(self, request_id: str, timeout: float):
        if not self.done.wait(timeout) or self.result.get("id") != request_id:
            return None
        return self.result["grant"]

    def close(self):
        self.server.shutdown()
        self.server.server_close()


def logout() -> dict:
    """Forget this machine's token (revoke it in the portal's Machines page too)."""
    path = device_file()
    if path.is_symlink():
        raise ConnectError(f"{path} is a symlink; remove it yourself.")
    existed = path.exists()
    path.unlink(missing_ok=True)
    return {"removed": existed, "path": str(path)}


def _batches(rows, limit: int = BATCH_BYTES):
    batch, size = [], 2
    for row in rows:
        n = len(json.dumps(row, separators=(",", ":"), default=str)) + 1
        if batch and size + n > limit:
            yield batch
            batch, size = [], 2
        batch.append(row)
        size += n
    if batch:
        yield batch


def push(device: dict | None = None, delays=RETRY_DELAYS, sleep=time.sleep) -> dict:
    """Upload this machine's changes to the portal it is connected to."""
    device = device or load_device()
    if not device:
        raise ConnectError("This machine is not connected to a portal. Run `prism-ledger login --portal URL`.")
    portal, token = portal_url(device["portal"]), device["token"]
    source = c.factory_source()
    sources = c.gather(source)
    held = c.manifest(sources)

    def call(path, body):
        status, out = _call("POST", f"{portal}{path}", body, token, delays, sleep)
        if status == 401:
            raise ConnectError("The portal no longer accepts this machine's token. Run `prism-ledger login` again.")
        if status != 200:
            raise ConnectError(out.get("error") or f"The portal answered {status}.")
        return out

    started = call("/api/ingest/begin", {"manifest": held})
    need = {tuple(k) for k in started["need"]}
    rows = [[name, table, pk, data] for name, items in sources for table, pk, data in items
            if (name, table, pk) in need]
    for batch in _batches(rows):
        call("/api/ingest/rows", {"ingest": started["ingest"], "rows": batch})
    done = call("/api/ingest/commit", {"ingest": started["ingest"]})
    return {**done, "rows_seen": sum(len(r) for _, r in sources), "rows_sent": len(rows),
            "sources": [s for s, _ in sources]}
