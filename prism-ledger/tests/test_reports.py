"""`prism-ledger run-cost`, `tokens` and `value`: what 100xprism asks for instead of parsing logs itself."""

import io
import json
import os
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

from prism_ledger import cli, reports, shipped
from prism_ledger.scanner import collector, pricing
from prism_ledger.scanner.adapters import ADAPTERS
from prism_ledger.scanner.value import mangle_path

M = 1_000_000


def tokens(**kw):
    return {**dict.fromkeys(pricing.TOKEN_KEYS, 0), **kw}


def session(sid, model="claude-sonnet-4-5", tool="claude-code", **kw):
    usage = kw.pop("usage", tokens(input=M))
    return {"session_id": sid, "tool": tool, "by_model": {model: usage}, "totals": usage, **kw}


def round_(role, sid=None, tool="claude", **kw):
    return {"role": role, "tool": tool, "session_id": sid, **kw}


def rate(model, kind):
    return pricing.rates_for_model(model)[0][kind]


# ------------------------------------------------------------------ run-cost

def test_each_session_is_counted_once_and_split_by_role():
    rounds = [round_("coder", "c"), round_("reviewer", "r1", "codex"),
              round_("coder", "c"), round_("reviewer", "r2", "codex")]
    summaries = [session("c"), session("r1", "gpt-5.5", "codex", usage=tokens(output=M)),
                 session("r2", "gpt-5.5", "codex", usage=tokens(output=M)), session("unrelated")]
    out = reports.run_cost({"rounds": rounds}, summaries)
    assert out["coder"] == rate("claude-sonnet-4-5", "input")
    assert out["reviewer"] == 2 * rate("gpt-5.5", "output")
    assert out["total"] == out["coder"] + out["reviewer"]
    assert out["sessions"]["c"] == {"model": "claude-sonnet-4-5", "cost_usd": out["coder"]}
    assert set(out["sessions"]) == {"c", "r1", "r2"}


def test_an_unknown_session_has_no_model_and_no_cost_instead_of_a_guess():
    out = reports.run_cost({"rounds": [round_("coder", "missing")]}, [session("other")])
    assert out["sessions"] == {"missing": {"model": None, "cost_usd": None}} and out["total"] == 0


def test_a_session_id_only_matches_its_own_tool():
    out = reports.run_cost({"rounds": [round_("coder", "same", "codex")]}, [session("same")])
    assert out["total"] == 0


def test_the_main_model_ignores_lines_without_one():
    mixed = {"unknown": tokens(input=9), "claude-haiku-4-5": tokens(input=1), "claude-opus-5-5": tokens(output=5)}
    s = {**session("a"), "by_model": mixed}
    assert reports.run_cost({"rounds": [round_("coder", "a")]}, [s])["sessions"]["a"]["model"] == "claude-opus-5-5"
    s["by_model"] = {"unknown": tokens(input=9)}
    assert reports.run_cost({"rounds": [round_("coder", "a")]}, [s])["sessions"]["a"]["model"] is None


def test_an_unlisted_model_is_still_charged_so_it_cannot_slip_under_a_cap():
    out = reports.run_cost({"rounds": [round_("coder", "a")]}, [session("a", "brand-new-model")])
    assert out["total"] > 0 and out["fallback_tokens"] == M


def test_without_a_session_id_only_this_project_tool_and_window_count():
    cwd = "/work/app"
    inside, project = 1_783_591_500, mangle_path(cwd)  # 2026-07-09T10:05:00Z
    r = round_("coder", started="2026-07-09T10:00:00Z", ended="2026-07-09T10:10:00Z")
    match = session("x", projdir=project, mtime=inside)
    others = [session("late", projdir=project, mtime=inside + 3600), session("else", projdir="-other", mtime=inside),
              session("codex", "gpt-5.5", "codex", projdir=project, mtime=inside), session("no-mtime", projdir=project)]
    out = reports.run_cost({"cwd": cwd, "rounds": [r, dict(r)]}, [match, *others])
    assert out["coder"] == rate("claude-sonnet-4-5", "input")
    assert reports.run_cost({"rounds": [r]}, [match])["total"] == 0  # no project: never guess
    assert reports.run_cost({"cwd": cwd, "rounds": [{**r, "ended": None}]}, [match])["total"] == 0


@pytest.fixture
def logs(monkeypatch):
    """Real Claude Code logs in a temporary home, read by the real scanner."""
    home = Path(os.environ["HOME"])
    for adapter in ADAPTERS:
        monkeypatch.setattr(adapter, "SOURCE_DIR", str(home / ("logs-" + adapter.TOOL)))
    claude = home / "logs-claude-code" / "-work-app"
    (claude / "coder" / "subagents").mkdir(parents=True)
    (claude / "coder.jsonl").write_text(reply("m1"))
    (claude / "coder" / "subagents" / "agent-1.jsonl").write_text(reply("m2", agentId="1", isSidechain=True))
    return claude


def reply(id_, **extra):
    return json.dumps({"type": "assistant", "sessionId": "coder", "timestamp": "2026-12-01T10:00:00Z",
                       "message": {"id": id_, "role": "assistant", "model": "claude-opus-5-5", "content": [],
                                   "usage": {"input_tokens": M, "output_tokens": 0}}, **extra}) + "\n"


def run(monkeypatch, capsys, argv, stdin=None):
    if stdin is not None:
        monkeypatch.setattr(sys, "stdin", io.StringIO(stdin))
    assert cli.main(argv) == 0
    return capsys.readouterr().out


def test_run_cost_command_scans_first_and_includes_sub_agents(logs, monkeypatch, capsys):
    manifest = json.dumps({"rounds": [round_("coder", "coder")]})
    out = json.loads(run(monkeypatch, capsys, ["run-cost"], manifest))
    assert out["coder"] == 2 * rate("claude-opus-5-5", "input")
    with (logs / "coder.jsonl").open("a") as f:  # written after the first scan: counted at once
        f.write(reply("m3"))
    out = json.loads(run(monkeypatch, capsys, ["run-cost"], manifest))
    assert out["coder"] == 3 * rate("claude-opus-5-5", "input")


@pytest.mark.parametrize("bad", ["not json", "[]", "{}", '{"rounds": [1]}', '{"rounds": [{"session_id": "x"}, 2]}'])
def test_run_cost_command_rejects_malformed_requests(monkeypatch, bad):
    monkeypatch.setattr(reports, "fresh_summaries", lambda: [])
    monkeypatch.setattr(sys, "stdin", io.StringIO(bad))
    with pytest.raises(SystemExit) as exc:
        cli.main(["run-cost"])
    assert str(exc.value).startswith("prism-ledger run-cost: invalid request (")


@pytest.mark.parametrize("argv", [["run-cost"], ["tokens"]])
def test_a_failed_scan_is_an_error_not_an_old_number(monkeypatch, argv):
    monkeypatch.setattr(collector, "run", lambda args: 1)
    monkeypatch.setattr(sys, "stdin", io.StringIO('{"rounds": []}'))
    with pytest.raises(SystemExit) as exc:
        cli.main(argv)
    assert "scanning the AI tool logs failed" in str(exc.value)


def test_scan_wait_runs_after_the_scan_in_progress(logs):
    root = collector.default_root()
    root.mkdir(parents=True)
    done = []
    with collector.collector_lock(root) as held:
        assert held
        assert collector.run([]) == 0 and not collector.database(root).exists()  # leaves it to the other scan
        waiting = threading.Thread(target=lambda: done.append(collector.run(["--wait"])))
        waiting.start()
        time.sleep(0.3)
        assert not done
    waiting.join(timeout=30)
    assert done == [0] and collector.database(root).exists()


# -------------------------------------------------------------------- tokens

def test_tokens_command_reports_every_tool_and_never_counts_activity(logs, monkeypatch, capsys):
    out = json.loads(run(monkeypatch, capsys, ["tokens", "--json"]))
    assert out["schema_version"] == 1 and out["totals"]["input"] == 2 * M
    by_tool = {s["tool"]: s for s in out["sources"]}
    assert set(by_tool) == {a.TOOL for a in ADAPTERS} == set(reports.SOURCES)
    assert by_tool["claude-code"]["sessions"] == by_tool["claude-code"]["metered_sessions"] == 1
    assert "2,000,000 tokens" in run(monkeypatch, capsys, ["tokens"])
    only = json.loads(run(monkeypatch, capsys, ["tokens", "--json", "--tool", "codex"]))
    assert [s["tool"] for s in only["sources"]] == ["codex"] and only["totals"]["input"] == 0
    activity = reports.usage([session("a", tool="cursor")])
    assert activity["totals"]["input"] == 0 and activity["sources"][2]["sessions"] == 1


# --------------------------------------------------------------------- value

class Repo:
    """A throwaway repository whose history has fixed dates."""

    def __init__(self, path):
        self.path = path
        path.mkdir()
        self.git("init", "-b", "main")

    def git(self, *args, day="2026-06-10"):
        stamp = f"{day}T12:00:00"
        subprocess.run(["git", "-c", "user.email=t@example.com", "-c", "user.name=t", "-c", "commit.gpgsign=false",
                        "-c", "tag.gpgsign=false", "-C", str(self.path), *args], check=True, capture_output=True,
                       env={**os.environ, "GIT_AUTHOR_DATE": stamp, "GIT_COMMITTER_DATE": stamp})

    def save(self, name, text, subject, day="2026-06-10"):
        (self.path / name).write_text(text)
        self.git("add", "-A")
        self.git("commit", "-m", subject, day=day)


def test_value_counts_commits_prs_releases_and_lines_in_range(tmp_path, monkeypatch, capsys):
    repo = Repo(tmp_path / "app")
    repo.save("a.txt", "1\n", "chore: start", day="2026-05-01")
    repo.save("a.txt", "1\n2\n3\n", "feat: more (#42)")
    repo.save("b.txt", "x\n", "fix: resolve #100 for real")  # an issue, not a merged PR
    repo.git("tag", "v1.0")
    repo.git("checkout", "-b", "side")
    repo.save("c.txt", "y\n", "feat: side")
    repo.git("checkout", "main")
    repo.git("merge", "--no-ff", "-m", "Merge pull request #7 from x/side", "side")
    out = json.loads(run(monkeypatch, capsys, ["value", str(repo.path), "--since", "2026-06-01", "--json"]))
    assert (out["kind"], out["commits"], out["prs"], out["releases"]) == ("git", 3, 2, ["v1.0"])
    assert (out["files"], out["insertions"], out["deletions"]) == (3, 4, 0)
    assert "4 commits, 2 merged PRs, 1 releases" in run(monkeypatch, capsys, ["value", str(repo.path)])
    early = shipped.report(str(repo.path), until="2026-05-31")
    assert early["commits"] == 1 and early["releases"] == []


def test_value_without_commits_or_without_git(tmp_path, monkeypatch, capsys):
    assert shipped.report(str(Repo(tmp_path / "app").path))["commits"] == 0
    plain = tmp_path / "notes"
    (plain / "node_modules").mkdir(parents=True)
    (plain / "node_modules" / "skip.js").write_text("")
    for name, day in (("old", "2026-01-01"), ("new", "2026-06-10")):
        (plain / name).write_text("")
        stamp = time.mktime(time.strptime(day, "%Y-%m-%d"))
        os.utime(plain / name, (stamp, stamp))
    (plain / "broken").symlink_to(plain / "gone")
    assert shipped.report(str(plain))["files_touched"] == 2
    assert shipped.report(str(plain), since="2026-06-10", until="2026-06-10")["files_touched"] == 1
    assert "1 files modified" in run(monkeypatch, capsys, ["value", str(plain), "--since", "2026-02-01"])


@pytest.mark.parametrize("argv", [["value", "/no/such/dir"], ["value", ".", "--since", "June"]])
def test_value_rejects_bad_arguments(argv):
    with pytest.raises(SystemExit) as exc:
        cli.main(argv)
    assert str(exc.value).startswith("prism-ledger value: not a ")
