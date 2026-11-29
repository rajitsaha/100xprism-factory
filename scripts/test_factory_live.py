#!/usr/bin/env python3
"""Tests for scripts/_factory_live.py: the live factory snapshot behind GET /api/factory.

Every process call (ps, git, gh, --version) goes through an injectable function, so these tests build a
synthetic factory in a temp dir and never touch real sessions, GitHub or the user's home."""
import json
import os
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import _factory_live as L  # noqa: E402

PROMPT_SECRET = "SECRET-PROMPT-TEXT-never-leaks"
ME = os.getuid()
OTHER = ME + 1


def write(p, obj):
    p = Path(p)
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(obj if isinstance(obj, str) else json.dumps(obj))


def claude_log(*events):
    head = [{"type": "factory.invocation", "tool": "claude", "model": "opus", "t": 1000.0, "resume": False},
            {"type": "system", "subtype": "init", "model": "claude-opus-5-5", "session_id": "s1"}]
    return "\n".join(json.dumps(e) for e in head + list(events)) + "\n"


def assistant(*content, usage=None):
    msg = {"model": "claude-opus-5-5", "content": list(content)}
    if usage:
        msg["usage"] = usage
    return {"type": "assistant", "message": msg}


class Fixture:
    """A home dir with a registry and one factory whose tasks cover the main states."""

    def __init__(self, root: Path):
        self.home = root / "home"
        self.fdir = root / "factories" / "checkout-v2"
        self.repo = root / "repo"
        self.repo.mkdir(parents=True)
        tasks = [
            {"id": "t1-schema", "deps": [], "branch": "feat/t1-schema", "brief": "Add the schema. More detail here."},
            {"id": "t2-api", "deps": ["t1-schema"], "branch": "feat/t2-api", "brief": "Build the API.",
             "holdout": "pytest -q hidden"},
            {"id": "t3-ui", "deps": ["t1-schema"], "branch": "feat/t3-ui", "brief": "Build the UI",
             "agents": {"impl": {"tool": "codex", "model": "gpt-5"}}},
            {"id": "t4-docs", "deps": ["t2-api", "t3-ui"], "branch": "feat/t4-docs", "brief": "Docs"},
        ]
        write(self.fdir / "factory.json", {"name": "checkout-v2", "repo": str(self.repo), "base": "main",
                                           "max_parallel": 2, "merge": {"mode": "pr-manual"},
                                           "agents": {"review": {"tool": "claude", "model": "fable"}},
                                           "vendors": {"mycli": {"bin": "/tmp/evil-binary"}},
                                           "tasks": tasks})
        st = self.fdir / "state"
        write(st / "scheduler.pid", "100")
        # t1 done, reviewed twice
        write(st / "t1-schema" / "status.json", {"state": "done", "pr": 7, "history": [{"t": 1.0, "state": "done"}]})
        write(st / "t1-schema" / "meta.json", {"phase": "done", "round": 2, "sessions": {
            "impl": {"tool": "claude", "model": "opus", "started": True, "prompt": PROMPT_SECRET},
            "review-r1": {"tool": "claude", "model": "fable", "started": True},
            "review-r2": {"tool": "claude", "model": "fable", "started": True}}})
        write(st / "t1-schema" / "review-r1.json", {"verdict": "REQUEST_CHANGES", "blocking": [1, 2], "nonblocking": [1]})
        write(st / "t1-schema" / "review-r2.json", {"verdict": "APPROVE", "blocking": []})
        write(st / "t1-schema" / "review-r1.stale.json", {"verdict": "APPROVE"})
        write(st / "t1-schema" / "red-approval.md", "ok")
        write(st / "t1-schema" / "impl.log", claude_log({"type": "result", "total_cost_usd": 1.5,
                                                          "usage": {"input_tokens": 100, "output_tokens": 50}}))
        # t2 reviewing, runner alive (pid 200 -> claude 201 -> node 202)
        write(st / "t2-api" / "status.json", {"state": "reviewing", "pid": 200, "pr": 8, "head": "a" * 40})
        write(st / "t2-api" / "meta.json", {"phase": "review", "round": 1, "sessions": {
            "impl": {"tool": "claude", "model": "opus", "started": True},
            "review-r1": {"tool": "claude", "model": "fable", "started": True}}})
        write(st / "t2-api" / "impl.log", claude_log())
        os.utime(st / "t2-api" / "impl.log", (time.time() - 600, time.time() - 600))
        write(st / "t2-api" / "review-r1.log", claude_log(
            assistant({"type": "thinking", "thinking": "hmm"}),
            assistant({"type": "tool_use", "name": "Bash", "input": {"command": "npm test -- --watch=false"}},
                      usage={"input_tokens": 10, "cache_read_input_tokens": 40000,
                             "cache_creation_input_tokens": 2000, "output_tokens": 5}),
            {"type": "user", "message": {"content": [{"type": "tool_result", "content": "ok"}]}}))
        # t3 crashed: implementing, but its runner pid is gone
        write(st / "t3-ui" / "status.json", {"state": "implementing", "pid": 999999, "reason": None})
        write(st / "t3-ui" / "launched", "")
        os.utime(st / "t3-ui" / "launched", (1, 1))
        # t4 held
        write(st / "t4-docs" / "hold", "")
        write(self.home / ".100xprism" / "factory" / "registry.json", {"factories": [str(self.fdir), "/does/not/exist"]})
        write(self.home / ".100xprism" / "config.json", {"skills": "profile"})
        write(self.home / ".claude" / "settings.json", {"hooks": {"PreToolUse": [{"hooks": [
            {"command": "python3 /x/100xprism/hooks/pretooluse-gate.py"}, {"command": "echo other"}]}]}})

    ps = (f"  100     1 {ME}   0.5  20480  01:02:03 /usr/bin/python3 /x/scripts/factory.py run /tmp/elsewhere\n"
          f"  200   100 {ME}   0.1  10240     05:00 /usr/bin/python3 /x/scripts/factory.py task /f t2-api\n"
          f"  201   200 {ME}  42.0 409600     04:59 /opt/bin/claude -p --output-format stream-json -- {PROMPT_SECRET}\n"
          f"  202   201 {ME}   3.5 102400  1-00:00:01 node /opt/lib/mcp-server.js --stdio\n"
          f"  203   201 {OTHER} 9.9 999 00:01 /bin/other-users-process\n"
          f"  300     1 {ME}   1.0   1024     00:01 /bin/zsh -l\n")


class LiveSnapshotTests(unittest.TestCase):
    def setUp(self):
        L.BACKGROUND = False
        L.clear_cache()
        self.tmp = tempfile.TemporaryDirectory()
        self.fx = Fixture(Path(self.tmp.name))
        self.gh_calls, self.git_calls, self.version_calls = [], [], []
        prs = [{"number": 8, "state": "OPEN", "title": "feat: api", "url": "https://github.com/o/r/pull/8",
                "reviewDecision": "REVIEW_REQUIRED", "headRefName": "feat/t2-api", "statusCheckRollup": [
                    {"__typename": "CheckRun", "status": "COMPLETED", "conclusion": "SUCCESS"},
                    {"__typename": "CheckRun", "status": "IN_PROGRESS", "conclusion": ""},
                    {"__typename": "CheckRun", "status": "COMPLETED", "conclusion": "FAILURE"},
                    {"__typename": "StatusContext", "state": "PENDING"}]},
               {"number": 3, "state": "MERGED", "title": "old", "headRefName": "feat/t1-schema"}]

        def gh(repo):
            self.gh_calls.append(repo)
            return prs

        def git(repo, *args):
            self.git_calls.append(args)
            if args[0] == "remote":
                return "git@github.com:o/r.git"
            if args[0] == "rev-parse":
                return None if "t4-docs" in args[-1] else "abc"
            if args[0] == "rev-list":
                return "3"
            if args[0] == "log":
                return "abcdef1234567890\x00feat: add schema\x001700000000"
            return None
        self.patches = [mock.patch.object(L, "run_ps", lambda: self.fx.ps), mock.patch.object(L, "run_gh", gh),
                        mock.patch.object(L, "run_git", git),
                        mock.patch.object(L, "which", lambda b: f"/opt/bin/{b}" if b in ("claude", "codex") else None),
                        mock.patch.object(L, "run_version", self.version),
                        # task_state checks runner liveness with os.kill; tie it to the fake ps table instead
                        mock.patch.object(L.factory_mod(), "alive", lambda pid: str(pid) in ("100", "200")),
                        mock.patch.dict(os.environ, {"PRISM_SKILLS": ""}, clear=False)]
        for p in self.patches:
            p.start()
        os.environ.pop("FACTORY_REGISTRY", None)  # inside the patch.dict above, so it is restored

    def tearDown(self):
        for p in self.patches:
            p.stop()
        self.tmp.cleanup()
        L.BACKGROUND = True
        L.clear_cache()

    def version(self, b):
        self.version_calls.append(b)
        return f"{b} 1.0"

    def snap(self):
        return L.live_snapshot(home=self.fx.home, now=time.time())

    def test_snapshot_shape_states_and_progress(self):
        d = self.snap()
        self.assertEqual(set(d), {"generated", "host", "factories", "stack"})
        self.assertEqual(len(d["factories"]), 1)  # the bogus registry entry and ps-only dir are skipped
        f = d["factories"][0]
        self.assertEqual(f["name"], "checkout-v2")
        self.assertEqual(f["scheduler"]["alive"], True)
        self.assertEqual(f["scheduler"]["elapsed_s"], 3723)
        states = {t["id"]: t["state"] for t in f["tasks"]}
        self.assertEqual(states, {"t1-schema": "done", "t2-api": "reviewing", "t3-ui": "crashed", "t4-docs": "held"})
        self.assertEqual(f["progress"], {"total": 4, "done": 1, "approved": 0, "running": 1, "pending": 0,
                                         "held": 1, "attention": 1, "pct": 25.0})
        self.assertEqual(f["waves"], [["t1-schema"], ["t2-api", "t3-ui"], ["t4-docs"]])
        self.assertEqual(f["agents"]["review"], {"tool": "claude", "model": "fable", "provider": None})
        self.assertEqual(f["gates"]["holdout_tasks"], 1)
        self.assertEqual(f["metrics"]["tasks_completed"], 1)
        self.assertNotIn("_vendors", f)

    def test_task_detail_reviews_sessions_and_context(self):
        t1 = self.snap()["factories"][0]["tasks"][0]
        self.assertEqual(t1["title"], "Add the schema.")
        self.assertEqual([r["verdict"] for r in t1["reviews"]], ["REQUEST_CHANGES", "APPROVE"])
        self.assertEqual(t1["reviews"][0]["blocking"], 2)
        self.assertTrue(t1["red_approved"])
        self.assertEqual({s["role"] for s in t1["sessions"]}, {"impl", "review"})
        self.assertEqual(t1["live"]["tokens"], 150)
        self.assertEqual(t1["live"]["cost_usd"], 1.5)
        self.assertEqual(t1["commits"], 3)
        self.assertEqual(t1["last_commit"]["subject"], "feat: add schema")
        self.assertEqual(t1["processes"], [])  # finished tasks report no processes
        self.assertGreater(t1["context"]["prompt_chars"], 0)
        self.assertEqual(t1["context"]["brief_chars"], len("Add the schema. More detail here."))

    def test_live_processes_tail_and_no_prompt_leak(self):
        d = self.snap()
        t2 = d["factories"][0]["tasks"][1]
        self.assertEqual([p["pid"] for p in t2["processes"]], [200, 201, 202])  # 203: another user's
        self.assertEqual([p["harness"] for p in t2["processes"]], ["python", "claude", "node"])
        self.assertEqual(t2["processes"][0]["name"], "factory.py")
        self.assertEqual(t2["processes"][2]["elapsed_s"], 86401)
        live = t2["live"]
        self.assertEqual(live["log"], "review-r1.log")
        self.assertTrue(live["active"])
        self.assertEqual(live["activity"], "Bash")
        self.assertEqual(live["model"], "claude-opus-5-5")
        self.assertEqual(live["context_tokens"], 42010)
        self.assertEqual([e["kind"] for e in live["tail"]], ["system", "system", "text", "tool"])
        blob = json.dumps(d)
        self.assertNotIn(PROMPT_SECRET, blob)
        self.assertNotIn("npm test", blob)
        self.assertNotIn("argv", blob)
        self.assertNotIn("stream-json", blob)

    def test_pr_status_and_check_counts(self):
        tasks = self.snap()["factories"][0]["tasks"]
        pr = tasks[1]["pr_status"]
        self.assertEqual(pr["number"], 8)
        self.assertEqual(pr["checks"], {"pass": 1, "fail": 1, "pending": 2})
        self.assertEqual(pr["review_decision"], "REVIEW_REQUIRED")
        self.assertEqual(tasks[0]["pr_status"]["number"], 3)  # no PR 7 listed: falls back to the branch
        self.assertIsNone(tasks[2]["pr_status"])
        self.snap()
        self.assertEqual(len(self.gh_calls), 1)  # cached per repo

    def test_gh_absent_or_non_github_remote(self):
        with mock.patch.object(L, "run_gh", lambda repo: None):
            L.clear_cache()
            self.assertTrue(all(t["pr_status"] is None for t in self.snap()["factories"][0]["tasks"]))
        L.clear_cache()
        with mock.patch.object(L, "run_git", lambda repo, *a: "https://gitlab.com/o/r.git" if a[0] == "remote" else None):
            self.snap()
        self.assertEqual(self.gh_calls, [])

    def test_pr_fixture_replaces_gh(self):
        fixture = Path(self.tmp.name) / "prs.json"
        write(fixture, {"*": [{"number": 8, "state": "MERGED", "headRefName": "feat/t2-api"}]})
        with mock.patch.dict(os.environ, {"FACTORY_LIVE_PR_FIXTURE": str(fixture)}):
            t2 = self.snap()["factories"][0]["tasks"][1]
            self.assertEqual(t2["pr_status"]["state"], "MERGED")
            write(fixture, "[]")
            self.assertIsNone(self.snap()["factories"][0]["tasks"][1]["pr_status"])
        self.assertEqual(self.gh_calls, [])

    def test_stack_harnesses_and_models(self):
        s = self.snap()["stack"]
        h = {x["tool"]: x for x in s["harnesses"]}
        self.assertEqual(set(h), {"claude", "codex", "cursor", "pi", "mycli"})
        self.assertEqual((h["mycli"]["installed"], h["mycli"]["version"], h["mycli"]["custom"]), (None, None, True))
        self.assertNotIn("/tmp/evil-binary", self.version_calls)
        self.assertTrue(h["claude"]["installed"])
        self.assertEqual(h["claude"]["version"], "claude 1.0")
        self.assertFalse(h["pi"]["installed"])
        self.assertEqual(h["claude"]["live_sessions"], 1)
        self.assertIn("review", h["claude"]["used_by_roles"])
        self.assertIn("impl", h["codex"]["used_by_roles"])  # from a per-task override
        models = {(m["tool"], m["model"]): m for m in s["models"]}
        self.assertEqual(models[("claude", "fable")]["live_sessions"], 1)
        self.assertEqual(models[("claude", "fable")]["tasks"], ["t1-schema", "t2-api"])

    def test_discovery_sources_and_broken_factories(self):
        other = Path(self.tmp.name) / "home" / ".100xprism" / "factory" / "local-epic"
        write(other / "factory.json", {"name": "local-epic", "repo": "/nope", "tasks": []})
        broken = Path(self.tmp.name) / "home" / ".100xprism" / "factory" / "broken"
        write(broken / "factory.json", "{not json")
        ps_dir = Path(self.tmp.name) / "psonly"
        write(ps_dir / "factory.json", {"name": "psonly", "tasks": [{"id": "x", "deps": []}]})
        ps = self.fx.ps + f"  400 1 {ME} 0.0 100 00:10 python3 factory.py run {ps_dir}\n"
        with mock.patch.object(L, "run_ps", lambda: ps), \
                mock.patch.object(L, "factory_snapshot", side_effect=[None, RuntimeError("x /secret"), None, None]):
            names = [f["name"] for f in self.snap()["factories"]]
        self.assertEqual(len(names), 1)  # one raised -> error entry; the None ones are skipped
        L.clear_cache()
        with mock.patch.object(L, "run_ps", lambda: ps):
            d = self.snap()
        self.assertEqual(sorted(f["name"] for f in d["factories"]), ["checkout-v2", "local-epic", "psonly"])
        reg = Path(self.tmp.name) / "reg.json"
        write(reg, {"factories": [str(ps_dir)]})
        with mock.patch.dict(os.environ, {"FACTORY_REGISTRY": str(reg)}):
            self.assertEqual(L.registry_path(self.fx.home), reg)

    def test_only_the_current_users_factories_and_processes(self):
        other_dir = Path(self.tmp.name) / "theirs"
        write(other_dir / "factory.json", {"name": "theirs", "tasks": []})
        ps = self.fx.ps + f"  500 1 {OTHER} 0.0 100 00:10 python3 factory.py run {other_dir}\n"
        with mock.patch.object(L, "run_ps", lambda: ps):
            self.assertEqual([f["name"] for f in self.snap()["factories"]], ["checkout-v2"])
        # every file belongs to someone else when getuid disagrees: nothing is trusted
        L.clear_cache()
        with mock.patch.object(L.os, "getuid", lambda: OTHER + 7):
            self.assertEqual(self.snap()["factories"], [])

    def test_symlinked_factory_json_is_rejected(self):
        real = Path(self.tmp.name) / "real.json"
        write(real, {"name": "linked", "tasks": []})
        link_dir = Path(self.tmp.name) / "home" / ".100xprism" / "factory" / "linked"
        link_dir.mkdir(parents=True)
        (link_dir / "factory.json").symlink_to(real)
        self.assertEqual([f["name"] for f in self.snap()["factories"]], ["checkout-v2"])

    def test_unsafe_refs_never_reach_git(self):
        cfg = json.loads((self.fx.fdir / "factory.json").read_text())
        cfg["tasks"][0]["branch"] = "--output=/tmp/x"
        cfg["tasks"][1]["branch"] = "main..evil"
        cfg["tasks"][2]["base"] = "-c"
        write(self.fx.fdir / "factory.json", cfg)
        tasks = self.snap()["factories"][0]["tasks"]
        self.assertEqual([t["commits"] for t in tasks[:3]], [0, 0, 0])
        flat = [a for call in self.git_calls for a in call]
        self.assertFalse(any(a.startswith("--output") or "evil" in a or a == "-c" for a in flat))
        self.assertTrue(all("--end-of-options" in c for c in self.git_calls if c[0] in ("rev-parse", "rev-list", "log")))
        self.assertTrue(L.safe_ref("feat/t1-schema.v2"))
        for bad in ("", "-x", "a..b", "a b", "a;b", None):
            self.assertFalse(L.safe_ref(bad))

    def test_repo_owned_by_someone_else_is_not_probed(self):
        real_owned = L.owned_by_me
        with mock.patch.object(L, "owned_by_me", lambda p, regular=False: False if str(p) == str(self.fx.repo)
                               else real_owned(p, regular)):
            tasks = self.snap()["factories"][0]["tasks"]
        self.assertEqual(self.git_calls, [])
        self.assertEqual(self.gh_calls, [])
        self.assertTrue(all(t["commits"] == 0 and t["pr_status"] is None for t in tasks))

    def test_error_entry_hides_details(self):
        with mock.patch.object(L, "factory_snapshot", side_effect=RuntimeError("/secret/path")):
            f = self.snap()["factories"][0]
        self.assertEqual(f["error"], "RuntimeError")
        self.assertNotIn("secret", json.dumps(f))

    def test_usage_limit_and_attention(self):
        st = self.fx.fdir / "state"
        write(st / "usage_limit.json", {"until": time.time() + 600, "by": "t2-api", "text": "hit your limit"})
        write(st / "attention.json", {"t3-ui": {"state": "crashed"}})
        f = self.snap()["factories"][0]
        self.assertEqual(f["usage_limit"]["by"], "t2-api")
        self.assertEqual(f["attention"], {"t3-ui": {"state": "crashed"}})
        write(st / "usage_limit.json", {"until": 5})
        self.assertIsNone(self.snap()["factories"][0]["usage_limit"])

    def test_snapshot_is_fast(self):
        self.snap()  # the first call loads factory.py / modules.py and fills the caches
        start = time.monotonic()
        self.snap()
        self.assertLess(time.monotonic() - start, 1.5)


class ParsingTests(unittest.TestCase):
    def test_etime(self):
        self.assertEqual(L._etime("00:05"), 5)
        self.assertEqual(L._etime("01:00:05"), 3605)
        self.assertEqual(L._etime("2-01:00:05"), 2 * 86400 + 3605)

    def test_parse_ps_skips_garbage_and_hides_argv(self):
        procs = L.parse_ps(f"garbage\n  1 0 {ME} x 1 00:01 /bin/a\n  5 1 {ME} 1.0 2048 00:01 /bin/zsh\n"
                           f"  6 1 {OTHER} 1.0 2048 00:01 /bin/zsh\n")
        self.assertEqual(list(procs), [5])
        self.assertEqual(L.public_proc(procs[5])["rss_mb"], 2.0)
        self.assertNotIn("argv", L.public_proc(procs[5]))
        self.assertEqual(L.descendants(procs, 42), [])

    def test_harness_names(self):
        self.assertEqual([L.harness_of(n) for n in ("cursor-agent", "pi", "python3.12", "x.py", "bun", "zsh")],
                         ["cursor", "pi", "python", "python", "node", "other"])

    def test_codex_and_plain_tail(self):
        lines = [json.dumps(e) for e in (
            {"type": "thread.started", "thread_id": "th"},
            {"type": "item.started", "item": {"type": "command_execution", "command": "cargo test"}},
            {"type": "item.completed", "item": {"type": "file_change", "changes": [{"path": "/a/b/src/lib.rs"}]}},
            {"type": "item.completed", "item": {"type": "reasoning"}},
            {"type": "item.completed", "item": {"type": "agent_message", "text": "All green."}},
            {"type": "turn.completed", "usage": {"input_tokens": 1234, "output_tokens": 9}},
            {"type": "tool_execution_start", "toolName": "read", "args": {"path": "/x/y/z/w.py"}},
            {"type": "result", "is_error": True, "total_cost_usd": 0.25},
            {"type": "error"}, {"type": "agent_end"}, [1, 2])] + ["plain text output", ""]
        d = L.parse_tail(lines)
        texts = [e["text"] for e in d["tail"]]
        self.assertEqual(texts[:6], ["codex thread started", "Shell command started", "Files changed", "thinking…",
                                     "Assistant update", "turn completed"])
        self.assertIn("read", texts)
        self.assertIn("finished (error) · $0.25", texts)
        self.assertEqual(d["context_tokens"], 1234)
        self.assertEqual(d["activity"], "Log output")

    def test_tail_reads_only_the_end_of_big_logs(self):
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / "impl.log"
            p.write_text("x" * (L.TAIL_BYTES * 2) + "\n" + json.dumps(assistant({"type": "text", "text": "last"})) + "\n")
            lines = L.tail_lines(p)
            self.assertLess(sum(map(len, lines)), L.TAIL_BYTES + 1)
            self.assertEqual(L.parse_tail(lines)["activity"], "Assistant update")
            self.assertEqual(L.tail_lines(Path(tmp) / "missing.log"), [])

    def test_tool_summary_and_short(self):
        self.assertEqual(L._tool_summary("Read"), "Read")
        self.assertEqual(L._tool_summary("secret text"), "Tool invoked")
        self.assertEqual(len(L._short("y" * 500)), 160)

    def test_background_cache_serves_stale_then_fresh(self):
        L.clear_cache()
        L.BACKGROUND = True
        try:
            done = threading.Event()

            def slow():
                done.set()
                return "v"
            self.assertIsNone(L.cached("k", 60, slow, background=True))
            done.wait(2)
            for _ in range(50):
                if L.cached("k", 60, slow, background=True) == "v":
                    break
                time.sleep(.01)
            self.assertEqual(L.cached("k", 60, slow, background=True), "v")
            L._refresh("bad", lambda: 1 / 0)
            self.assertIsNone(L.cached("bad", 60, slow, background=True))
        finally:
            L.BACKGROUND = False
            L.clear_cache()

    def test_check_counts_statuscontext(self):
        self.assertEqual(L._check_counts([{"state": "SUCCESS"}, {"state": "ERROR"}, "junk", None]),
                         {"pass": 1, "fail": 1, "pending": 0})

    def test_host_snapshot(self):
        h = L.host_snapshot()
        self.assertEqual(set(h), {"cpu_count", "load", "mem_total_mb", "platform"})


class RealCallTests(unittest.TestCase):
    """The thin subprocess wrappers, against real local tools (no network)."""

    def test_ps_git_version_and_missing_gh(self):
        self.assertIn(str(os.getpid()), L.run_ps())
        with tempfile.TemporaryDirectory() as tmp:
            import subprocess
            subprocess.run(["git", "init", "-q", "-b", "main", tmp], check=True)
            subprocess.run(["git", "-C", tmp, "-c", "user.email=t@t.t", "-c", "user.name=t", "-c",
                            "commit.gpgsign=false", "commit", "-q", "--allow-empty", "-m", "init"], check=True)
            self.assertEqual(L.run_git(tmp, "rev-list", "--count", "HEAD"), "1")
            self.assertIsNone(L.run_git(tmp, "rev-parse", "--verify", "-q", "refs/heads/nope"))
            L.clear_cache()
            self.assertEqual(L._commits(tmp, "main", "nope"), (0, None))
            self.assertFalse(L._github_remote(tmp))
            self.assertEqual(L._prs(tmp), [])
            with mock.patch.object(L.shutil, "which", lambda b: None):
                self.assertIsNone(L.run_gh(tmp))
                self.assertIsNone(L.run_version("claude"))
        git_bin = L.shutil.which("git")
        self.assertIsNone(L.run_version("git"))  # not a known harness: never executed
        with mock.patch.object(L.shutil, "which", lambda b: git_bin):
            self.assertTrue(L.run_version("claude").startswith("git"))
        self.assertIsNone(L.run_git("/definitely/not/a/repo", "status"))
        L.clear_cache()


class DemoFixtureTests(unittest.TestCase):
    def test_demo_once_covers_every_state_offline(self):
        import subprocess
        with tempfile.TemporaryDirectory() as tmp:
            demo = Path(tmp) / "demo"
            r = subprocess.run([sys.executable, str(HERE / "fixtures" / "factory_demo.py"), str(demo), "--once"],
                               capture_output=True, text=True, timeout=120)
            self.assertEqual(r.returncode, 0, r.stderr)
            reg = Path(tmp) / "registry.json"
            write(reg, {"factories": [str(demo)]})
            L.BACKGROUND = False
            L.clear_cache()
            try:
                with mock.patch.dict(os.environ, {"FACTORY_REGISTRY": str(reg),
                                                  "FACTORY_LIVE_PR_FIXTURE": str(demo / "prs.json")}):
                    f = L.live_snapshot(home=tmp)["factories"][0]
            finally:
                L.BACKGROUND = True
                L.clear_cache()
            states = {t["id"]: t["state"] for t in f["tasks"]}
            # --once starts no processes, so the in-flight tasks read as crashed
            self.assertEqual(states, {"t1-schema": "done", "t2-auth": "done", "t3-api": "crashed", "t4-ui": "crashed",
                                      "t5-payments": "crashed", "t6-events": "approved", "t7-docs": "pending",
                                      "t8-migration": "needs_owner", "t9-cleanup": "held"})
            self.assertEqual(len(f["waves"]), 3)
            by = {t["id"]: t for t in f["tasks"]}
            self.assertEqual(by["t4-ui"]["agents"]["impl"]["tool"], "codex")
            self.assertEqual(by["t3-api"]["pr_status"]["checks"]["pending"], 1)
            self.assertGreater(by["t5-payments"]["commits"], 0)
            self.assertTrue(by["t3-api"]["live"]["tail"])


if __name__ == "__main__":
    unittest.main()
