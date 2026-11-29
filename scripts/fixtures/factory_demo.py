#!/usr/bin/env python3
"""factory_demo — a synthetic, self-animating software factory for demoing the live dashboard.

    python3 scripts/fixtures/factory_demo.py <dir>              build the demo and hold it live (Ctrl-C to stop)
    python3 scripts/fixtures/factory_demo.py <dir> --animate    ...and keep advancing it: new log events, review
                                                                rounds, fixes, approvals, merges, new launches
    python3 scripts/fixtures/factory_demo.py <dir> --once       only write the files, start no processes

It writes the same plain-file state `factory.py` does (factory.json, state/<task>/status.json, meta.json,
review-rN.json, *.log in each vendor's stream format) plus a real git repo with a branch per task. While it
runs it keeps stand-in processes alive: a `factory.py run <dir>` scheduler stub and, per running task, a
`factory.py task <dir> <id>` runner whose child is named after its harness (claude / codex), so CPU, memory
and process trees show up in the dashboard. Those stand-ins are harmless loops, not agents: nothing here
calls a model or the network.

The dashboard finds the demo through `ps` while it runs. `--register` also adds it to the factory registry
(FACTORY_REGISTRY or ~/.100xprism/factory/registry.json) and removes it again on exit. PR and CI state is
served offline: start the dashboard with FACTORY_LIVE_PR_FIXTURE=<dir>/prs.json.

Everything is generic sample data (an epic called checkout-v2); it names no real project or person.
"""
from __future__ import annotations

import argparse
import json
import os
import random
import shutil
import signal
import subprocess
import sys
import time
from pathlib import Path

EPIC = "checkout-v2"
# id, deps, brief, impl agent, initial state
TASKS = [
    ("t1-schema", [], "Add the order, payment and refund tables with forward and backward migrations.",
     ("claude", "opus"), "done"),
    ("t2-auth", [], "Add scoped API tokens for the checkout service, with rotation and audit logging.",
     ("claude", "sonnet"), "done"),
    ("t3-api", ["t1-schema"], "Build the checkout REST API: create cart, apply discount, place order.",
     ("claude", "opus"), "reviewing"),
    ("t4-ui", ["t1-schema"], "Build the checkout UI: cart drawer, address form and order summary.",
     ("codex", "gpt-5"), "implementing"),
    ("t5-payments", ["t1-schema", "t2-auth"], "Integrate the payment provider with idempotent capture and refunds.",
     ("claude", "opus"), "fixing"),
    ("t6-events", ["t2-auth"], "Publish order lifecycle events to the event bus with an outbox table.",
     ("codex", "gpt-5"), "approved"),
    ("t7-docs", ["t3-api", "t4-ui"], "Document the checkout API and the UI integration guide.",
     ("claude", "sonnet"), "pending"),
    ("t8-migration", ["t2-auth"], "Backfill historical orders into the new schema.",
     ("claude", "opus"), "needs_owner"),
    ("t9-cleanup", ["t6-events"], "Remove the legacy checkout endpoints and feature flags.",
     ("claude", "sonnet"), "held"),
]
REVIEWER = ("claude", "fable")
PR_BASE = 100
IMPL_EVENTS = [
    ("Read", {"file_path": "src/checkout/{name}.py"}), ("Grep", {"pattern": "def place_order"}),
    ("Edit", {"file_path": "src/checkout/{name}.py"}), ("Write", {"file_path": "tests/test_{name}.py"}),
    ("Bash", {"command": "pytest -q tests/test_{name}.py"}), ("Bash", {"command": "npm run lint"}),
    ("Edit", {"file_path": "src/checkout/models.py"}), ("Bash", {"command": "git commit -m 'feat({name}): wip'"}),
    ("TodoWrite", {"description": "red tests → green → gates"}), ("Bash", {"command": "npm test -- --watch=false"}),
]
REVIEW_EVENTS = [
    ("Bash", {"command": "git diff main...HEAD --stat"}), ("Read", {"file_path": "src/checkout/{name}.py"}),
    ("Grep", {"pattern": "TODO|FIXME"}), ("Bash", {"command": "pytest -q"}),
    ("Read", {"file_path": "tests/test_{name}.py"}), ("Bash", {"command": "gh pr checks {pr}"}),
]
THOUGHTS = ["The cart total must be recomputed after a discount is removed.",
            "Red tests are in place; implementing the happy path now.",
            "Idempotency key collisions need a unique index, not an in-memory check.",
            "All suites green locally; preparing result.json for review."]


def git(repo, *args, check=True):
    return subprocess.run(["git", "-c", "user.email=demo@example.com", "-c", "user.name=Demo Factory",
                           "-c", "commit.gpgsign=false", "-C", str(repo), *args],
                          capture_output=True, text=True, check=check)


def save(p, obj):
    p = Path(p)
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_name(p.name + ".tmp")
    tmp.write_text(obj if isinstance(obj, str) else json.dumps(obj, indent=1))
    tmp.replace(p)


def load(p, default=None):
    try:
        return json.loads(Path(p).read_text())
    except (OSError, ValueError):
        return default


def real_python() -> str:
    """The interpreter binary itself: macOS framework builds re-exec, which would reset argv[0]."""
    try:
        out = subprocess.run(["ps", "-o", "command=", "-p", str(os.getpid())], capture_output=True, text=True)
        exe = out.stdout.split()[0]
        if os.path.isabs(exe) and os.access(exe, os.X_OK):
            return exe
    except (OSError, IndexError):
        pass
    return sys.executable


STUB = '''import os, subprocess, sys, time
# Stand-in for factory.py: "run" just idles; "task" keeps a harness-named child busy-ish until killed.
if sys.argv[1] == "task":
    harness, py, mb = os.environ["DEMO_HARNESS"], os.environ["DEMO_PY"], os.environ.get("DEMO_MB", "64")
    code = ("import time\\nb=bytearray(%s*1048576)\\nwhile True:\\n t=time.time()\\n"
            " while time.time()-t<0.03: sum(range(2000))\\n time.sleep(0.12)\\n" % mb)
    child = subprocess.Popen([harness, "-c", code], executable=py)
    try:
        child.wait()
    except KeyboardInterrupt:
        pass
else:
    while True:
        time.sleep(3600)
'''


class Demo:
    def __init__(self, root: Path, seed: int = 7):
        self.root = root.resolve()
        self.state = self.root / "state"
        self.repo = self.root / "repo"
        self.bin = self.root / "bin"
        self.procs: dict = {}
        self.scheduler = None
        self.rng = random.Random(seed)
        self.ticks: dict = {}
        self.tasks = {t[0]: t for t in TASKS}
        self.py = real_python()

    # ------------------------------------------------------------------ build
    def build(self):
        if self.root.exists() and (self.root / "factory.json").exists():
            shutil.rmtree(self.root)
        self.root.mkdir(parents=True, exist_ok=True)
        self.bin.mkdir()
        (self.bin / "factory.py").write_text(STUB)
        self.repo.mkdir()
        git(self.repo, "init", "-q", "-b", "main")
        (self.repo / "README.md").write_text("# checkout-v2 demo repo\n")
        git(self.repo, "add", "-A")
        git(self.repo, "commit", "-q", "-m", "chore: initial commit")
        cfg = {"name": EPIC, "repo": str(self.repo), "base": "main", "max_parallel": 3,
               "merge": {"mode": "pr-manual", "target": "main"}, "launcher": "background",
               "agents": {"impl": {"tool": "claude", "model": "opus"},
                          "review": {"tool": REVIEWER[0], "model": REVIEWER[1]},
                          "red_review": {"tool": "claude", "model": "sonnet"},
                          "plan_review": {"tool": "codex", "model": "gpt-5"},
                          "supervisor": {"tool": "claude", "model": "opus"}},
               "sources": ["docs/checkout-v2-spec.md"], "tasks": []}
        for i, (tid, deps, brief, (tool, model), _) in enumerate(TASKS):
            t = {"id": tid, "priority": i // 3, "deps": deps, "branch": f"feat/{tid}", "estimate": 1 + i % 3,
                 "brief": brief, "touches": [f"src/checkout/{tid.split('-', 1)[1]}*"]}
            if (tool, model) != ("claude", "opus"):
                t["agents"] = {"impl": {"tool": tool, "model": model}}
            if tid == "t5-payments":
                t["holdout"] = "pytest -q hidden/test_payments_acceptance.py"
            cfg["tasks"].append(t)
        save(self.root / "factory.json", cfg)
        save(self.root / "plan-review-r1.json", {"verdict": "REQUEST_CHANGES", "blocking": ["t5 must not start "
                                                 "before auth tokens exist"]})
        save(self.root / "plan-review-r2.json", {"verdict": "APPROVE", "blocking": []})
        now = time.time()
        for n, (tid, deps, brief, agent, state) in enumerate(TASKS):
            self._init_task(tid, agent, state, now - 3600 * (len(TASKS) - n) / 2)
        self.write_prs()

    def _commit(self, tid, msg):
        branch = f"feat/{tid}"
        exists = git(self.repo, "rev-parse", "-q", "--verify", f"refs/heads/{branch}", check=False).returncode == 0
        git(self.repo, "checkout", "-q", *(() if exists else ("-b",)), branch)
        f = self.repo / "src" / f"{tid}.txt"
        f.parent.mkdir(exist_ok=True)
        with open(f, "a") as fh:
            fh.write(f"{msg} {time.time()}\n")
        git(self.repo, "add", "-A")
        git(self.repo, "commit", "-q", "-m", msg)
        head = git(self.repo, "rev-parse", "HEAD").stdout.strip()
        git(self.repo, "checkout", "-q", "main")
        return head

    def _init_task(self, tid, agent, state, t0):
        sd = self.state / tid
        sd.mkdir(parents=True, exist_ok=True)
        name = tid.split("-", 1)[1]
        pr = PR_BASE + int(tid[1])
        meta = {"phase": "impl", "round": 0, "sessions": {}}
        st = {"id": tid, "state": "pending", "history": []}
        if state == "pending":
            save(sd / "status.json", st)
            save(sd / "meta.json", meta)
            return
        if state == "held":
            (sd / "hold").touch()
            save(sd / "status.json", st)
            return
        meta["sessions"]["impl"] = {"tool": agent[0], "model": agent[1], "started": True}
        hist = [{"t": t0, "state": "starting"}, {"t": t0 + 30, "state": "implementing"}]
        self.log_start(sd / "impl.log", agent, t0)
        for _ in range(6):
            self.log_event(sd / "impl.log", agent, name, IMPL_EVENTS, pr)
        (sd / "red-approval.md").write_text("Red tests reviewed: they fail for the right reason.\n")
        head = self._commit(tid, f"test({name}): red tests")
        head = self._commit(tid, f"feat({name}): implement")
        if state == "implementing":
            st.update(state="implementing", history=hist)
            meta.update(phase="impl", round=0)
        else:
            self.log_end(sd / "impl.log", agent, 2.4)
            rounds = {"done": 2 if tid == "t1-schema" else 1, "approved": 1, "reviewing": 2, "fixing": 1,
                      "needs_owner": 1}[state]
            for r in range(1, rounds + 1):
                meta["sessions"][f"review-r{r}"] = {"tool": REVIEWER[0], "model": REVIEWER[1], "started": True}
                lp = sd / f"review-r{r}.log"
                self.log_start(lp, REVIEWER, t0 + 600 * r)
                for _ in range(4):
                    self.log_event(lp, REVIEWER, name, REVIEW_EVENTS, pr)
                final = r == rounds
                if final and state == "reviewing":
                    break  # still in progress
                verdict = "APPROVE" if final and state in ("done", "approved") else "REQUEST_CHANGES"
                self.log_end(lp, REVIEWER, 0.9)
                save(sd / f"review-r{r}.json", {"verdict": verdict, "head": head,
                                                 "blocking": [] if verdict == "APPROVE" else
                                                 ["discount not re-applied after cart edit",
                                                  "missing idempotency index"][: 1 + r % 2],
                                                 "nonblocking": ["rename helper"]})
                hist.append({"t": t0 + 600 * r, "state": "reviewing"})
                if verdict != "APPROVE":
                    hist.append({"t": t0 + 600 * r + 300, "state": "fixing"})
                    head = self._commit(tid, f"fix({name}): address review r{r}")
            meta["round"] = rounds
            if state == "done":
                meta["phase"] = "done"
                git(self.repo, "merge", "-q", "--no-ff", "-m", f"Merge PR #{pr}", f"feat/{tid}")
                st.update(state="done", pr=pr, head=head, summary="merged after independent APPROVE",
                          history=hist + [{"t": t0 + 1500, "state": "done"}])
            elif state == "approved":
                meta.update(phase="approved", approved_head=head)
                st.update(state="approved", pr=pr, head=head, history=hist + [{"t": t0 + 1400, "state": "approved"}],
                          summary="independent APPROVE recorded; waiting for a human merge")
            elif state == "reviewing":
                meta["phase"] = "review"
                st.update(state="reviewing", pr=pr, head=head, history=hist)
            elif state == "fixing":
                meta.update(phase="fix", round=1)
                self.log_start(sd / "impl.log", agent, time.time() - 120, resume=True)
                for _ in range(3):
                    self.log_event(sd / "impl.log", agent, name, IMPL_EVENTS, pr)
                st.update(state="fixing", pr=pr, head=head, history=hist)
            elif state == "needs_owner":
                meta["phase"] = "impl"
                st.update(state="needs_owner", pr=pr, head=head, history=hist + [{"t": t0 + 900, "state": "needs_owner"}],
                          reason="the backfill needs a maintenance window on the production database",
                          owner_actions=["pick a backfill window, then write it to owner_reply.txt",
                                         "or `hold t8-migration` to defer it"])
            save(sd / "result.json", {"state": "ready_for_review", "pr": pr, "head": head})
        save(sd / "meta.json", meta)
        st["updated"] = time.strftime("%Y-%m-%d %H:%M:%S")
        save(sd / "status.json", st)

    # ------------------------------------------------------------------ logs (Claude/Codex stream formats)
    def log_start(self, path, agent, t, resume=False):
        with open(path, "a") as fh:
            fh.write(json.dumps({"type": "factory.invocation", "tool": agent[0], "model": agent[1], "t": t,
                                 "resume": resume}) + "\n")
            if agent[0] == "codex":
                fh.write(json.dumps({"type": "thread.started", "thread_id": f"demo-{int(t)}"}) + "\n")
            else:
                fh.write(json.dumps({"type": "system", "subtype": "init", "session_id": f"demo-{int(t)}",
                                     "model": f"claude-{agent[1]}-demo"}) + "\n")

    def log_event(self, path, agent, name, pool, pr):
        tool, inp = self.rng.choice(pool)
        inp = {k: v.format(name=name, pr=pr) for k, v in inp.items()}
        ctx = self.ticks.setdefault(("ctx", str(path)), 18000) + self.rng.randint(800, 6000)
        self.ticks[("ctx", str(path))] = ctx
        with open(path, "a") as fh:
            if agent[0] == "codex":
                if tool == "Bash":
                    fh.write(json.dumps({"type": "item.started", "item": {"type": "command_execution",
                                                                          "command": inp["command"]}}) + "\n")
                elif tool in ("Edit", "Write"):
                    fh.write(json.dumps({"type": "item.completed", "item": {"type": "file_change", "changes": [
                        {"path": inp["file_path"]}]}}) + "\n")
                else:
                    fh.write(json.dumps({"type": "item.completed", "item": {"type": "reasoning"}}) + "\n")
                if self.rng.random() < .3:
                    fh.write(json.dumps({"type": "turn.completed", "usage": {
                        "input_tokens": ctx, "cached_input_tokens": int(ctx * .8), "output_tokens": 900}}) + "\n")
            else:
                content = [{"type": "tool_use", "name": tool, "input": inp}]
                if self.rng.random() < .25:
                    content.insert(0, {"type": "text", "text": self.rng.choice(THOUGHTS)})
                fh.write(json.dumps({"type": "assistant", "message": {
                    "model": f"claude-{agent[1]}-demo", "content": content,
                    "usage": {"input_tokens": 12, "cache_read_input_tokens": int(ctx * .85),
                              "cache_creation_input_tokens": int(ctx * .15), "output_tokens": 400}}}) + "\n")
                fh.write(json.dumps({"type": "user", "message": {"content": [
                    {"type": "tool_result", "content": "ok"}]}}) + "\n")

    def log_end(self, path, agent, cost):
        with open(path, "a") as fh:
            if agent[0] == "codex":
                fh.write(json.dumps({"type": "turn.completed", "usage": {"input_tokens": 52000,
                                                                         "output_tokens": 6100}}) + "\n")
            else:
                fh.write(json.dumps({"type": "result", "subtype": "success", "total_cost_usd": cost,
                                     "duration_ms": 640000, "usage": {"input_tokens": 3100, "output_tokens": 18400,
                                                                      "cache_read_input_tokens": 910000}}) + "\n")

    # ------------------------------------------------------------------ PR fixture (stands in for gh)
    def write_prs(self):
        rows = []
        for tid in self.tasks:
            st = load(self.state / tid / "status.json", {}) or {}
            if not st.get("pr"):
                continue
            s = st.get("state")
            checks = ([{"__typename": "CheckRun", "status": "COMPLETED", "conclusion": "SUCCESS"}] * 4
                      if s in ("done", "approved") else
                      [{"__typename": "CheckRun", "status": "COMPLETED", "conclusion": "SUCCESS"}] * 2 +
                      [{"__typename": "CheckRun", "status": "IN_PROGRESS", "conclusion": ""}] +
                      ([{"__typename": "CheckRun", "status": "COMPLETED", "conclusion": "FAILURE"}]
                       if s == "fixing" else []))
            rows.append({"number": st["pr"], "state": "MERGED" if s == "done" else "OPEN",
                         "title": f"feat({tid.split('-', 1)[1]}): {self.tasks[tid][2][:60]}",
                         "url": f"https://github.com/example/{EPIC}/pull/{st['pr']}", "headRefName": f"feat/{tid}",
                         "reviewDecision": "APPROVED" if s in ("done", "approved") else "REVIEW_REQUIRED",
                         "statusCheckRollup": checks})
        save(self.root / "prs.json", {str(self.repo): rows})

    # ------------------------------------------------------------------ processes
    def start_scheduler(self):
        self.scheduler = subprocess.Popen([self.py, str(self.bin / "factory.py"), "run", str(self.root)],
                                          stdin=subprocess.DEVNULL, start_new_session=True)
        save(self.state / "scheduler.pid", str(self.scheduler.pid))

    def start_task_proc(self, tid, harness):
        self.stop_task_proc(tid)
        env = {**os.environ, "DEMO_HARNESS": harness, "DEMO_PY": self.py, "DEMO_MB": str(self.rng.choice((48, 96, 160)))}
        p = subprocess.Popen([self.py, str(self.bin / "factory.py"), "task", str(self.root), tid], env=env,
                             stdin=subprocess.DEVNULL, start_new_session=True)
        self.procs[tid] = p
        st = load(self.state / tid / "status.json", {}) or {}
        st["pid"] = p.pid
        save(self.state / tid / "status.json", st)

    def stop_task_proc(self, tid):
        p = self.procs.pop(tid, None)
        if p and p.poll() is None:
            try:
                os.killpg(p.pid, signal.SIGTERM)
            except (ProcessLookupError, PermissionError):
                pass
            try:
                p.wait(timeout=2)
            except subprocess.TimeoutExpired:
                os.killpg(p.pid, signal.SIGKILL)

    def stop_all(self):
        for tid in list(self.procs):
            self.stop_task_proc(tid)
        if self.scheduler and self.scheduler.poll() is None:
            self.scheduler.terminate()
            self.scheduler.wait(timeout=2)
        (self.state / "scheduler.pid").unlink(missing_ok=True)

    def running(self):
        out = []
        for tid in self.tasks:
            st = load(self.state / tid / "status.json", {}) or {}
            if st.get("state") in ("implementing", "fixing", "reviewing"):
                out.append(tid)
        return out

    def harness_for(self, tid):
        st = load(self.state / tid / "status.json", {}) or {}
        return REVIEWER[0] if st.get("state") == "reviewing" else self.tasks[tid][3][0]

    def start_live(self):
        self.start_scheduler()
        for tid in self.running():
            self.start_task_proc(tid, self.harness_for(tid))

    # ------------------------------------------------------------------ animation
    def set_state(self, tid, state, **kw):
        sd = self.state / tid
        st = load(sd / "status.json", {}) or {}
        hist = st.get("history") or []
        if not hist or hist[-1]["state"] != state:
            hist.append({"t": time.time(), "state": state})
        st.update(state=state, history=hist, updated=time.strftime("%Y-%m-%d %H:%M:%S"), **kw)
        save(sd / "status.json", st)

    def tick(self):
        for tid in self.running():
            sd = self.state / tid
            st = load(sd / "status.json", {}) or {}
            meta = load(sd / "meta.json", {}) or {}
            agent = self.tasks[tid][3]
            name = tid.split("-", 1)[1]
            pr = st.get("pr") or PR_BASE + int(tid[1])
            n = self.ticks.get(tid, 0) + 1
            self.ticks[tid] = n
            state = st["state"]
            if state in ("implementing", "fixing"):
                self.log_event(sd / "impl.log", agent, name, IMPL_EVENTS, pr)
                if n >= self.rng.randint(5, 9):
                    self.log_end(sd / "impl.log", agent, round(self.rng.uniform(.8, 3.2), 2))
                    head = self._commit(tid, f"feat({name}): {'fix review findings' if state == 'fixing' else 'done'}")
                    rnd = int(meta.get("round", 0)) + 1
                    (sd / "red-approval.md").write_text("Red tests approved.\n")
                    save(sd / "result.json", {"state": "ready_for_review", "pr": pr, "head": head})
                    meta.update(phase="review", round=rnd)
                    meta.setdefault("sessions", {})[f"review-r{rnd}"] = {"tool": REVIEWER[0], "model": REVIEWER[1],
                                                                       "started": True}
                    save(sd / "meta.json", meta)
                    self.log_start(sd / f"review-r{rnd}.log", REVIEWER, time.time())
                    self.set_state(tid, "reviewing", pr=pr, head=head, phase="review", round=rnd)
                    self.start_task_proc(tid, REVIEWER[0])
                    self.ticks[tid] = 0
            elif state == "reviewing":
                rnd = int(meta.get("round", 1))
                lp = sd / f"review-r{rnd}.log"
                self.log_event(lp, REVIEWER, name, REVIEW_EVENTS, pr)
                if n >= self.rng.randint(4, 7):
                    self.log_end(lp, REVIEWER, round(self.rng.uniform(.4, 1.2), 2))
                    approve = rnd >= 2 or self.rng.random() < .45
                    save(sd / f"review-r{rnd}.json", {"verdict": "APPROVE" if approve else "REQUEST_CHANGES",
                                                       "head": st.get("head"),
                                                       "blocking": [] if approve else ["edge case in totals"],
                                                       "nonblocking": ["tighten a docstring"]})
                    self.ticks[tid] = 0
                    if approve:
                        meta.update(phase="approved", approved_head=st.get("head"))
                        save(sd / "meta.json", meta)
                        self.stop_task_proc(tid)
                        self.set_state(tid, "approved", pid=None, summary="independent APPROVE recorded; waiting "
                                                                         "for a human merge")
                    else:
                        meta.update(phase="fix")
                        save(sd / "meta.json", meta)
                        self.log_start(sd / "impl.log", agent, time.time(), resume=True)
                        self.set_state(tid, "fixing", phase="fix")
                        self.start_task_proc(tid, agent[0])
        # a "human" merges approved PRs after a while; merged work unblocks dependents
        for tid in self.tasks:
            st = load(self.state / tid / "status.json", {}) or {}
            if st.get("state") == "approved":
                k = ("approved", tid)
                self.ticks[k] = self.ticks.get(k, 0) + 1
                if self.ticks[k] >= 4:
                    git(self.repo, "merge", "-q", "--no-ff", "-m", f"Merge PR #{st.get('pr')}", f"feat/{tid}",
                        check=False)
                    meta = load(self.state / tid / "meta.json", {}) or {}
                    meta["phase"] = "done"
                    save(self.state / tid / "meta.json", meta)
                    self.set_state(tid, "done", summary="merged by a human after independent APPROVE")
        states = {tid: (load(self.state / tid / "status.json", {}) or {}).get("state", "pending") for tid in self.tasks}
        slots = 3 - len(self.running())
        for tid, (_, deps, _, agent, _) in self.tasks.items():
            if slots <= 0:
                break
            if states[tid] == "pending" and not (self.state / tid / "hold").exists() \
                    and all(states[d] == "done" for d in deps):
                sd = self.state / tid
                meta = {"phase": "impl", "round": 0, "sessions": {"impl": {"tool": agent[0], "model": agent[1],
                                                                           "started": True}}}
                save(sd / "meta.json", meta)
                self.log_start(sd / "impl.log", agent, time.time())
                self.set_state(tid, "implementing", phase="impl", round=0)
                self.start_task_proc(tid, agent[0])
                slots -= 1
        self.write_prs()
        if not self.running():
            idle = self.ticks.get("idle", 0) + 1
            self.ticks["idle"] = idle
            if idle >= 5:  # everything that can finish has: start the show again
                self.stop_all()
                self.ticks.clear()
                self.build()
                self.start_live()
        else:
            self.ticks["idle"] = 0


def registry_path() -> Path:
    env = os.environ.get("FACTORY_REGISTRY")
    return Path(env).expanduser() if env else Path.home() / ".100xprism" / "factory" / "registry.json"


def set_registered(root: Path, on: bool):
    p = registry_path()
    reg = load(p, {}) or {}
    dirs = [d for d in reg.get("factories") or [] if isinstance(d, str) and d != str(root)]
    if on:
        dirs.append(str(root))
    p.parent.mkdir(parents=True, exist_ok=True)
    save(p, {**reg, "factories": dirs})


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("dir")
    ap.add_argument("--animate", action="store_true", help="keep advancing the factory")
    ap.add_argument("--once", action="store_true", help="write the files and exit (no processes)")
    ap.add_argument("--interval", type=float, default=3.0)
    ap.add_argument("--register", action="store_true", help="add to the factory registry")
    ap.add_argument("--seed", type=int, default=7)
    a = ap.parse_args(argv)
    demo = Demo(Path(a.dir).expanduser(), a.seed)
    demo.build()
    print(f"demo factory: {demo.root}")
    print(f"PR/CI fixture: FACTORY_LIVE_PR_FIXTURE={demo.root / 'prs.json'}")
    if a.register:
        set_registered(demo.root, True)
    if a.once:
        return 0
    stop = {"now": False}

    def handler(signum, frame):
        stop["now"] = True
    signal.signal(signal.SIGTERM, handler)
    signal.signal(signal.SIGINT, handler)
    demo.start_live()
    print("live: Ctrl-C to stop" + (" (animating)" if a.animate else ""), flush=True)
    try:
        while not stop["now"]:
            time.sleep(a.interval)
            if a.animate and not stop["now"]:
                demo.tick()
    finally:
        demo.stop_all()
        if a.register:
            set_registered(demo.root, False)
    return 0


if __name__ == "__main__":
    sys.exit(main())
