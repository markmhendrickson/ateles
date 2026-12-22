#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
DEST="$HOME/Library/LaunchAgents/com.ateles.desktop-inbox.plist"
TEMPLATE="$SCRIPT_DIR/com.ateles.desktop-inbox.plist"

if [ "${1:-}" = "--probe" ]; then
  python3 - <<'PY'
import os
from pathlib import Path
roots = os.environ.get("DESKTOP_INBOX_ROOTS", "~/Desktop").split(":")
for value in roots:
    if not value:
        continue
    try:
        with os.scandir(Path(value).expanduser()) as entries:
            sum(1 for _ in entries)
    except OSError:
        print("No access. In System Settings → Privacy & Security → Files and Folders, allow Desktop Folder for the launching Python interpreter.")
    else:
        print("Read-only listing succeeded. If macOS prompts, click OK to allow Desktop Folder access for the launching Python interpreter.")
print("Confirm with: python3 execution/daemons/desktop-inbox/watcher.py status (last_scan must update after a scan).")
PY
  exit 0
fi
if [ "$#" -gt 1 ] || { [ "$#" -eq 1 ] && [ "$1" != "--load" ]; }; then
  echo "Usage: install.sh [--load|--probe]" >&2
  exit 2
fi

mkdir -p "$HOME/Library/Logs/ateles"
chmod 700 "$HOME/Library/Logs/ateles"
rendered_template="$(mktemp)"
trap 'rm -f "$rendered_template"' EXIT
python3 - "$TEMPLATE" "$rendered_template" <<'PY'
import os
import sys
from pathlib import Path
from xml.sax.saxutils import escape

roots = [str(Path(part).expanduser().absolute()) for part in
         os.environ.get("DESKTOP_INBOX_ROOTS", "~/Desktop").split(":") if part]
if not roots:
    raise SystemExit("DESKTOP_INBOX_ROOTS must contain a root")
template = Path(sys.argv[1]).read_text()
watch = "<key>WatchPaths</key><array>" + "".join(
    f"<string>{escape(root)}</string>" for root in roots) + "</array>"
setting = f"<key>DESKTOP_INBOX_ROOTS</key><string>{escape(':'.join(roots))}</string>"
Path(sys.argv[2]).write_text(template.replace("<!-- WATCH_PATHS -->", watch)
                           .replace("<!-- ROOTS_ENV -->", setting))
PY

source "$SCRIPT_DIR/../_install_plist.sh"
if [ "${1:-}" = "--load" ]; then
  install_rendered_plist "desktop-inbox" "com.ateles.desktop-inbox" "$rendered_template" "$DEST"
  ateles_install_summary "desktop-inbox"
else
  install_rendered_plist "desktop-inbox" "com.ateles.desktop-inbox" "$rendered_template" "$DEST" "install-only"
fi
