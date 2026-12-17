// node --test tests/js
import test from "node:test";
import assert from "node:assert/strict";
import { html, raw, escapeHTML, safeGithubUrl, safePrUrl, safeCheckUrl, isSafeHTML } from "../../src/prism_ledger/web/static/dom.js";

test("html escapes every interpolated value, including quotes and backticks", () => {
  const evil = `"><img src=x onerror=alert(1)>'\`&`;
  const out = String(html`<p title="${evil}">${evil}</p>`);
  assert.ok(!out.includes("<img"));
  assert.ok(!out.includes(`"><`));
  assert.ok(out.includes("&quot;&gt;&lt;img src=x onerror=alert(1)&gt;&#39;&#96;&amp;"));
  assert.equal(escapeHTML(null), "");
});

test("nested html output is escaped unless wrapped in raw()", () => {
  const inner = html`<b>${"<i>"}</b>`;
  assert.equal(String(html`<p>${inner}</p>`), "<p>&lt;b&gt;&amp;lt;i&amp;gt;&lt;/b&gt;</p>");
  assert.equal(String(html`<p>${raw(inner)}</p>`), "<p><b>&lt;i&gt;</b></p>");
  assert.equal(String(html`<ul>${raw([html`<li>${1}</li>`, html`<li>${"<2>"}</li>`])}</ul>`), "<ul><li>1</li><li>&lt;2&gt;</li></ul>");
  assert.equal(String(html`${null}${undefined}${false}${0}`), "0");
  assert.equal(String(html`${raw(null)}`), "");
  assert.ok(isSafeHTML(inner));
});

test("raw() refuses anything that is not html output", () => {
  assert.throws(() => raw("<b>x</b>"), TypeError);
  assert.throws(() => raw(["<b>"]), TypeError);
  assert.throws(() => raw({ text: "<b>" }), TypeError);
});

test("html refuses event handler and style attributes, script and style tags", () => {
  assert.throws(() => html`<a onclick="${"x"}">`, TypeError);
  assert.throws(() => html`<a style="${"x"}">`, TypeError);
  assert.throws(() => html`<script>${1}</script>`, TypeError);
  assert.throws(() => html`<p style="color:red">x</p>`, TypeError);
});

test("URL attributes only take internal paths and github.com", () => {
  const href = v => /href="([^"]*)"/.exec(String(html`<a href="${v}">x</a>`))[1];
  assert.equal(href("javascript:alert(1)"), "#");
  assert.equal(href(" javascript:alert(1)"), "#");
  assert.equal(href("JaVaScRiPt:alert(1)"), "#");
  assert.equal(href("data:text/html,<b>"), "#");
  assert.equal(href("https://evil.example/"), "#");
  assert.equal(href("//evil.example/x"), "#");
  assert.equal(href("/\\evil.example"), "#");
  assert.equal(href("https://github.com@evil.tld/x"), "#");
  assert.equal(href("/work/a/b/EPIC-1?x=1&y=2"), "/work/a/b/EPIC-1?x=1&amp;y=2");
  assert.equal(href("#main"), "#main");
  assert.equal(href("https://github.com/o/r/pull/1"), "https://github.com/o/r/pull/1");
});

test("safeGithubUrl accepts only github.com/<owner>/<repo> and positive integers", () => {
  assert.equal(safeGithubUrl("github.com/acme/app", "pull", 603), "https://github.com/acme/app/pull/603");
  assert.equal(safeGithubUrl("github.com/acme/app.js", "issues", "12"), "https://github.com/acme/app.js/issues/12");
  for (const [repo, kind, n] of [
    ["github.com@evil.tld/x", "pull", 1], ["github.com@evil.tld/x/y", "pull", 1], ["evil.tld/acme/app", "pull", 1],
    ["github.com/acme", "pull", 1], ["github.com/acme/app/extra", "pull", 1], ["javascript:alert(1)//github.com/a/b", "pull", 1],
    ["github.com/acme/app", "pull", 0], ["github.com/acme/app", "pull", -3], ["github.com/acme/app", "pull", 1.5],
    ["github.com/acme/app", "pull", "1e3"], ["github.com/acme/app", "pull", null], ["github.com/acme/app", "commits", 1],
    ["github.com/../app", "pull", 1], [null, "pull", 1], [{}, "pull", 1], ["github.com/a/b\n", "pull", 1],
  ]) assert.equal(safeGithubUrl(repo, kind, n), null, `${repo} ${kind} ${n}`);
});

test("PR and check URLs match GitHub's exact shapes", () => {
  assert.equal(safePrUrl("https://github.com/a/b/pull/9"), "https://github.com/a/b/pull/9");
  assert.equal(safePrUrl("https://github.com/a/b/issues/9"), "https://github.com/a/b/issues/9");
  for (const bad of ["javascript:alert(1)", "https://github.com@evil.tld/a/b/pull/1", "http://github.com/a/b/pull/1",
    "https://github.com/a/b/pull/1/../../x", "https://github.com/a/b/pull/1?x", "https://evil/a/b/pull/1", 7]) {
    assert.equal(safePrUrl(bad), null, String(bad));
  }
  assert.equal(safeCheckUrl("https://github.com/a/b/actions/runs/5/job/6"), "https://github.com/a/b/actions/runs/5/job/6");
  assert.equal(safeCheckUrl("https://github.com/a/b/runs/5"), "https://github.com/a/b/runs/5");
  assert.equal(safeCheckUrl("https://x.githubusercontent.com/a"), null);
});
