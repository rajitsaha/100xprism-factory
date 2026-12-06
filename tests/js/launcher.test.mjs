import assert from "node:assert/strict";
import { createRequire } from "node:module";
import { test } from "node:test";

const require = createRequire(import.meta.url);
const { plan, onPath } = require("../../npm/launcher.js");

const only = (...names) => (command) => names.includes(command);

test("uvx is preferred and pins the npm package's version", () => {
  const target = plan({ version: "1.2.3", args: ["version"], env: {}, has: only("uvx", "pipx") });
  assert.deepEqual(target, { command: "uvx", args: ["--from", "100xprism-factory==1.2.3", "100xprism-factory", "version"] });
});

test("pipx is used when uvx is absent", () => {
  const target = plan({ version: "1.2.3", args: ["a", "b"], env: {}, has: only("pipx") });
  assert.deepEqual(target, { command: "pipx", args: ["run", "--spec", "100xprism-factory==1.2.3", "100xprism-factory", "a", "b"] });
});

test("the override wins over any runner", () => {
  const target = plan({ version: "1.2.3", args: ["x"], env: { PRISM_FACTORY_CLI: "/opt/factory" }, has: only("uvx") });
  assert.deepEqual(target, { command: "/opt/factory", args: ["x"] });
});

test("no runner yields no plan", () => {
  assert.equal(plan({ version: "1.2.3", args: [], env: {}, has: only() }), null);
});

test("onPath ignores empty PATH entries and missing commands", () => {
  assert.equal(onPath("definitely-not-a-command", { PATH: ":/nonexistent" }), false);
  assert.equal(onPath("sh", { PATH: "/nonexistent:/bin" }), true);
  assert.equal(onPath("sh", {}), false);
});
