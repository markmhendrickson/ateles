#!/usr/bin/env bash
# Install the daily Withings import launchd agent.
# Renders and validates the template first; only a clean render replaces the
# installed plist (see ../_install_plist.sh).
#
# Do not run this until the Withings consent step is done and the health
# session has said go: until then the job only prints that it is waiting.
set -euo pipefail

TEMPLATE="com.ateles.health-import.plist.tmpl"
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
DEST="$HOME/Library/LaunchAgents/com.ateles.health-import.plist"

source "$SCRIPT_DIR/../_install_plist.sh"
install_rendered_plist "health-import" "com.ateles.health-import" "$SCRIPT_DIR/$TEMPLATE" "$DEST"
ateles_install_summary "health-import"
echo "Schedule: daily at 08:30 local time."
echo "State and the rotating Withings token pair: ~/.ateles-work/health-import/ (mode 0600)."
echo "Dry run: python3 health_import.py --dry-run"
echo "Logs: ~/Library/Logs/ateles/health-import.log"
