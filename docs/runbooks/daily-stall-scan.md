# Daily stall scan

**Design basis:** [Work model](../foundation/work_model.md) (owned work and
operator approvals), [failure posture](../foundation/failure_posture.md)
(unknown outcomes stay visible).

The coordinator runs `python execution/scripts/daily_stall_scan.py` in its first
heartbeat after 08:00 Europe/Madrid, once per Madrid calendar day. The
coordinator follows up with the `owner=` on each finding line and records that
follow-up in its ordinary task workflow. Every finding, summaries included, has
an `owner=`. For `owner=unknown` the coordinator assigns one. Zero-count lines
only provide scan context. The script does not wake owners or schedule itself.

Configure `NEOTOMA_BASE_URL`, `NEOTOMA_PROD_BASE_URL` and `NEOTOMA_BEARER_TOKEN` in
the coordinator's existing environment. `NEOTOMA_PROD_BASE_URL` names the
production server. The two addresses must be the same, or the scan ends before it
sends the token. The Fly ledger uses `APIS_FLY_LEDGER_FILE` when configured, and
otherwise the runner's default ledger path. Configure
`ATELES_STALL_PROBE_TASK` to a task known to be stalled; if all results are
empty, the scan reads that task directly and refuses to report an unverified
zero. Replace the probe when its stall is resolved.

Neotoma reads go through the shared client in `lib/capabilities`, which never
follows a redirect, so the token reaches only the configured host. The scan reads
every task and every checkpoint record, without a filter, in ID order, 500 at a
time and one request at a time. A filter would hide a record whose value it cannot
match. The server ends a list with a page that is not full; a list more than one
percent shorter than the server's own count, or longer than 100,000 records, ends
the scan.

The scan flags a task in `held` or `awaiting_approval` when an approved checkpoint
names that task or a goal ID on the task record. Goals reached only through a
planning link are not checked yet. `blocked` tasks are not treated as approval
holds.

The scan checks every value it uses on every record, before it sorts, skips or
reports any of them. Owners, priorities and statuses must be text or absent; a goal
or task a record names must be a record ID or absent. Every task needs an ID and an
observation time that is not in the future, every checkpoint record an ID, and every
receipt a known status and a time. The status of a checkpoint that names a held task
or its goal must be one the dispatcher knows. Checkpoints that name no held task may
have another status or none: other work uses the same record type. One value that
does not fit ends the scan, also on a record that would not have been reported. The
line on the error output names the record; correct that record and run the scan
again.

High or urgent open tasks quiet for 48 hours through 7 days get one line each.
Older tasks get one count and oldest ID per owner; unowned tasks get one count
line. Pull requests are not in this report.

The Fly ledger reports `launching` receipts older than six hours and receipts
with `no_changes`, `not_delivered`, `push_failed`, `pr_failed`, `clone_failed`,
`no_time`, or `unknown` outcomes. Recent receipts get one line each; those
older than seven days get one count and oldest key per owner. The owner comes
from an already read task record when available, otherwise it is `ateles dev`. Receipt times are
Unix seconds. The scan takes a fresh time after reading the ledger; receipt
times up to five minutes after that instant have age zero. Later or nonnumeric
times and every unknown status make the result unknown.

Only the priorities `high` and `urgent` count, as stored. A task with another
priority or status, a misspelled one or none is read and checked but not reported.

Every section without findings prints `0, checked N rows`. An entirely empty
report still requires the known stalled task probe. A cap, malformed result,
failed read, missing Fly ledger, or scan lasting more than five minutes exits
nonzero without a partial report.
