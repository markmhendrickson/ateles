#!/usr/bin/env bash
# Install the two daily report LaunchAgents for a Europe/Madrid host.
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
repo_dir="$(cd "$SCRIPT_DIR/../../.." && pwd)"
launch_agents="$HOME/Library/LaunchAgents"
log_dir="$HOME/Library/Logs/ateles"
state_dir="${ATELES_DAILY_REPORT_STATE_DIR:-$HOME/.local/state/ateles/daily-report}"
python_bin="${ATELES_DAILY_REPORT_PYTHON:-$(command -v python3)}"
command_config="${ATELES_DAILY_REPORT_COMMAND:-}"
localtime_path=/etc/localtime

# Only an explicit test invocation can replace the host's zone link.
if [[ $# -eq 2 && "$1" == --test-localtime ]]; then
    localtime_path="$2"
elif [[ $# -ne 0 ]]; then
    echo "Unknown installer arguments" >&2
    exit 1
fi

if [[ -z "$command_config" ]]; then
    echo "ATELES_DAILY_REPORT_COMMAND is required" >&2
    exit 1
fi
if [[ ! -x "$python_bin" ]]; then
    echo "ATELES_DAILY_REPORT_PYTHON must name an executable" >&2
    exit 1
fi
# launchd schedules in the host zone; a child's TZ cannot change them.
zone_target="$(readlink "$localtime_path" 2>/dev/null)" || zone_target=""
if [[ -r "$localtime_path" && "$zone_target" == */zoneinfo/* ]]; then
    host_zone="${zone_target##*/zoneinfo/}"
else
    host_zone="unreadable ($localtime_path: ${zone_target:-no zoneinfo link})"
fi
if [[ "$host_zone" != Europe/Madrid ]]; then
    echo "Host time zone must be Europe/Madrid; found: $host_zone" >&2
    exit 1
fi

source "$SCRIPT_DIR/../_install_plist.sh"
scratch_dir="$(mktemp -d)"
trap 'rm -rf "$scratch_dir"' EXIT

# Fill application values as XML text, then ask the shared renderer to validate
# both complete jobs before either job is changed.
for name in trigger delivery-check; do
    label="com.ateles.daily-report-$name"
    template="$repo_dir/deploy/launchd/$label.plist.template"
    if [[ "$name" == trigger ]]; then
        script="$repo_dir/execution/scripts/daily_report_trigger.py"
    else
        script="$repo_dir/execution/scripts/daily_report_delivery_check.py"
    fi
    TEMPLATE="$template" RENDERED="$scratch_dir/$name.template" SCRIPT="$script" \
        PYTHON_BIN="$python_bin" STATE_DIR="$state_dir" LOG_DIR="$log_dir" \
        COMMAND_CONFIG="$command_config" python3 - <<'PY'
import os
from pathlib import Path
from xml.sax.saxutils import escape

source = Path(os.environ["TEMPLATE"]).read_text()
values = {
    "{{PYTHON}}": os.environ["PYTHON_BIN"],
    "{{SCRIPT}}": os.environ["SCRIPT"],
    "{{HOME}}": os.environ["HOME"],
    "{{STATE_DIR}}": os.environ["STATE_DIR"],
    "{{LOG_DIR}}": os.environ["LOG_DIR"],
    "{{COMMAND}}": os.environ["COMMAND_CONFIG"],
}
for placeholder, value in values.items():
    source = source.replace(placeholder, escape(value))
if "{{" in source:
    raise SystemExit("unfilled plist placeholder")
Path(os.environ["RENDERED"]).write_text(source)
PY
    python3 "$(_ateles_plist_renderer)" "$scratch_dir/$name.template" "$scratch_dir/$name.validated" \
        || { echo "Refused $name template; neither job was changed" >&2; exit 1; }
done

mkdir -p "$log_dir" "$state_dir"
for name in trigger delivery-check; do
    label="com.ateles.daily-report-$name"
    install_rendered_plist "$name" "$label" "$scratch_dir/$name.template" "$launch_agents/$label.plist"
    ateles_install_summary "$name"
done
