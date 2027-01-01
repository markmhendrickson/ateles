# Neotoma alert inbox

`lib.notify.neotoma_sink` records `Notifier.send` alerts as open `escalation`
entities tagged `notify` when `ATELES_NOTIFY_NEOTOMA_SINK=on`. The mode defaults
to `shadow`, which only writes local preview JSONL.

The read-only command lets the reports session inspect informing alerts with
`python -m execution.scripts.alert_inbox list`. For continuous output it can
run `python -m execution.scripts.alert_inbox watch --interval 120`; printed IDs
are retained in a private file under the configured notify sink directory. A
`list` or `watch` without `--min-level` defaults to `warn`, excluding `info`
alerts. The `list` counts line names the effective filter and counts only
matching alerts; use `--min-level info` to include info alerts. Watch intervals
must be finite positive seconds. A `DECISION` line (`operator_decision`) calls
for the reader session to file a `decision_request` at the decisions desk.
`WARN`, `BLOCKER`, and `CRITICAL`
lines are classifications for reports-session triage. The reader does not
file a decision request itself.
It makes only the Neotoma query request; `watch` writes only its local seen-state
file. A stored alert or printed line does not prove a person saw it.

The reader uses the sink's `NEOTOMA_BASE_URL` and `NEOTOMA_BEARER_TOKEN` pair.
It requests the open inbox in one bounded query of at most 500 records. It
accepts only `entities` and `total` response keys, with `total` equal to the
returned count; any extra key or incomplete result is refused. It validates
every row, outer snapshot and nested snapshot type, each record ID
(`ent_` followed by 24 lowercase hexadecimal characters), status, tags, and
exactly one recognised level tag on both notify and other rows before printing
any line from the page. Titles and daemon names are scrubbed and printed on one line.
Watch refuses a malformed page without printing its alerts, reports each distinct
malformed cause once to stderr, and polls again at the next interval. Other
failures report a safe reason for an incomplete query, unreadable seen-state
file or unavailable connection without printing raw exception text. If
seen-state persistence fails,
watch reports a fixed reason; the alert line has already printed and may print
again on the next poll. The alert is not lost when saving its ID fails.
