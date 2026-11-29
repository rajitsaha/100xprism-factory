"""_factory_live — a fast, read-only live snapshot of every software factory on this machine.

The dashboard polls `live_snapshot()` every few seconds (GET /api/factory). It reads the plain-file state
`factory.py` writes (factory.json, state/<task>/status.json, meta.json, review-rN.json, *.log) plus ONE `ps`
call per snapshot, and decorates it with git commits, GitHub PR/CI status and harness versions.

Nothing here writes to a factory. Slow sources (gh, harness --version, the full metrics pass) refresh in a
background thread and the snapshot serves the last good value, so a poll never waits on the network.

Privacy: process command lines are never returned (agent argv carries the whole prompt); only the program
basename and a short first argument. Live activity summarizes event types without command arguments or prose.
"""
from __future__ import annotations

import glob
import importlib.util
import json
import os
import platform
import re
import shutil
import stat
import subprocess
import sys
import threading
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
TAIL_BYTES = 64 * 1024
TAIL_EVENTS = 15
ACTIVE_SECONDS = 90
GH_TTL = 60.0
GIT_TTL = 20.0
METRICS_TTL = 15.0
VERSION_TTL = 3600.0
HARNESS_TOOLS = ("claude", "codex", "cursor", "pi")
# Background refresh for slow sources. Tests set this False to make every fetch synchronous.
BACKGROUND = True

_lock = threading.Lock()
_cache: dict = {}
_inflight: set = set()
_modules: dict = {}


def _load(name: str, path: Path):
    mod = _modules.get(name)
    if mod is None:
        spec = importlib.util.spec_from_file_location(name, path)
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        _modules[name] = mod
    return mod


def factory_mod():
    return _load("_factory_engine", HERE / "factory.py")


# ----------------------------------------------------------------------------- injectable process calls
def run_ps() -> str:
    try:
        return subprocess.run(["ps", "-A", "-o", "pid=,ppid=,uid=,pcpu=,rss=,etime=,command="], capture_output=True,
                              text=True, timeout=8).stdout
    except (OSError, subprocess.SubprocessError):
        return ""


def run_git(repo: str, *args) -> str | None:
    try:
        r = subprocess.run(["git", "-C", repo, *args], capture_output=True, text=True, timeout=3)
    except (OSError, subprocess.SubprocessError):
        return None
    return r.stdout.strip() if r.returncode == 0 else None


def run_gh(repo: str) -> list | None:
    if not shutil.which("gh"):
        return None
    try:
        r = subprocess.run(["gh", "pr", "list", "--state", "all", "--limit", "100", "--json",
                            "number,state,title,url,reviewDecision,statusCheckRollup,headRefName"],
                           cwd=repo, capture_output=True, text=True, timeout=10)
    except (OSError, subprocess.SubprocessError):
        return None
    if r.returncode != 0:
        return None
    try:
        data = json.loads(r.stdout or "[]")
    except ValueError:
        return None
    return data if isinstance(data, list) else None


KNOWN_BINS = ("claude", "codex", "cursor-agent", "pi")


def run_version(binary: str) -> str | None:
    if binary not in KNOWN_BINS:  # never execute a program named by factory.json
        return None
    path = shutil.which(binary)
    if not path:
        return None
    try:
        r = subprocess.run([path, "--version"], capture_output=True, text=True, timeout=2,
                           stdin=subprocess.DEVNULL)
    except (OSError, subprocess.SubprocessError):
        return None
    line = (r.stdout or r.stderr or "").strip().splitlines()
    return line[0][:60] if line else None


def which(binary: str) -> str | None:
    return shutil.which(binary)


# ----------------------------------------------------------------------------- cache
def cached(key, ttl: float, fn, background: bool = False):
    """Value of fn() at most `ttl` old. A background entry serves the stale value (None at first) while it
    refreshes on a thread, so the caller never blocks on a slow source."""
    now = time.monotonic()
    with _lock:
        hit = _cache.get(key)
        fresh = hit is not None and now - hit[0] < ttl
        if fresh:
            return hit[1]
        if background and BACKGROUND:
            if key not in _inflight:
                _inflight.add(key)
                threading.Thread(target=_refresh, args=(key, fn), daemon=True).start()
            return hit[1] if hit else None
    value = fn()
    with _lock:
        _cache[key] = (time.monotonic(), value)
    return value


def _refresh(key, fn):
    try:
        value = fn()
    except Exception:
        value = None
    with _lock:
        _cache[key] = (time.monotonic(), value)
        _inflight.discard(key)


def clear_cache():
    with _lock:
        _cache.clear()
        _inflight.clear()


# ----------------------------------------------------------------------------- helpers
def _json(path: Path, default=None):
    try:
        return json.loads(Path(path).read_text())
    except (OSError, ValueError):
        return default


def _etime(text: str) -> int:
    """ps etime ([[dd-]hh:]mm:ss) -> seconds."""
    days, _, rest = text.rpartition("-")
    parts = [int(p) for p in rest.split(":") if p.isdigit()]
    secs = 0
    for p in parts:
        secs = secs * 60 + p
    return secs + (int(days) * 86400 if days.isdigit() else 0)


def harness_of(name: str) -> str:
    n = name.lower()
    if n in ("claude", "codex", "pi"):
        return n
    if n in ("cursor-agent", "cursor"):
        return "cursor"
    if n.startswith("python") or n.endswith(".py"):
        return "python"
    if n in ("node", "bun", "deno"):
        return "node"
    return "other"


def parse_ps(text: str, uid: int | None = None) -> dict:
    """pid -> {pid, ppid, cpu, rss_mb, elapsed_s, name, arg, argv} for the current user's processes only.
    argv stays internal (never returned). Another user's process can neither name a factory nor join a tree."""
    uid = os.getuid() if uid is None else uid
    procs = {}
    for line in text.splitlines():
        parts = line.split(None, 6)
        if len(parts) < 7:
            continue
        try:
            pid, ppid, puid, cpu, rss = int(parts[0]), int(parts[1]), int(parts[2]), float(parts[3]), int(parts[4])
        except ValueError:
            continue
        if puid != uid:
            continue
        parts = [parts[0], parts[1], parts[3], parts[4], parts[5], parts[6]]
        argv = parts[5].split()
        exe = os.path.basename(argv[0]) if argv else "?"
        harness = harness_of(exe)
        rest = argv[1:]
        if exe.lower().startswith("python") and rest and rest[0].endswith(".py"):
            exe, rest = os.path.basename(rest[0]), rest[1:]
        elif exe == "node" and rest and not rest[0].startswith("-"):
            exe, rest = os.path.basename(rest[0]), rest[1:]
        # Agent CLIs take the prompt as a positional argument, so only our own scripts get an arg (a subcommand).
        arg = next((a for a in rest if not a.startswith("-")), "") if exe.endswith(".py") else ""
        procs[pid] = {"pid": pid, "ppid": ppid, "cpu": cpu, "rss_mb": round(rss / 1024, 1),
                      "elapsed_s": _etime(parts[4]), "name": exe[:40], "arg": os.path.basename(arg)[:40],
                      "harness": harness,
                      "argv": parts[5]}
    return procs


def public_proc(p: dict) -> dict:
    return {"pid": p["pid"], "ppid": p["ppid"], "name": p["name"], "arg": p["arg"], "cpu": p["cpu"],
            "rss_mb": p["rss_mb"], "elapsed_s": p["elapsed_s"], "harness": p["harness"]}


def descendants(procs: dict, root: int) -> list[dict]:
    if root not in procs:
        return []
    kids: dict = {}
    for p in procs.values():
        kids.setdefault(p["ppid"], []).append(p["pid"])
    out, stack, seen = [], [root], set()
    while stack:
        pid = stack.pop(0)
        if pid in seen or pid not in procs:
            continue
        seen.add(pid)
        out.append(procs[pid])
        stack.extend(sorted(kids.get(pid, [])))
    return out


def owned_by_me(p, regular: bool = False) -> bool:
    """True when `p` exists and belongs to the current user. With regular=True it must also be a regular file
    reached without a symlink. The snapshot reads and probes only what this user owns: anything else could
    have been planted by another account."""
    try:
        st = os.lstat(p) if regular else os.stat(p)
    except (OSError, TypeError, ValueError):
        return False
    return st.st_uid == os.getuid() and (stat.S_ISREG(st.st_mode) if regular else stat.S_ISDIR(st.st_mode))


FACTORY_PROC = re.compile(r"factory\.py\s+(run|task|supervise)\s+(/\S+)")


def home_dir(home=None) -> Path:
    return Path(home).expanduser() if home else Path.home()


def registry_path(home=None) -> Path:
    env = os.environ.get("FACTORY_REGISTRY")
    return Path(env).expanduser() if env else home_dir(home) / ".100xprism" / "factory" / "registry.json"


def discover(procs: dict, home=None) -> list[Path]:
    seen, out = set(), []

    def add(p):
        try:
            p = Path(p).expanduser().resolve()
        except (OSError, RuntimeError):
            return
        if p in seen or not owned_by_me(p) or not owned_by_me(p / "factory.json", regular=True):
            return
        seen.add(p)
        out.append(p)

    reg = _json(registry_path(home), {}) or {}
    for d in reg.get("factories") or []:
        if isinstance(d, str):
            add(d)
    for cfg in sorted(glob.glob(str(home_dir(home) / ".100xprism" / "factory" / "*" / "factory.json"))):
        add(Path(cfg).parent)
    for p in procs.values():
        m = FACTORY_PROC.search(p["argv"])
        if m:
            add(m.group(2))
    return out


# ----------------------------------------------------------------------------- log tails
def _short(text, n=160) -> str:
    text = " ".join(str(text).split())
    return text if len(text) <= n else text[:n - 1] + "…"


def _tool_summary(name: str) -> str:
    return name if name in {"Bash", "Read", "Edit", "Write", "Glob", "Grep", "Task", "read", "bash", "edit", "write"} else "Tool invoked"


def tail_lines(path: Path) -> list[str]:
    try:
        with open(path, "rb") as fh:
            fh.seek(0, os.SEEK_END)
            size = fh.tell()
            fh.seek(max(0, size - TAIL_BYTES))
            data = fh.read()
    except OSError:
        return []
    lines = data.decode("utf-8", "ignore").splitlines()
    return lines[1:] if size > TAIL_BYTES and lines else lines


def parse_tail(lines: list[str]) -> dict:
    """Vendor-tolerant digest of the end of a session log: recent events, current model, context fill."""
    events, model, ctx, t_inv = [], None, None, None

    def ev(kind, text):
        events.append({"t": t_inv, "kind": kind, "text": _short(text)})

    for line in lines:
        line = line.strip()
        if not line:
            continue
        try:
            e = json.loads(line)
        except ValueError:
            ev("text", "Log output")
            continue
        if not isinstance(e, dict):
            continue
        typ = e.get("type")
        if typ == "factory.invocation":
            t_inv = e.get("t")
            model = e.get("model") or model
            ev("system", f"{'resumed' if e.get('resume') else 'started'} {e.get('tool') or 'agent'}"
                         f"{' · ' + str(e['model']) if e.get('model') else ''}")
        elif typ == "system":
            model = e.get("model") or model
            if e.get("subtype") == "init":
                ev("system", f"session init{' · ' + str(e['model']) if e.get('model') else ''}")
        elif typ == "assistant" and isinstance(e.get("message"), dict):
            msg = e["message"]
            model = msg.get("model") or model
            u = msg.get("usage") if isinstance(msg.get("usage"), dict) else None
            if u:
                ctx = int(sum(int(u.get(k) or 0) for k in
                              ("input_tokens", "cache_read_input_tokens", "cache_creation_input_tokens")))
            for c in msg.get("content") or []:
                if not isinstance(c, dict):
                    continue
                if c.get("type") == "tool_use":
                    ev("tool", _tool_summary(str(c.get("name") or "")))
                elif c.get("type") == "text" and str(c.get("text", "")).strip():
                    ev("text", "Assistant update")
                elif c.get("type") == "thinking":
                    ev("text", "thinking…")
        elif typ == "result":
            cost = e.get("total_cost_usd")
            ev("result", f"finished{' (error)' if e.get('is_error') else ''}"
                         f"{f' · ${float(cost):.2f}' if cost else ''}")
        elif typ in ("thread.started",):
            ev("system", "codex thread started")
        elif typ in ("item.started", "item.completed") and isinstance(e.get("item"), dict):
            it = e["item"]
            it_t = it.get("type")
            if it_t == "command_execution" and typ == "item.started":
                ev("tool", "Shell command started")
            elif it_t in ("agent_message", "assistant_message") and it.get("text"):
                ev("text", "Assistant update")
            elif it_t == "reasoning":
                ev("text", "thinking…")
            elif it_t == "file_change" and typ == "item.completed":
                ev("tool", "Files changed")
        elif typ in ("turn.completed", "turn.failed") and isinstance(e.get("usage"), dict):
            u = e["usage"]
            ctx = int(u.get("input_tokens") or 0) or ctx
            ev("result", "turn failed" if typ == "turn.failed" else "turn completed")
        elif typ in ("agent_end", "error"):
            ev("result", "error" if typ == "error" else "agent finished")
        elif typ == "tool_execution_start":
            ev("tool", _tool_summary(str(e.get("toolName") or "")))
    last = events[-1]["text"] if events else None
    return {"tail": events[-TAIL_EVENTS:], "activity": last, "model": model, "context_tokens": ctx}


def _log_totals(path: Path) -> dict:
    st = path.stat()
    key = ("logtotals", str(path), st.st_mtime, st.st_size)

    def compute():
        rs = factory_mod().session_results(path)
        return {"tokens": sum(int(r.get("tokens") or 0) for r in rs),
                "cost_usd": round(sum(float(r.get("total_cost_usd") or 0) for r in rs), 4),
                "sessions": len(rs)}
    return cached(key, 1e9, compute)


# ----------------------------------------------------------------------------- git / GitHub
REF = re.compile(r"[A-Za-z0-9._/-]+")


def safe_ref(ref) -> bool:
    """A branch/base name we are willing to hand to git: plain characters, no option or range syntax."""
    ref = str(ref or "")
    return bool(REF.fullmatch(ref)) and not ref.startswith("-") and ".." not in ref


def _commits(repo: str, base: str, branch: str) -> tuple[int, dict | None]:
    if not (safe_ref(base) and safe_ref(branch) and owned_by_me(repo)):
        return 0, None

    def compute():
        if run_git(repo, "rev-parse", "-q", "--verify", "--end-of-options", f"refs/heads/{branch}") is None:
            return 0, None
        n = run_git(repo, "rev-list", "--count", "--end-of-options", f"{base}..{branch}")
        last = run_git(repo, "log", "-1", "--format=%H%x00%s%x00%ct", "--end-of-options", branch)
        lc = None
        if last and last.count("\x00") == 2:
            sha, subj, ct = last.split("\x00")
            lc = {"sha": sha[:12], "subject": _short(subj, 100), "t": int(ct) if ct.isdigit() else None}
        return (int(n) if n and n.isdigit() else 0), lc
    return cached(("git", repo, base, branch), GIT_TTL, compute)


def _github_remote(repo: str) -> bool:
    url = cached(("remote", repo), 300.0, lambda: run_git(repo, "remote", "get-url", "origin"))
    return bool(url and "github.com" in url)


def _check_counts(rollup) -> dict:
    out = {"pass": 0, "fail": 0, "pending": 0}
    for c in rollup or []:
        if not isinstance(c, dict):
            continue
        concl = str(c.get("conclusion") or c.get("state") or "").upper()
        status = str(c.get("status") or "").upper()
        if c.get("__typename") == "CheckRun" and status and status != "COMPLETED":
            out["pending"] += 1
        elif concl in ("SUCCESS", "NEUTRAL", "SKIPPED"):
            out["pass"] += 1
        elif concl in ("PENDING", "EXPECTED", "QUEUED", "IN_PROGRESS", ""):
            out["pending"] += 1
        else:
            out["fail"] += 1
    return out


def _prs(repo: str) -> list:
    # Demos and screenshots: FACTORY_LIVE_PR_FIXTURE names a JSON file {"<repo path>" | "*": [gh pr rows]}
    # that stands in for `gh pr list`, so a synthetic factory can show PR and CI state offline.
    fixture = os.environ.get("FACTORY_LIVE_PR_FIXTURE")
    if fixture:
        data = _json(fixture, {}) or {}
        rows = data.get(repo) or data.get("*") if isinstance(data, dict) else None
        return rows if isinstance(rows, list) else []
    if not owned_by_me(repo) or not _github_remote(repo):
        return []
    return cached(("gh", repo), GH_TTL, lambda: run_gh(repo), background=True) or []


def pr_status(prs: list, number, branch: str) -> dict | None:
    pick = None
    for p in prs:
        if not isinstance(p, dict):
            continue
        if number and p.get("number") == number:
            pick = p
            break
        if pick is None and p.get("headRefName") == branch:
            pick = p
    if not pick:
        return None
    return {"number": pick.get("number"), "state": pick.get("state"), "title": _short(pick.get("title", ""), 120),
            "url": pick.get("url"), "review_decision": pick.get("reviewDecision") or None,
            "checks": _check_counts(pick.get("statusCheckRollup"))}


# ----------------------------------------------------------------------------- one factory
def _role_of(key: str) -> str:
    if key.startswith("review"):
        return "review"
    if key.startswith("red"):
        return "red_review"
    if key.startswith("plan"):
        return "plan_review"
    return key if key in ("impl", "supervisor") else "impl"


def _title(brief: str) -> str:
    first = re.split(r"(?<=[.!?])\s", " ".join(str(brief or "").split()), maxsplit=1)[0]
    return _short(first, 120)


def _size(p) -> int:
    try:
        return Path(p).stat().st_size
    except (OSError, TypeError):
        return 0


def _metrics(root: Path) -> dict | None:
    keep = ("cost_usd", "tokens", "review_tokens", "sessions", "first_pass_approval_pct", "mean_rounds_to_approve",
            "blocking_defects_caught", "autonomy_rate_pct", "makespan_hours", "avg_concurrency", "crash_retries",
            "usage_limit_waits", "holdout_failures", "tasks_completed", "tasks_started", "completion_rate_pct")

    def compute():
        m = factory_mod().compute_metrics(root)
        return {k: m.get(k) for k in keep}
    return cached(("metrics", str(root)), METRICS_TTL, compute, background=True)


def factory_snapshot(root: Path, procs: dict, now: float) -> dict | None:
    fx = factory_mod()
    raw = _json(root / "factory.json")
    if not isinstance(raw, dict):
        return None
    cfg = {**fx.DEFAULTS, **raw}
    cfg["merge"] = {**fx.DEFAULTS["merge"], **(raw.get("merge") or {})}
    tasks = [t for t in cfg.get("tasks") or [] if isinstance(t, dict) and t.get("id")]
    state_dir = root / "state"

    class _F:  # task_state only needs .state
        state = state_dir
    repo = str(Path(str(cfg.get("repo") or root)).expanduser())
    base = cfg.get("base") or "main"
    prs = _prs(repo) if Path(repo).is_dir() else []  # _prs only runs gh in a repo this user owns

    pidf = state_dir / "scheduler.pid"
    try:
        spid = int(pidf.read_text().strip())
    except (OSError, ValueError):
        spid = None
    sp = procs.get(spid) if spid else None
    scheduler = {"pid": spid, "alive": bool(sp), "cpu": sp["cpu"] if sp else None,
                 "rss_mb": sp["rss_mb"] if sp else None, "elapsed_s": sp["elapsed_s"] if sp else None}

    lim = _json(state_dir / "usage_limit.json")
    usage_limit = ({"until": lim.get("until"), "by": lim.get("by"), "text": _short(lim.get("text", ""), 200)}
                   if isinstance(lim, dict) and float(lim.get("until") or 0) > now else None)
    attention = _json(state_dir / "attention.json") or None

    try:
        an = fx.analyse(cfg) if not fx.validate(cfg) else {}
    except Exception:
        an = {}

    max_rounds_default = int(cfg.get("max_review_rounds") or 6)
    rules_p = cfg.get("project_rules")
    rules_chars = 0
    if rules_p:
        rp = Path(rules_p).expanduser()
        rules_chars = _size(rp if rp.is_absolute() else root / rp)
    tmpl = root / "prompts" / "worker.md"
    prompt_chars = _size(tmpl if tmpl.exists() else fx.TEMPLATES / "worker.md")

    out_tasks, counts = [], {"done": 0, "approved": 0, "running": 0, "pending": 0, "held": 0, "attention": 0}
    for t in tasks:
        tid = t["id"]
        sd = state_dir / tid
        try:
            state, st = fx.task_state(_F, tid)
        except Exception:
            state, st = "pending", {}
        meta = _json(sd / "meta.json", {}) or {}
        if state == "done":
            counts["done"] += 1
        elif state == "approved":
            counts["approved"] += 1
        elif state in ("pending",):
            counts["pending"] += 1
        elif state == "held":
            counts["held"] += 1
        elif state in fx.ATTENTION_STATES:
            counts["attention"] += 1
        else:
            counts["running"] += 1
        reviews = []
        for p in sorted(sd.glob("review-r*.json"), key=lambda p: int(re.findall(r"\d+", p.name)[0])):
            if ".stale" in p.name or ".untrusted" in p.name:
                continue
            r = _json(p, {}) or {}
            reviews.append({"round": int(re.findall(r"\d+", p.name)[0]), "verdict": r.get("verdict"),
                            "blocking": len(r.get("blocking") or []),
                            "nonblocking": len(r.get("nonblocking") or [])})
        sessions = [{"key": k, "role": _role_of(k), "tool": v.get("tool"), "model": v.get("model"),
                     "provider": v.get("provider"), "started": bool(v.get("started"))}
                    for k, v in (meta.get("sessions") or {}).items() if isinstance(v, dict)]
        runner = st.get("pid")
        try:
            runner = int(runner) if runner else None
        except (TypeError, ValueError):
            runner = None
        running = state not in ("pending", "held") and state not in fx.TERMINAL_STATES and state != "approved"
        processes = [public_proc(p) for p in descendants(procs, runner)] if runner and running else []
        logs = [p for p in sd.glob("*.log") if p.name != "runner.log" and owned_by_me(p, regular=True)] if sd.is_dir() else []
        live = {"log": None, "active": False, "activity": None, "tail": [], "model": None,
                "context_tokens": None, "tokens": 0, "cost_usd": 0.0}
        for lp in logs:
            try:
                tot = _log_totals(lp)
            except OSError:
                continue
            live["tokens"] += tot["tokens"]
            live["cost_usd"] = round(live["cost_usd"] + tot["cost_usd"], 4)
        if logs:
            latest = max(logs, key=lambda p: p.stat().st_mtime)
            digest = parse_tail(tail_lines(latest))
            live.update(log=latest.name, active=now - latest.stat().st_mtime < ACTIVE_SECONDS, **digest)
        branch = t.get("branch") or ""
        commits, last_commit = _commits(repo, t.get("base") or base, branch) if branch and Path(repo).is_dir() \
            else (0, None)
        pr = st.get("pr")
        out_tasks.append({
            "id": tid, "title": _title(t.get("brief")), "priority": t.get("priority", 0),
            "deps": list(t.get("deps") or []), "branch": branch, "state": state,
            "phase": meta.get("phase") or st.get("phase"), "round": meta.get("round", st.get("round", 0)),
            "max_rounds": int(t.get("max_review_rounds") or max_rounds_default) + int(meta.get("extra_rounds", 0)),
            "pr": pr, "head": st.get("head"), "reason": st.get("reason"),
            "owner_actions": st.get("owner_actions") or [], "updated": st.get("updated"),
            "history": st.get("history") or [], "red_approved": (sd / "red-approval.md").exists(),
            "reviews": reviews, "holdout": bool(t.get("holdout")),
            "holdout_failures": meta.get("holdout_failures", 0), "commits": commits, "last_commit": last_commit,
            "pr_status": pr_status(prs, pr, branch),
            "agents": {role: {k: fx.agent_for(cfg, role, t).get(k) for k in ("tool", "model", "provider")}
                       for role in ("impl", "review", "red_review")},
            "sessions": sessions, "processes": processes, "live": live,
            "context": {"prompt_chars": prompt_chars, "brief_chars": len(str(t.get("brief") or "")),
                        "project_rules_chars": rules_chars, "add_dirs": [str(d) for d in cfg.get("add_dirs") or []]},
        })
    total = len(out_tasks)
    complete = counts["done"]
    return {
        "dir": str(root), "name": cfg.get("name") or root.name, "repo": repo, "base": base,
        "merge_mode": cfg["merge"].get("mode"), "max_parallel": cfg.get("max_parallel"),
        "launcher": cfg.get("launcher"), "scheduler": scheduler, "usage_limit": usage_limit,
        "attention": attention,
        "progress": {"total": total, **counts, "pct": round(100 * complete / total, 1) if total else 0.0},
        "waves": an.get("waves") or [], "critical_path": an.get("critical_path") or [],
        "agents": {role: {k: fx.agent_for(cfg, role).get(k) for k in ("tool", "model", "provider")}
                   for role in fx.ROLES},
        "gates": {"red_review": bool(cfg.get("red_review", True)),
                  "holdout_tasks": sum(1 for t in tasks if t.get("holdout")),
                  "merge_mode": cfg["merge"].get("mode"), "review_rounds_max": max_rounds_default},
        "metrics": _metrics(root),
        "tasks": out_tasks,
        "_vendors": sorted(set(HARNESS_TOOLS) | set((cfg.get("vendors") or {}).keys())),
        "_vendor_bins": {k: (v or {}).get("bin") for k, v in (cfg.get("vendors") or {}).items()},
    }


# ----------------------------------------------------------------------------- stack
def stack_snapshot(factories: list[dict], procs: dict) -> dict:
    fx = factory_mod()
    tools, bins = set(HARNESS_TOOLS), {}
    for f in factories:
        tools |= set(f.get("_vendors") or [])
        bins.update({k: v for k, v in (f.get("_vendor_bins") or {}).items() if v})
    live_by_harness: dict = {}
    for f in factories:
        for t in f["tasks"]:
            for p in t["processes"]:
                if p["harness"] in tools:
                    live_by_harness[p["harness"]] = live_by_harness.get(p["harness"], 0) + 1
    roles_by_tool: dict = {}
    models: dict = {}
    for f in factories:
        for role, a in f["agents"].items():
            roles_by_tool.setdefault(a.get("tool") or "claude", set()).add(role)
        for t in f["tasks"]:
            for role, a in (t.get("agents") or {}).items():
                k = (a.get("tool") or "claude", a.get("model") or "(cli default)", a.get("provider") or None)
                m = models.setdefault(k, {"tool": k[0], "model": k[1], "provider": k[2], "roles": set(),
                                          "live_sessions": 0, "tasks": set()})
                m["roles"].add(role)
                roles_by_tool.setdefault(k[0], set()).add(role)
            live_log = t["live"]["log"] if t["live"]["active"] and t["processes"] else None
            for s in t["sessions"]:
                k = (s.get("tool") or "claude", s.get("model") or "(cli default)", s.get("provider") or None)
                m = models.setdefault(k, {"tool": k[0], "model": k[1], "provider": k[2], "roles": set(),
                                          "live_sessions": 0, "tasks": set()})
                m["roles"].add(s["role"])
                m["tasks"].add(t["id"])
                if live_log and live_log == f"{s['key']}.log":
                    m["live_sessions"] += 1
                roles_by_tool.setdefault(k[0], set()).add(s["role"])
        for role, a in f["agents"].items():
            k = (a.get("tool") or "claude", a.get("model") or "(cli default)", a.get("provider") or None)
            m = models.setdefault(k, {"tool": k[0], "model": k[1], "provider": k[2], "roles": set(),
                                      "live_sessions": 0, "tasks": set()})
            m["roles"].add(role)
    harnesses = []
    for tool in sorted(tools):
        # Only the built-in harness names are probed, resolved on PATH. A custom vendor's "bin" comes from
        # factory.json, so it is listed but never executed: its install state and version stay unknown.
        known = tool in fx.VENDORS
        binary = fx.VENDORS[tool]["bin"] if known else bins.get(tool) or tool
        installed = bool(which(binary)) if known else None
        harnesses.append({"tool": tool, "bin": binary, "installed": installed, "custom": not known,
                          "version": cached(("version", binary), VERSION_TTL, lambda b=binary: run_version(b),
                                            background=True) if installed else None,
                          "live_sessions": live_by_harness.get(tool, 0),
                          "used_by_roles": sorted(roles_by_tool.get(tool, set()))})
    return {
        "harnesses": harnesses,
        "models": sorted(({**m, "roles": sorted(m["roles"]), "tasks": sorted(m["tasks"])} for m in models.values()),
                         key=lambda m: (-len(m["tasks"]), m["tool"], m["model"])),
    }


# ----------------------------------------------------------------------------- host + entry point
def _mem_total_mb() -> int | None:
    def compute():
        try:
            if sys.platform == "darwin":
                out = subprocess.run(["sysctl", "-n", "hw.memsize"], capture_output=True, text=True, timeout=2)
                return int(int(out.stdout.strip()) / 1048576)
            with open("/proc/meminfo") as fh:
                for line in fh:
                    if line.startswith("MemTotal:"):
                        return int(int(line.split()[1]) / 1024)
        except (OSError, ValueError, subprocess.SubprocessError):
            return None
        return None
    return cached(("memtotal",), 1e9, compute)


def host_snapshot() -> dict:
    try:
        load = [round(x, 2) for x in os.getloadavg()]
    except (OSError, AttributeError):
        load = None
    return {"cpu_count": os.cpu_count(), "load": load, "mem_total_mb": _mem_total_mb(),
            "platform": platform.system().lower()}


def live_snapshot(home=None, now=None) -> dict:
    now = time.time() if now is None else now
    procs = parse_ps(run_ps())
    factories = []
    for root in discover(procs, home):
        try:
            snap = factory_snapshot(root, procs, now)
        except Exception as exc:  # one broken factory must not blank the whole page
            snap = {"dir": str(root), "name": root.name, "error": type(exc).__name__, "tasks": [],
                    "agents": {}, "_vendors": [], "_vendor_bins": {}}
        if snap:
            factories.append(snap)
    stack = stack_snapshot(factories, procs)
    for f in factories:
        f.pop("_vendors", None)
        f.pop("_vendor_bins", None)
    return {"generated": now, "host": host_snapshot(), "factories": factories, "stack": stack}


if __name__ == "__main__":  # debugging aid: python3 scripts/_factory_live.py
    BACKGROUND = False
    print(json.dumps(live_snapshot(), indent=1, default=str))
