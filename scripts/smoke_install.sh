#!/usr/bin/env bash
# Install a built release artifact into a throwaway prefix and home, then run it
# from outside the checkout: `version`, `install` (skill + SQLite schema), and a
# check that the installed skill carries the package version.
#
#   scripts/smoke_install.sh wheel dist/100xprism_factory-0.1.0-py3-none-any.whl
#   scripts/smoke_install.sh npm   dist/100xprism-factory-0.1.0.tgz
#
# Docker readiness is stubbed: this checks packaging, not the engine.
set -euo pipefail

kind="${1:?usage: smoke_install.sh wheel|npm ARTIFACT}"
artifact="$(cd "$(dirname "${2:?artifact path required}")" && pwd)/$(basename "$2")"
work="$(mktemp -d)"
trap 'rm -rf "$work"' EXIT

mkdir -p "$work/home" "$work/stub" "$work/run"
printf '#!/bin/sh\necho smoke-stub\n' > "$work/stub/docker"
chmod +x "$work/stub/docker"

case "$kind" in
  wheel)
    python3 -m venv "$work/venv"
    "$work/venv/bin/pip" install --quiet "$artifact"
    bin="$work/venv/bin/100xprism-factory"
    ;;
  npm)
    npm install --global --silent --prefix "$work/npm" "$artifact"
    bin="$work/npm/bin/100xprism-factory"
    ;;
  *)
    echo "smoke_install: unknown kind $kind" >&2
    exit 2
    ;;
esac

cd "$work/run"
export HOME="$work/home" FACTORY_DOCKER_BIN="$work/stub/docker"
unset XDG_STATE_HOME CLAUDE_CONFIG_DIR

version="$("$bin" version | python3 -c 'import json,sys; print(json.load(sys.stdin)["version"])')"
"$bin" install > "$work/install.json"
python3 - "$work/install.json" <<'PY'
import json, sys
result = json.load(open(sys.argv[1]))
assert result["status"] == "ok", result
assert result["database"]["ready"] and result["database"]["write_check"] == "passed", result
PY
grep -q "100xprism-factory $version" "$HOME/.claude/skills/factory/SKILL.md"
test -f "$HOME/.local/state/100xprism-factory/factory.sqlite3"
echo "smoke_install: $kind $version ok"
