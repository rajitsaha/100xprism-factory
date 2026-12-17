"""`prism-ledger price`, Codex counter validation and Cursor content shapes."""

import io
import json
import sys

import pytest

from prism_ledger import cli
from prism_ledger.scanner import pricing
from prism_ledger.scanner.adapters import cursor


def price(monkeypatch, capsys, request):
    monkeypatch.setattr(sys, "stdin", io.StringIO(request if isinstance(request, str) else json.dumps(request)))
    code = cli.main(["price"])
    return code, capsys.readouterr().out


def test_price_sessions_and_unknown_models(monkeypatch, capsys):
    tokens = {"input": 1_000_000, "output": 0, "cache_read": 0, "cache_write": 0}
    code, out = price(monkeypatch, capsys, {"sessions": [{"tokens": tokens, "model": "claude-opus-5-5"},
                                                         {"tokens": tokens, "model": "no-such-model"}]})
    assert code == 0 and json.loads(out) == ["4.0", None]


def test_price_one_codex_turn(monkeypatch, capsys):
    usage = {"input_tokens": 1000, "cached_input_tokens": 200, "output_tokens": 10}
    code, out = price(monkeypatch, capsys, {"usage": usage, "model": "gpt-5.5"})
    assert code == 0
    assert json.loads(out)["tokens"] == {"input": 800, "output": 10, "cache_read": 200, "cache_write": 0}


@pytest.mark.parametrize("request_", ["not json", "[]", '{"sessions": [{}]}', '{"neither": 1}'])
def test_price_rejects_malformed_requests(monkeypatch, capsys, request_):
    monkeypatch.setattr(sys, "stdin", io.StringIO(request_))
    with pytest.raises(SystemExit) as exc:
        cli.main(["price"])
    assert str(exc.value).startswith("prism-ledger price: invalid request (")


def test_codex_counters_reject_impossible_values():
    assert pricing.codex_counters({"input_tokens": -1}) is None
    assert pricing.codex_counters({"input_tokens": 1.5}) is None
    assert pricing.normalize_codex_tokens("not a dict") is None
    assert pricing.codex_turn_economics({"input_tokens": 1}, "gpt-5.5") is None
    assert pricing.codex_turn_economics({"input_tokens": 1, "output_tokens": 1, "cached_input_tokens": 5}, "gpt-5.5") is None
    unpriced = pricing.codex_turn_economics({"input_tokens": 3, "output_tokens": 1}, "no-such-model")
    assert unpriced == {"tokens": {"input": 3, "output": 1, "cache_read": 0, "cache_write": 0}, "estimated_usd": None}


def test_cursor_counts_text_in_every_content_shape(tmp_path):
    path = tmp_path / "projects" / "-Users-x-app" / "agent-transcripts" / "t.jsonl"
    path.parent.mkdir(parents=True)
    rows = [{"role": "user", "message": {"content": [{"text": "abc"}, ["de"], 7]}}, "a bare string", "{bad"]
    path.write_text("\n".join(json.dumps(r) if not str(r).startswith("{bad") else r for r in rows) + "\n")
    summary = cursor.parse_file(str(path))
    assert summary["tool"] == "cursor"
    assert summary["activity"]["messages"] == 1
