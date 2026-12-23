# Neotoma alert inbox

`lib.notify.neotoma_sink` records `Notifier.send` alerts as open `escalation`
entities tagged `notify` when `ATELES_NOTIFY_NEOTOMA_SINK=on`. The mode still
defaults to `shadow`, which only writes local preview JSONL. The minimum level
comes from `ATELES_NOTIFY_NEOTOMA_SINK_MIN_LEVEL` on every call; it defaults
to `warn`. Levels below the minimum, including `info` by default, are neither
stored nor spooled. An unknown minimum falls back to `warn`.

The reports session reads informing alerts with
`python -m execution.scripts.alert_inbox list`. For continuous output it can
run `python -m execution.scripts.alert_inbox watch --interval 120`; printed IDs
are retained in a private file under `~/.ateles-work/notify-sink/`. A `DECISION`
line (`operator_decision`) calls for the reader session to file a
`decision_request` at the decisions desk. `WARN`, `BLOCKER`, and `CRITICAL`
lines are classifications for reports-session triage. The reader does not
file a decision request itself.

After handling an alert, use
`python -m execution.scripts.alert_inbox ack ent_... --note 'reviewed'`.
Acknowledgement resolves only a notify-tagged escalation, adds
`resolution:acknowledged`, and reads the record back. A stored alert or printed
line is not proof a person saw it. This path sends nothing to a person: no
email, push, or chat.

The reader uses the sink's `NEOTOMA_BASE_URL` and `NEOTOMA_BEARER_TOKEN` pair.
It reads pages sequentially and fails visibly if the inbox is incomplete.
