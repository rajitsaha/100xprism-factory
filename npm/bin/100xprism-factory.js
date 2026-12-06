#!/usr/bin/env node
"use strict";

const { spawnSync } = require("node:child_process");
const { MISSING_RUNNER, plan } = require("../launcher.js");
const { version } = require("../../package.json");

const target = plan({ version, args: process.argv.slice(2), env: process.env });
if (!target) {
  console.error(MISSING_RUNNER);
  process.exit(127);
}

const result = spawnSync(target.command, target.args, { stdio: "inherit" });
if (result.error) {
  console.error(`100xprism-factory: could not run ${target.command}: ${result.error.message}`);
  process.exit(127);
}
if (result.signal) {
  process.kill(process.pid, result.signal);
} else {
  process.exit(result.status === null ? 1 : result.status);
}
