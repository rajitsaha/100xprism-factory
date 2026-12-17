"""The scanner's entry point, file filters and activity-only tools, in process."""

import io
import json
import os
from contextlib import redirect_stderr
from pathlib import Path

import pytest

from prism_ledger.scanner import collector
from prism_ledger.scanner.adapters import antigravity
from prism_ledger.scanner.store import TokenStore


def claude_line(n=10, session="one", text="hello"):
    return json.dumps({"type": "assistant", "sessionId": session, "timestamp": "2026-10-11T10:00:00Z",
                       "message": {"role": "assistant", "model": "claude-sonnet-4-5", "content": text,
                                   "usage": {"input_tokens": n, "output_tokens": 1}}}) + "\n"


@pytest.fixture(autouse=True)
def _no_home_discovery(monkeypatch):
    monkeypatch.setattr(collector._value, "scan_home", lambda *a, **k: ({}, {}))
    monkeypatch.setattr(collector._value, "load_store", lambda *a, **k: {})


@pytest.fixture
def logs(tmp_path, monkeypatch):
    source = tmp_path / "claude"
    source.mkdir()
    (source / "one.jsonl").write_text(claude_line())
    monkeypatch.setattr(collector, "source_locations", lambda: [("claude-code", str(source))])
    return source


def summaries(db):
    store = TokenStore(db)
    try:
        return store.summaries()
    finally:
        store.close()


def test_main_creates_a_private_root_and_scans(tmp_path, logs):
    root = tmp_path / "scanner"
    assert collector.main(["--root", str(root), "--import-from", str(tmp_path / "none.sqlite3")]) == 0
    assert oct(root.stat().st_mode & 0o777) == "0o700"
    assert [row["totals"]["input"] for row in summaries(root / "tokens.sqlite3")] == [10]
    assert "collection files=1" in (root / "scanner.log").read_text()


def test_import_happens_once_and_keeps_history_without_logs(tmp_path, logs):
    legacy = tmp_path / "old" / "token-economics.sqlite3"
    old = TokenStore(legacy)
    with old.transaction():
        old.conn.execute("INSERT INTO session_summaries VALUES ('codex:gone','codex','p',?,0)",
                         (json.dumps({"totals": {"input": 5}}),))
    old.close()
    root = tmp_path / "scanner"
    assert collector.main(["--root", str(root), "--import-from", str(legacy)]) == 0
    assert sorted(row["totals"]["input"] for row in summaries(root / "tokens.sqlite3")) == [5, 10]
    assert not (root / "tokens.sqlite3.importing").exists()
    # A later run never imports again, even if the old database changes.
    old = TokenStore(legacy)
    with old.transaction():
        old.conn.execute("DELETE FROM session_summaries")
    old.close()
    assert not collector.import_legacy(root / "tokens.sqlite3", legacy)
    assert collector.main(["--root", str(root), "--import-from", str(legacy)]) == 0
    assert sorted(row["totals"]["input"] for row in summaries(root / "tokens.sqlite3")) == [5, 10]


def test_import_rejects_a_foreign_database(tmp_path):
    foreign = tmp_path / "foreign.sqlite3"
    import sqlite3

    conn = sqlite3.connect(foreign)
    conn.execute("CREATE TABLE other(x)")
    conn.commit()
    conn.close()
    db = tmp_path / "scanner" / "tokens.sqlite3"
    db.parent.mkdir()
    with pytest.raises(ValueError, match="foreign"):
        collector.import_legacy(db, foreign)
    assert not db.exists()


def test_content_search_toggles_and_fence(tmp_path, logs):
    root = tmp_path / "scanner"
    args = ["--root", str(root), "--import-from", str(tmp_path / "none")]
    assert collector.main(args) == 0
    assert collector.main(args + ["--enable-content-search"]) == 0
    assert collector.main(args) == 0
    store = TokenStore(root / "tokens.sqlite3")
    assert len(store.search("hello")) == 1
    store.close()
    assert collector.main(args + ["--disable-content-search"]) == 0
    assert (root / "content-search-disabled").exists()
    assert collector.main(args + ["--enable-content-search"]) == 0
    assert not (root / "content-search-disabled").exists()
    (root / "content-search-disabled").symlink_to(tmp_path / "elsewhere")
    with pytest.raises(ValueError, match="search preference"):
        collector.main(args + ["--disable-content-search"])


def test_a_second_scanner_exits_without_work(tmp_path, logs, monkeypatch):
    root = tmp_path / "scanner"
    root.mkdir()
    monkeypatch.setattr(collector, "collect_once", lambda *a, **k: pytest.fail("ran while locked"))
    with collector.collector_lock(root) as held:
        assert held
        assert collector.main(["--root", str(root)]) == 0


def test_symlinked_root_and_log_are_refused(tmp_path, logs):
    real = tmp_path / "real"
    real.mkdir()
    (tmp_path / "link").symlink_to(real)
    with pytest.raises(ValueError, match="root is a symlink"):
        collector.main(["--root", str(tmp_path / "link")])
    root = tmp_path / "scanner"
    root.mkdir()
    (root / "scanner.log").symlink_to(tmp_path / "x.log")
    with pytest.raises(ValueError, match="log is a symlink"):
        collector.main(["--root", str(root), "--import-from", str(tmp_path / "none")])


def test_run_reports_only_the_exception_class(tmp_path, monkeypatch):
    monkeypatch.setattr(collector, "main", lambda argv=None: (_ for _ in ()).throw(RuntimeError("prompt text")))
    err = io.StringIO()
    with redirect_stderr(err):
        assert collector.run([]) == 1
    assert err.getvalue() == "prism-ledger scan failed: RuntimeError\n"


def test_default_locations_cover_every_adapter():
    tools = [tool for tool, _ in collector.source_locations()]
    assert tools == ["claude-code", "codex", "cursor", "antigravity", "pi"]
    assert collector.default_root().parts[-3:] == ("share", "prism-ledger", "scanner")
    assert collector.legacy_database().name == "token-economics.sqlite3"


def test_inventory_keeps_only_each_tool_s_log_files(tmp_path):
    root = tmp_path / "src"
    for rel in ("a/agent-transcripts/x.jsonl", "a/other/y.jsonl", "a/agent-transcripts/z.txt",
                "conversations/c.pb", "brain/s/t.metadata.json", "brain/s/t.json", "notes.jsonl",
                "2026/rollout-1.jsonl", "2026/other.jsonl"):
        (root / rel).parent.mkdir(parents=True, exist_ok=True)
        (root / rel).write_text("{}\n")
    (root / "linked.jsonl").symlink_to(root / "notes.jsonl")
    (root / "linkdir").symlink_to(root / "a")

    def names(tool):
        return sorted(Path(p).relative_to(root.resolve()).as_posix() for p, _ in collector.inventory(tool, root))

    assert names("cursor") == ["a/agent-transcripts/x.jsonl"]
    assert names("antigravity") == ["brain/s/t.metadata.json", "conversations/c.pb"]
    assert names("codex") == ["2026/rollout-1.jsonl"]
    assert names("claude-code") == ["2026/other.jsonl", "2026/rollout-1.jsonl", "a/agent-transcripts/x.jsonl",
                                    "a/other/y.jsonl", "notes.jsonl"]
    assert collector.inventory("claude-code", tmp_path / "missing") == []


def test_unreadable_location_is_degraded_not_fatal(tmp_path, monkeypatch):
    db = tmp_path / "db" / "tokens.sqlite3"

    def broken(tool, root):
        raise PermissionError("denied")

    monkeypatch.setattr(collector, "inventory", broken)
    out = collector.collect_once(str(db), locations=[("claude-code", str(tmp_path))])
    assert out["files_parsed"] == 0
    store = TokenStore(db)
    row = store.conn.execute("SELECT committed_status, last_error FROM source_locations").fetchone()
    store.close()
    assert tuple(row) == ("degraded", "inventory failed: PermissionError")


def test_cursor_and_antigravity_record_activity_without_tokens(tmp_path, monkeypatch):
    cursor_root = tmp_path / "cursor" / "projects"
    transcript = cursor_root / "-Users-x-app" / "agent-transcripts" / "t1.jsonl"
    transcript.parent.mkdir(parents=True)
    transcript.write_text(json.dumps({"role": "user", "message": {"content": "hi there"}}) + "\n"
                          + json.dumps({"role": "assistant", "message": "ok"}) + "\n")
    gemini = tmp_path / "antigravity"
    (gemini / "conversations").mkdir(parents=True)
    (gemini / "conversations" / "sess-1.pb").write_bytes(b"\x00\x01")
    (gemini / "brain" / "sess-1").mkdir(parents=True)
    (gemini / "brain" / "sess-1" / "task.metadata.json").write_text(json.dumps({"updatedAt": "2026-12-01T10:00:00Z"}))
    (gemini / "brain" / "sess-1" / "bad.metadata.json").write_text("{")
    monkeypatch.setattr(antigravity, "SOURCE_DIR", str(gemini))
    db = tmp_path / "db" / "tokens.sqlite3"
    with redirect_stderr(io.StringIO()) as err:
        collector.collect_once(str(db), locations=[("cursor", str(cursor_root)), ("antigravity", str(gemini))])
    assert "skipped unreadable artifact" in err.getvalue()
    rows = {row["tool"]: row for row in summaries(db)}
    assert set(rows) == {"cursor", "antigravity"}
    assert rows["antigravity"]["activity"]["artifacts"] == 2
    assert rows["antigravity"]["activity"]["day"] == "2026-12-01"
    for row in rows.values():
        assert row["totals"] == {"input": 0, "output": 0, "cache_read": 0, "cache_write": 0}


def test_cursor_rejects_a_malformed_complete_record(tmp_path):
    path = tmp_path / "agent-transcripts" / "t.jsonl"
    path.parent.mkdir()
    path.write_text("{not json}\n")
    with pytest.raises(ValueError):
        collector.parse_source("cursor", str(path), 0, None, None, {})
    path.write_text(json.dumps({"role": "user", "message": "x"}) + "\n" + "{partial")  # an unfinished last line
    assert collector.parse_source("cursor", str(path), 0, None, None, {})["summary"]["tool"] == "cursor"


def test_append_checkpoint_is_rejected_when_earlier_bytes_change(tmp_path, monkeypatch):
    """The append fast path reuses a checkpoint only if the bytes before it are unchanged."""
    monkeypatch.setattr(collector, "TAIL_BYTES", 8)
    monkeypatch.setattr(collector, "BLOCK_BYTES", 16)
    path = tmp_path / "s.jsonl"
    path.write_bytes(b"0123456789abcdefXYZ")
    st = path.stat()
    hashes = collector.StreamingFileHashes()
    hashes(path.read_bytes())
    blocks, partial_length, partial_digest, tail = hashes.checkpoint()
    row = {"parser_version": "1", "last_error": None, "device": st.st_dev, "inode": st.st_ino, "size": st.st_size,
           "parsed_offset": st.st_size, "partial_length": partial_length, "partial_digest": partial_digest,
           "tail_anchor": tail}
    assert collector.append_hash_observer(row, str(path), st, "1") is not None
    assert collector.append_hash_observer(dict(row, parser_version="0"), str(path), st, "1") is None
    assert collector.append_hash_observer(dict(row, partial_digest="0" * 64), str(path), st, "1") is None
    assert collector.append_hash_observer(dict(row, tail_anchor="0" * 64), str(path), st, "1") is None
    # A tail longer than the partial block is read from the file itself.
    longer = dict(row, partial_length=0, partial_digest=None, parsed_offset=16)
    longer["tail_anchor"] = collector.read_digest(str(path), 8, 8)
    assert collector.append_hash_observer(longer, str(path), st, "1") is not None
    assert collector.append_hash_observer(dict(longer, tail_anchor="0" * 64), str(path), st, "1") is None
    with pytest.raises(ValueError, match="source changed"):
        collector.read_digest(str(path), 10, 100)
    os.truncate(path, 4)
    assert collector.append_hash_observer(row, str(path), path.stat(), "1") is None
