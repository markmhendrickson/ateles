# Daily stall scan

**Design basis:** [Work model](../foundation/work_model.md) (owned work and
operator approvals), [failure posture](../foundation/failure_posture.md)
(unknown outcomes stay visible).

The coordinator runs `python execution/scripts/daily_stall_scan.py` in its first
heartbeat after 08:00 Europe/Madrid, once per Madrid calendar day. The
coordinator wakes the `owner=` on each output line and records that wake in its
ordinary task workflow. The script does not wake owners or schedule itself.

Configure `NEOTOMA_BASE_URL`, `NEOTOMA_BEARER_TOKEN` and
`ATELES_STALL_REPOS` (comma-separated `owner/repo` names) in the coordinator's
existing environment. The existing `gh` login must have read access to those
repositories. The Fly ledger uses `APIS_FLY_LEDGER_FILE` when configured, and
otherwise the runner's default ledger path. Configure
`ATELES_STALL_PROBE_TASK` to a task known to be stalled; if all results are
empty, the scan reads that task directly and refuses to report an unverified
zero. Replace the probe when its stall is resolved.

Neotoma queries are server-filtered, sequential, and capped at 500 rows per
query. GitHub lists are capped at four pages. A cap, malformed result, failed
read, or missing Fly ledger exits nonzero; the coordinator treats that as an
unknown scan result and investigates rather than recording an all-clear.
GitHub's PR `updated_at` is an upper bound on the last push, because comments
also update it; this can delay a PR finding. A submitted review resets the
24-hour review clock.
