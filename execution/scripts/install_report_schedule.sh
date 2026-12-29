#!/usr/bin/env bash
# Entry point for the daily report LaunchAgents.
set -euo pipefail

script_dir="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
exec bash "$script_dir/../daemons/daily-report/install.sh" "$@"
