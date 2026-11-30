"""Follow a Factory session log and show it readably in a terminal window.

The iTerm2 launcher opens one window per session running this module. It only
reads ``session.log`` (Claude Code ``stream-json`` events, one per line), so the
session keeps running whether or not the window is open. The viewer finishes
when the session has exited and the log is drained, or when Factory asks it to
(SIGTERM), then leaves the last screen up for a short while before it exits.

    python -m prism_factory.sessionview --pid 123 --pidfile viewer.pid --title "task-1 worker" session.log
"""

from __future__ import annotations

import argparse
import json
import os
import signal
import subprocess
import sys
import time
from pathlib import Path
from typing import Callable, TextIO

from .redact import redact_text

LINGER_SECONDS = 60
SUMMARY_KEYS = ("command", "file_path", "pattern", "path", "url", "description", "prompt")
MAX_LINE = 240
MAX_TEXT_LINES = 40


def _clip(text: str, limit: int = MAX_LINE) -> str:
    text = " ".join(str(text).split())
    return text if len(text) <= limit else text[: limit - 1] + "…"


def _tool_summary(tool_input) -> str:
    if not isinstance(tool_input, dict):
        return ""
    for key in SUMMARY_KEYS:
        if tool_input.get(key):
            return _clip(tool_input[key])
    return ""


def _result_text(content) -> str:
    if isinstance(content, list):
        return "\n".join(_result_text(part) for part in content)
    if isinstance(content, dict):
        return str(content.get("text", ""))
    return str(content or "")


def render(line: str) -> list[tuple[str, str]]:
    """Turn one log line into ``(style, text)`` rows; style is plain, tool, dim, error, or head."""
    line = line.rstrip("\n")
    if not line.strip():
        return []
    try:
        event = json.loads(line)
    except ValueError:
        return [("plain", redact_text(line))]  # sandbox or launcher output that is not an event
    if not isinstance(event, dict):
        return [("plain", redact_text(line))]
    kind = event.get("type")
    rows: list[tuple[str, str]] = []
    if kind == "system" and event.get("subtype") == "init":
        rows.append(("head", f"● session started · model {event.get('model', '?')} · {event.get('cwd', '')}"))
    elif kind == "assistant":
        for block in (event.get("message") or {}).get("content") or []:
            if not isinstance(block, dict):
                continue
            if block.get("type") == "text" and block.get("text", "").strip():
                lines = redact_text(block["text"]).strip().splitlines()
                rows += [("plain", text) for text in lines[:MAX_TEXT_LINES]]
                if len(lines) > MAX_TEXT_LINES:
                    rows.append(("dim", f"  … {len(lines) - MAX_TEXT_LINES} more lines"))
            elif block.get("type") == "tool_use":
                rows.append(("tool", f"▶ {block.get('name', 'tool')} {redact_text(_tool_summary(block.get('input')))}"
                              .rstrip()))
    elif kind == "user":
        for block in (event.get("message") or {}).get("content") or []:
            if not isinstance(block, dict) or block.get("type") != "tool_result":
                continue
            text = redact_text(_result_text(block.get("content"))).strip().splitlines()
            first = _clip(text[0]) if text else "(no output)"
            more = f"  (+{len(text) - 1} lines)" if len(text) > 1 else ""
            rows.append(("error" if block.get("is_error") else "dim", f"  ↳ {first}{more}"))
    elif kind == "result":
        cost = event.get("total_cost_usd")
        seconds = (event.get("duration_ms") or 0) / 1000
        parts = [str(event.get("subtype", "done")), f"{event.get('num_turns', '?')} turns", f"{seconds:.0f}s"]
        if cost is not None:
            parts.append(f"${float(cost):.2f}")
        rows.append(("error" if event.get("is_error") else "head", "■ session result · " + " · ".join(parts)))
        text = redact_text(str(event.get("result") or "")).strip().splitlines()
        rows += [("plain", t) for t in text[:MAX_TEXT_LINES]]
    return rows


_STYLES = {"tool": "\033[1m", "dim": "\033[2m", "error": "\033[31m", "head": "\033[1;36m"}


def _write(out: TextIO, rows: list[tuple[str, str]], color: bool) -> None:
    for style, text in rows:
        if color and style in _STYLES:
            out.write(f"{_STYLES[style]}{text}\033[0m\n")
        else:
            out.write(text + "\n")
    out.flush()


def session_alive(pid: int) -> bool:
    """True while ``pid`` runs; a zombie waiting for Factory to reap it counts as exited."""
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    stat = subprocess.run(["ps", "-o", "stat=", "-p", str(pid)], capture_output=True, text=True,
                          check=False).stdout.strip()
    return bool(stat) and not stat.startswith("Z")


def follow(log_path: Path, pid: int, *, out: TextIO, color: bool = False, poll: float = 0.5,
           alive: Callable[[int], bool] = session_alive, sleep: Callable[[float], None] = time.sleep,
           stop: Callable[[], bool] = lambda: False, idle_check: float = 2.0) -> int:
    """Print the log's events as they arrive; return how many lines were read."""
    offset, pending, count, idle = 0, b"", 0, idle_check
    while True:
        chunk = b""
        try:
            with open(log_path, "rb") as handle:
                handle.seek(offset)
                chunk = handle.read()
        except FileNotFoundError:
            pass
        if chunk:
            offset += len(chunk)
            pending += chunk
            *lines, pending = pending.split(b"\n")
            for raw in lines:
                count += 1
                _write(out, render(raw.decode("utf-8", "replace")), color)
            idle = 0.0
            continue
        idle += poll
        if stop() or (idle >= idle_check and not alive(pid)):
            if pending:
                count += 1
                _write(out, render(pending.decode("utf-8", "replace")), color)
            return count
        if idle >= idle_check:
            idle = 0.0
        sleep(poll)


def main(argv: list[str] | None = None, *, out: TextIO = sys.stdout,
         sleep: Callable[[float], None] = time.sleep) -> int:
    parser = argparse.ArgumentParser(prog="prism_factory.sessionview", description=__doc__.splitlines()[0])
    parser.add_argument("log", type=Path)
    parser.add_argument("--pid", type=int, required=True, help="the session's pid")
    parser.add_argument("--pidfile", type=Path, help="where to record this viewer's pid")
    parser.add_argument("--title", default="")
    parser.add_argument("--linger", type=float, default=LINGER_SECONDS,
                        help="seconds to keep the last screen up after the session ends")
    args = parser.parse_args(argv)
    linger = max(0.0, args.linger)
    if args.pidfile:
        args.pidfile.write_text(str(os.getpid()))
    stopping = {"flag": False}

    def _stop(signum, frame):  # noqa: ARG001 - signal handler signature
        stopping["flag"] = True

    signal.signal(signal.SIGTERM, _stop)
    color = out.isatty()
    if color and args.title:
        out.write(f"\033]0;{args.title}\007")  # window and tab title; iTerm2 otherwise shows the program name
    _write(out, [("head", f"Factory session · {args.title}".rstrip(" ·")), ("dim", f"log: {args.log}"),
                 ("dim", "This window only shows the session; closing it does not stop the session.")], color)
    try:
        follow(args.log, args.pid, out=out, color=color, sleep=sleep, stop=lambda: stopping["flag"])
        _write(out, [("head", f"Session ended. This window closes in {linger:.0f}s.")], color)
        sleep(linger)
    except KeyboardInterrupt:
        pass
    finally:
        if args.pidfile:
            try:
                args.pidfile.unlink()
            except FileNotFoundError:
                pass
    return 0


if __name__ == "__main__":  # pragma: no cover
    sys.exit(main())
