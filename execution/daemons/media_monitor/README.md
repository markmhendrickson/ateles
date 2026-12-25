# Media monitor v1

An uninstalled launchd template runs one scan every five minutes. It reads the local Photos SQLite database read only and reads image originals only after the later of creation and import time plus at least 60 minutes. Hidden and Recently Deleted flags are checked at discovery and before analysis. Video is recorded without analysis. Apple Vision and SensitiveContentAnalysis run on this Mac; when safety analysis is unavailable or uncertain, the item stays private.

The local ledger is created under `~/Library/Application Support/ateles/media_monitor/` with directory mode 0700 and file mode 0600. It holds asset identifiers, status, timestamps, GPS, classifier labels and OCR text. Only decision card text with extracted fields leaves the Mac for Neotoma. No image, thumbnail, or original file path is sent. No city form is submitted.

The Platform lead must render and install the plist after review. Direct database access may require macOS **Full Disk Access** and **Removable Volumes** for the launchd Python. The access choice between that path and Limited Photos plus a Desk album remains open; this code does not grant either. A denied read produces one operator action card and stops. Do not work around a privacy prompt. SensitiveContentAnalysis also depends on its macOS policy and entitlement; when unavailable, the safety gate marks images private.

Open questions: whether any cloud vision model may see an item after the delay (v1: no); whether Apple Vision finds graffiti well enough without a downloaded model; and whether/how video should be analysed. Any 6–25 GB model download needs a separate operator decision.
