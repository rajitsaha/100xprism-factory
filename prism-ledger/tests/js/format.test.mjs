import test from "node:test";
import assert from "node:assert/strict";
import * as f from "../../src/prism_ledger/web/static/format.js";

test("money, numbers and durations", () => {
  assert.equal(f.usd(null), "—");
  assert.equal(f.usd(1234.5), "$1,234.50");
  assert.equal(f.usd(0.0012), "$0.0012");
  assert.equal(f.usd("abc"), "—");
  assert.equal(f.num(12345), "12,345");
  assert.equal(f.compact(1500000), "1.5M");
  assert.equal(f.dur(3720), "1h 2m");
  assert.equal(f.dur(59), "1m");
  assert.equal(f.dur(-1), "—");
  assert.equal(f.pct(0.1234), "12.3%");
  assert.equal(f.plural(1, "task"), "1 task");
  assert.equal(f.plural(2, "task"), "2 tasks");
  assert.equal(f.toolName("claude-code"), "Claude Code");
  assert.equal(f.repoShort("github.com/a/b"), "a/b");
});

test("days must be real YYYY-MM-DD dates", () => {
  assert.ok(f.isDay("2026-12-17"));
  for (const bad of ["2026-02-30", "2026-1-01", "x2026-01-01", "2026-01-01T00:00", "", null, 20260101, "<img>"]) {
    assert.equal(f.isDay(bad), false, String(bad));
  }
  assert.equal(f.fmtDay("garbage"), "—");
  assert.equal(f.fmtDay("2026-12-17"), "Dec 17");
});

test("dayRange covers the window up to today and the data's real span for all", () => {
  assert.deepEqual(f.dayRange("3", [], "2026-12-17"), ["2026-12-15", "2026-12-16", "2026-12-17"]);
  assert.deepEqual(f.dayRange("all", [{ day: "2026-12-15" }, { day: "nope" }, { day: "2027-01-01" }], "2026-12-17"),
    ["2026-12-15", "2026-12-16", "2026-12-17"]);
  assert.deepEqual(f.dayRange("all", [], "2026-12-17"), ["2026-12-17"]);
  assert.deepEqual(f.dayRange("-5", [], "2026-12-17"), ["2026-12-17"]);
  assert.deepEqual(f.dayRange("x", [], "bad"), []);
});

test("dayRange never loops more than 3660 days, whatever the data says", () => {
  const forged = [{ day: "1000-01-01" }, { day: "0001-01-01" }];
  const t0 = Date.now();
  assert.equal(f.dayRange("all", forged, "2026-12-17").length, f.MAX_DAYS);
  assert.equal(f.dayRange("99999999", [], "2026-12-17").length, f.MAX_DAYS);
  assert.ok(Date.now() - t0 < 2000);
  assert.equal(f.dayRange("all", forged, "2026-12-17").at(-1), "2026-12-17");
});

test("maxOf handles big arrays without spreading", () => {
  const big = Array.from({ length: 300000 }, (_, i) => ({ v: i }));
  assert.equal(f.maxOf(big, r => r.v), 299999);
  assert.equal(f.maxOf([], r => r.v), 0);
  assert.equal(f.maxOf([{ v: "x" }, { v: 2 }], r => r.v), 2);
  assert.equal(f.niceMax(0), 1);
  assert.equal(f.niceMax(37), 50);
});

test("sortRows keeps unknown values last and compares strings naturally", () => {
  const rows = [{ k: 2 }, { k: null }, { k: 10 }];
  assert.deepEqual(f.sortRows(rows, "k", -1).map(r => r.k), [10, 2, null]);
  assert.deepEqual(f.sortRows(rows, "k", 1).map(r => r.k), [2, 10, null]);
  assert.deepEqual(f.sortRows([{ k: "TASK-10" }, { k: "TASK-9" }], "k", 1).map(r => r.k), ["TASK-9", "TASK-10"]);
  assert.ok(f.matches("ab", "xAbc", null));
  assert.ok(!f.matches("zz", "xAbc"));
});

test("relative times", () => {
  const now = Date.parse("2026-12-17T12:00:00Z");
  assert.equal(f.ago("2026-12-17T11:59:30Z", now), "just now");
  assert.equal(f.ago("2026-12-17T11:00:00Z", now), "1 h ago");
  assert.equal(f.ago("2026-12-17T06:00:00Z", now), "6 h ago");
  assert.equal(f.ago("2026-12-10T12:00:00Z", now), "7 days ago");
  assert.equal(f.ago(null, now), "never");
  assert.equal(f.hoursSince("bad", now), Infinity);
  assert.equal(f.ownerLabel("1234567890", {}), "12345678");
  assert.equal(f.ownerLabel("u", { u: "a@b" }), "a@b");
});

test("headline keeps whole sentences and words", () => {
  assert.equal(f.headline(null), "");
  assert.equal(f.headline("  Short   title "), "Short title");
  const long = "#501 / #502 Canada web private candidate. A consenting Toronto or Vancouver tester, admitted by invitation behind a default-deny gate, can use the site.";
  assert.equal(f.headline(long), "#501 / #502 Canada web private candidate.");
  const noStop = "word ".repeat(60).trim();
  const h = f.headline(noStop, 50);
  assert.ok(h.endsWith("…") && h.length <= 51 && !h.includes("wor…"), h);
  assert.equal(f.headline("a".repeat(200), 10), "a".repeat(10) + "…");  // one huge word: cut, but marked
  assert.equal(f.headline("Hi. " + "x ".repeat(100), 40).endsWith("…"), true);  // a 3-character sentence is too short
});

test("elapsed counts up from a start time and is empty without one", () => {
  const now = Date.parse("2026-12-18T12:00:00Z");
  assert.equal(f.elapsed("2026-12-18T11:59:30Z", now), "<1 min");
  assert.equal(f.elapsed("2026-12-18T11:48:00Z", now), "12 min");
  assert.equal(f.elapsed("2026-12-18T11:00:00Z", now), "1 h");
  assert.equal(f.elapsed("2026-12-18T10:55:00Z", now), "1 h 5 min");
  assert.equal(f.elapsed("2026-12-15T12:00:00Z", now), "3 days");
  assert.equal(f.elapsed("2026-12-18T12:05:00Z", now), "<1 min");
  assert.equal(f.elapsed(null, now), "");
  assert.equal(f.elapsed("not a date", now), "");
});
