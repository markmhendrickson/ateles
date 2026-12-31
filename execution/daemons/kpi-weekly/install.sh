#!/usr/bin/env bash
# Install the Monday KPI collector after rendering and validating its plist.
set -euo pipefail

TEMPLATE="com.ateles.kpi-weekly.plist.tmpl"
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
DEST="$HOME/Library/LaunchAgents/com.ateles.kpi-weekly.plist"

source "$SCRIPT_DIR/../_install_plist.sh"
install_rendered_plist "kpi-weekly" "com.ateles.kpi-weekly" "$SCRIPT_DIR/$TEMPLATE" "$DEST"
ateles_install_summary "kpi-weekly"
echo "Schedule: Monday 06:00 local time (the host must use Europe/Madrid)."
echo "Set METRICS_NPM_PACKAGE, METRICS_REPOS, METRICS_SWARM_ARTIFACT and METRICS_SWARM_LOGINS in the host's materialized daemon environment."
echo "Set NEOTOMA_BASE_URL and NEOTOMA_PROD_BASE_URL to the pinned production origin; the unauthenticated /health response must report environment=production."
echo "Summary: ~/.local/state/ateles/kpi-weekly-summary.md; run status: ~/.local/state/ateles/kpi-weekly-status.txt (private, sends nothing)."
echo "Logs: ~/Library/Logs/ateles/kpi-weekly.log"
