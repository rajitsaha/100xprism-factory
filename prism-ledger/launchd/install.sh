#!/bin/sh
# Install the hourly snapshot + collect job for the current user.
set -eu
PROJECT=$(cd "$(dirname "$0")/.." && pwd)
UV=$(command -v uv)
DEST="$HOME/Library/LaunchAgents/com.100xprism.prism-ledger.plist"
mkdir -p "$HOME/.local/share/prism-ledger" "$HOME/.config/prism-ledger"
sed -e "s#__UV__#$UV#g" -e "s#__PROJECT__#$PROJECT#g" -e "s#__HOME__#$HOME#g" \
  "$PROJECT/launchd/com.100xprism.prism-ledger.plist" > "$DEST"
launchctl bootout "gui/$(id -u)" "$DEST" 2>/dev/null || true
launchctl bootstrap "gui/$(id -u)" "$DEST"
echo "Installed $DEST (hourly). Log: $HOME/.local/share/prism-ledger/collect.log"
