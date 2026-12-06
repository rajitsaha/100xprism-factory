"use strict";

// The npm package is a thin launcher: Factory itself is the Python package of the
// same name and version on PyPI. This module decides how to run it.

const fs = require("node:fs");
const path = require("node:path");

const PACKAGE = "100xprism-factory";
const OVERRIDE_ENV = "PRISM_FACTORY_CLI";

function onPath(command, env) {
  for (const dir of (env.PATH || "").split(path.delimiter)) {
    if (!dir) continue;
    try {
      fs.accessSync(path.join(dir, command), fs.constants.X_OK);
      return true;
    } catch {
      // keep looking
    }
  }
  return false;
}

// Returns {command, args} for the Python CLI, or null when no runner is available.
function plan({ version, args, env, has = (command) => onPath(command, env) }) {
  if (env[OVERRIDE_ENV]) return { command: env[OVERRIDE_ENV], args: [...args] };
  const spec = `${PACKAGE}==${version}`;
  if (has("uvx")) return { command: "uvx", args: ["--from", spec, PACKAGE, ...args] };
  if (has("pipx")) return { command: "pipx", args: ["run", "--spec", spec, PACKAGE, ...args] };
  return null;
}

const MISSING_RUNNER = [
  `${PACKAGE}: this npm package runs the Python CLI through uv or pipx, and neither is on PATH.`,
  "Install one of them and try again:",
  "  uv:   https://docs.astral.sh/uv/getting-started/installation/",
  "  pipx: https://pipx.pypa.io/stable/installation/",
  `Or point ${OVERRIDE_ENV} at an installed ${PACKAGE} executable.`,
].join("\n");

module.exports = { PACKAGE, OVERRIDE_ENV, MISSING_RUNNER, onPath, plan };
