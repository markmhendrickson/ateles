#!/usr/bin/env bash
# Install the two daily report LaunchAgents for a Europe/Madrid host.
set -euo pipefail

script_dir="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
repo_dir="$(cd "$script_dir/../.." && pwd)"
launch_agents="$HOME/Library/LaunchAgents"
log_dir="$HOME/Library/Logs/ateles"
state_dir="${ATELES_DAILY_REPORT_STATE_DIR:-$HOME/.local/state/ateles/daily-report}"
python_bin="${ATELES_DAILY_REPORT_PYTHON:-$(command -v python3)}"
command_config="${ATELES_DAILY_REPORT_COMMAND:-}"

if [[ -z "$command_config" ]]; then
    echo "ATELES_DAILY_REPORT_COMMAND is required" >&2
    exit 1
fi
if [[ ! -x "$python_bin" ]]; then
    echo "ATELES_DAILY_REPORT_PYTHON must name an executable" >&2
    exit 1
fi
# launchd interprets StartCalendarInterval in the host's local zone. TZ in a
# child process cannot change launchd's scheduler, so refuse another host zone.
if [[ "$(/usr/sbin/systemsetup -gettimezone 2>/dev/null)" != "Time Zone: Europe/Madrid" ]]; then
    echo "Host time zone must be Europe/Madrid for these launchd schedules" >&2
    exit 1
fi
mkdir -p "$launch_agents" "$log_dir" "$state_dir"

for name in trigger delivery-check; do
    label="com.ateles.daily-report-$name"
    template="$repo_dir/deploy/launchd/$label.plist.template"
    destination="$launch_agents/$label.plist"
    if [[ "$name" == "trigger" ]]; then
        script="$script_dir/daily_report_trigger.py"
    else
        script="$script_dir/daily_report_delivery_check.py"
    fi
    rendered="$(mktemp "$launch_agents/.${label}.XXXXXX")"
    if ! TEMPLATE="$template" RENDERED="$rendered" SCRIPT="$script" \
        PYTHON_BIN="$python_bin" STATE_DIR="$state_dir" LOG_DIR="$log_dir" \
        COMMAND_CONFIG="$command_config" python3 - <<'PY'
import os
import plistlib
from pathlib import Path

source = Path(os.environ["TEMPLATE"]).read_bytes()
values = {
    b"{{PYTHON}}": os.environ["PYTHON_BIN"].encode(),
    b"{{SCRIPT}}": os.environ["SCRIPT"].encode(),
    b"{{HOME}}": os.environ["HOME"].encode(),
    b"{{STATE_DIR}}": os.environ["STATE_DIR"].encode(),
    b"{{LOG_DIR}}": os.environ["LOG_DIR"].encode(),
    b"{{COMMAND}}": os.environ["COMMAND_CONFIG"].encode(),
}
import xml.sax.saxutils
for placeholder, value in values.items():
    source = source.replace(placeholder, xml.sax.saxutils.escape(value.decode()).encode())
if b"{{" in source:
    raise SystemExit("unfilled plist placeholder")
plistlib.loads(source)
Path(os.environ["RENDERED"]).write_bytes(source)
PY
    then
        rm -f "$rendered"
        exit 1
    fi
    listing="$(launchctl list)"
    backup=""
    if [[ -f "$destination" ]]; then
        backup="$(mktemp "$launch_agents/.${label}.previous.XXXXXX")"
        cp -p "$destination" "$backup"
    fi
    if awk -v label="$label" '$3 == label {found=1} END {exit !found}' <<<"$listing"; then
        if ! launchctl unload "$destination"; then
            rm -f "$rendered" "$backup"
            echo "Could not unload $label; installed plist unchanged" >&2
            exit 1
        fi
        listing="$(launchctl list)"
        if awk -v label="$label" '$3 == label {found=1} END {exit !found}' <<<"$listing"; then
            rm -f "$rendered" "$backup"
            echo "$label remains registered; installed plist unchanged" >&2
            exit 1
        fi
    fi
    mv "$rendered" "$destination"
    if ! launchctl load "$destination"; then
        if [[ -n "$backup" ]]; then
            mv "$backup" "$destination"
            launchctl load "$destination" || true
        else
            rm -f "$destination"
        fi
        echo "Could not load $label; checked previous configuration" >&2
        exit 1
    fi
    listing="$(launchctl list)"
    if ! awk -v label="$label" '$3 == label {found=1} END {exit !found}' <<<"$listing"; then
        echo "Could not verify launchd loaded $label" >&2
        exit 1
    fi
    rm -f "$backup"
    echo "Loaded $label at $destination"
done
