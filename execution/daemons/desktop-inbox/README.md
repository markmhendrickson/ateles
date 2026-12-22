# Desktop inbox watcher and queue

`watcher.py` inventories only the configured top-level Desktop items. It does not
send files or use a network client. Its SQLite queue stays in
`~/Library/Application Support/ateles/desktop-inbox/` (directory 0700, database
0600). A separate local processor may claim items; use `--paths` only when that
processor needs the path. Logs and ordinary CLI output contain no file names.

Set `DESKTOP_INBOX_ROOTS` to a colon-separated list if the default `~/Desktop`
is insufficient. Run `bash install.sh` to render and install the plist without
loading it. `bash install.sh --load` installs and loads it through the shared
installer. The Platform lead performs installation after merge.

Run `bash install.sh --probe` while present. This performs one read-only
listing. When macOS asks for Desktop Folder access for the launching Python
interpreter, click **OK**. If access was previously denied, open **System
Settings → Privacy & Security → Files and Folders** and enable **Desktop Folder**
for that interpreter, then repeat the probe. Confirm a subsequent scan with
`python3 watcher.py status`: `last_scan` should update and `no_access` should be
zero. The watcher emits one no-access notice until access recovers.

The first scan baselines existing items. To queue them instead, run
`python3 watcher.py scan --include-existing` on a fresh queue. Scans are safe
to repeat; a file becomes claimable only after two equal size/mtime observations
and at least 60 seconds since modification. The command surface is
`queue list`, `queue claim --worker NAME --limit N`, `queue done ID
--result-json FILE`, `queue fail ID --reason TEXT`, `queue requeue ID`, and
`status`. Failed items retry with backoff; stale claims expire after 30 minutes.

Heartbeat age is in `status`. Alerting on stale heartbeats is a follow-up; no
new notification path is installed by this unit.
