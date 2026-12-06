#!/usr/bin/env node
// npm/npx launcher for 100xPrism Factory.
//
// Factory is a pure-Python CLI with no runtime dependencies, so this package
// bundles its source and runs it with a local Python 3.11+ that has sqlite3.
// If none is found, it falls back to `uvx` with the matching PyPI release.
"use strict";

const { spawn, spawnSync } = require("node:child_process");
const path = require("node:path");

const pkg = require("../package.json");
const LAUNCHER = path.join(__dirname, "launch.py");
const MIN = [3, 11];
const PROBE = "import sys, sqlite3; print('%d.%d' % sys.version_info[:2])";

function probe(cmd) {
  const res = spawnSync(cmd, ["-c", PROBE], { encoding: "utf8", timeout: 15000 });
  if (res.error || res.status !== 0) {
    const missingSqlite = /No module named '?_?sqlite3/.test(res.stderr || "");
    return { ok: false, missingSqlite };
  }
  const [major, minor] = res.stdout.trim().split(".").map(Number);
  const ok = major > MIN[0] || (major === MIN[0] && minor >= MIN[1]);
  return { ok, version: `${major}.${minor}` };
}

function findPython() {
  const candidates = [];
  if (process.env.FACTORY_PYTHON) candidates.push(process.env.FACTORY_PYTHON);
  candidates.push("python3", "python3.13", "python3.12", "python3.11", "python");
  const notes = [];
  for (const cmd of candidates) {
    const result = probe(cmd);
    if (result.ok) return { cmd, notes };
    if (result.missingSqlite) notes.push(`${cmd} has no sqlite3 module`);
    else if (result.version) notes.push(`${cmd} is Python ${result.version}`);
  }
  return { cmd: null, notes };
}

function hasCommand(cmd) {
  const res = spawnSync(cmd, ["--version"], { stdio: "ignore", timeout: 15000 });
  return !res.error && res.status === 0;
}

function run(cmd, args) {
  const child = spawn(cmd, args, { stdio: "inherit" });
  for (const sig of ["SIGINT", "SIGTERM", "SIGHUP"]) {
    process.on(sig, () => {
      if (!child.killed) child.kill(sig);
    });
  }
  child.on("error", (err) => {
    process.stderr.write(`100xprism-factory: could not start ${cmd}: ${err.message}\n`);
    process.exit(1);
  });
  child.on("exit", (code, signal) => {
    if (signal) {
      process.removeAllListeners(signal);
      process.kill(process.pid, signal);
      return;
    }
    process.exit(code === null ? 1 : code);
  });
}

function main() {
  const args = process.argv.slice(2);

  // The /factory skill calls `100xprism-factory` on PATH. A one-off `npx` run
  // does not leave it there, so say how to keep it.
  if (process.env.npm_command === "exec" && args[0] === "install") {
    process.stderr.write(
      "100xprism-factory: the /factory skill runs `100xprism-factory` from PATH. " +
        "Keep it installed with `npm install -g 100xprism-factory` (or pipx/uv).\n"
    );
  }

  const { cmd, notes } = findPython();
  if (cmd) return run(cmd, [LAUNCHER, ...args]);

  if (hasCommand("uvx")) {
    return run("uvx", ["--from", `100xprism-factory==${pkg.version}`, "100xprism-factory", ...args]);
  }

  const detail = notes.length ? ` (${notes.join("; ")})` : "";
  process.stderr.write(
    `100xprism-factory: needs Python ${MIN.join(".")}+ with sqlite3${detail}.\n` +
      "Install Python 3.11+ (or uv: https://docs.astral.sh/uv/), or set FACTORY_PYTHON to its path.\n"
  );
  process.exit(1);
}

main();
