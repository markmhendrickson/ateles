# Email Execution Loop — Staged Live Rollout Runbook

**Status:** runbook (2026-06-24) · **Plan:** Task-spine loop (`ent_aff87747b49e338790568af6`) · **Spec:** [archive/task_execution_loop.md](archive/task_execution_loop.md) (archived 2026-09-02; the work model is now [foundation/work_model.md](foundation/work_model.md))

## Purpose

Turn the email-driven execution loop (E1–E6) on safely on the live Apis daemon, one flag at a time.

## Scope

The three global rollout flags, the readiness gate's parking behaviour, and the widening cadence. The loop's
design note is archived; the current work model is `foundation/work_model.md`.

The email-driven execution loop (E1–E6) is built, tested (122), and live-validated in a contained run. This runbook turns it on **safely** on the live Apis daemon. The core risk: the three flags are **global** (every dispatched task is affected, no per-task selector), and the readiness gate can **park real tasks** in `awaiting_input`. So enable additive behavior first, the gating behavior second, and only widen after repeated clean cycles.

All flags live in `~/.config/neotoma/.env` (both Apis and Riparia load it at start; the three transport vars are already staged there). Operator-supervised throughout — the assistant will not flip these or restart the live daemon unattended.

---

## Stage 0 — Pre-flight (all DONE except the daemon actions)

- [x] Env staged: `ATELES_SWARM_EMAIL`, `OPERATOR_EMAIL`, `ATELES_GMAIL_SEND_CMD` in `~/.config/neotoma/.env`.
- [x] Confirmed send command (raw RFC822) + `gws` auth (prod token).
- [x] Gmail `Swarm` label + `to:+swarm` filter (label-only, no archive).
- [ ] Riparia plist installed: `cp execution/daemons/riparia/com.ateles.riparia.plist ~/Library/LaunchAgents/`
- [ ] Two log tails ready: `tail -f ~/Library/Logs/ateles/apis.log` and `~/Library/Logs/ateles/riparia.log`

---

## Stage 1 — Conversations + email only (NO readiness gate)

The additive, no-parking step: a run gets a conversation + kickoff/outcome emails; nothing is gated out.

```sh
# add to ~/.config/neotoma/.env
APIS_RUN_CONVERSATIONS=1
APIS_RUN_EMAIL=1
# (optional) ATELES_NOTIFY_EMAIL=1   # system notifications via email too (read "Notification volume controls" below first)

# start Riparia (inbound) + restart Apis to pick up the env
launchctl bootstrap gui/$(id -u) ~/Library/LaunchAgents/com.ateles.riparia.plist
launchctl kickstart -k gui/$(id -u)/com.ateles.apis
```

**Watch one real task flow through and verify:**
- apis.log: `run conversation <id> opened for task <id>` then a `sent kickoff email` line.
- Inbox: a `[#ent_<task>]` thread arrives (labeled `Swarm`), and an outcome email on completion.
- **Reply to that email** → riparia.log: `routed operator reply … → conversation <id>`.
- Neotoma (MCP `retrieve_related_entities` on the conversation): kickoff + operator-reply (`sender_kind=operator`) + outcome turns, `PART_OF` the task.

**Rollback (any stage):** set the flags back to `0` in `.env`, `launchctl kickstart -k gui/$(id -u)/com.ateles.apis`. To stop Riparia: `launchctl bootout gui/$(id -u)/com.ateles.riparia`.

**Pass criteria:** ≥1 task shows the full conversation+email round-trip with no errors and no unexpected email volume.

---

## Stage 2 — Add the readiness gate (the one that can park tasks)

```sh
# add to ~/.config/neotoma/.env, restart Apis
APIS_READINESS_GATE=1
# optional, if the default 0.75 parks too much real work:
# APIS_READINESS_THRESHOLD=0.6
```

**Watch specifically for false-negatives** — the live risk is real tasks getting parked:
- apis.log: `readiness: task=<id> ready (score/threshold)` for well-specified tasks (they should proceed).
- For under-specified tasks: `parked awaiting_input (readiness=…, missing=…)` + a targeted gap email. Confirm these were *genuinely* under-specified, not good tasks the rubric misjudged.
- If good tasks are being parked: lower `APIS_READINESS_THRESHOLD`, or improve the task fields (`acceptance_criteria`, `constraints`), then re-dispatch (an `awaiting_input` task re-routes when the operator supplies input).

**Pass criteria:** well-specified tasks execute; only genuinely thin tasks park; no surprise stalls in real work.

---

## Stage 3 — Soak

Run several real tasks across a day or two with all three flags on. Monitor: email volume sane, no stalled/blocked pile-ups, Riparia routing replies reliably, no daemon crashes (fail-open should prevent any, but confirm). This is the "passes repeatedly" gate from the `canary_one_at_a_time` decision.

---

## Stage 4 — Widen + retire Telegram

Only after Stage 3 is clean:
- **Persist** the flags (they're already in `.env`; just leave them on).
- **Per-domain graduation:** keep high-blast domains gated. Tune per-agent `execution_policy` (`confidence_threshold`, `blast_radius_default`, `auto_execute_after_n_successful_recurrences`) and the checkpoint `block_until_approve → notify_and_proceed → auto` ladder. Start low-blast (docs/ops), expand as each domain earns trust.
- **Flip `ATELES_NOTIFY_EMAIL=1`** so system notifications go via email (Telegram becomes break-glass).
- **Set `ATELES_NOTIFY_TO`** to a delivery address distinct from the sending identity (`ATELES_SWARM_EMAIL`). When notifications are sent *from* the swarm alias *to* the operator's own address, Gmail files them under **Sent** and they never surface in the inbox as unread — real blockers pile up unseen. Point `ATELES_NOTIFY_TO` at a separate address, or a `+alias` a Gmail filter forces to the inbox. Unset ⇒ defaults to `OPERATOR_EMAIL` (unchanged behaviour).
- **Stand down Cyphorhinus** (Telegram inbound is now Riparia's job): `launchctl bootout gui/$(id -u)/com.ateles.cyphorhinus`.

---

## Safety notes

- **Quiet window for first enable.** With global flags, enabling during a burst means many emails at once. Enable when the dispatch stream is calm, or create one controlled low-blast task and dispatch it right after enabling.
- **Everything is fail-open.** A missing address / gws error / Neotoma blip logs and no-ops; it never crashes dispatch. Worst case of a bad enable is noise + some parked tasks, both reversible.
- **The readiness gate is the only behavior-changing flag.** If in doubt, run Stages 1 and 3 with just conversations+email for a while before adding Stage 2.

---

## Notification volume controls

The notifier limits how much a newly enabled channel can say. These settings
only bound volume; none of them turns a channel on, and with no transport
configured the notifier behaves as before. They apply to every channel (email
and Telegram alike). Before enabling a channel, read the switch-on order below.

### Hourly cap per alert class

Direct sends handed to a transport are counted per hourly window, summed over
every daemon that shares the held-notice queue path. Each class has its own
allowance, so one noisy class cannot use up another's:

| Class | Allowance | Variable (default) |
|---|---|---|
| Red stuck-PR alerts (dedupe key starts `red:`) | own bucket | `ATELES_NOTIFY_HOURLY_CAP` (10) |
| WARN and OPERATOR_DECISION | own bucket | `ATELES_NOTIFY_HOURLY_CAP` (10) |
| Every other BLOCKER (release, merge hold, provider, watchdog, approval-reply) | own bucket | `ATELES_NOTIFY_BLOCKER_HOURLY_CAP` (20) |
| CRITICAL, and payment and consent alerts (handler `monedula`) | own bucket | `ATELES_NOTIFY_CRITICAL_HOURLY_CAP` (30) |

Payment and consent alerts skip the start-from-now baseline and the standard
buckets, and draw on the CRITICAL allowance, so a burst of 30 CRITICAL alerts in
an hour can use it up and drop a payment alert. Past its allowance a send is
dropped: it is neither sent nor queued. A dropped alert that carries a dedupe
key is released: a one-shot key is reported again by the daemon that raised it
on a later pass once the window rolls, and a retryable key stays pending for its
owner, which retries (the provider-usage alerts do this). An alert without a key
is lost. Held notices drained after a silence window are not counted, so the cap
bounds direct sends only.

An invalid, zero or negative value uses the default. There is no unlimited
setting; to loosen a cap, set a larger number.

If the counter file cannot be read, sends in every class except the CRITICAL
one are DROPPED (not held) until the file is fixed, and one error line an hour
says so with the file name. The counter holds only counts: remove it to reset.
The held-notice viewer (`python3 lib/notify/held_view.py`) also prints a
`RECOVERY REQUIRED` line for an unreadable counter or armed-at marker.

### Start from now (baseline)

The first time a notifier is constructed with a working transport it writes an
armed-at marker (`<queue name>-armed-at.json`, beside the held-notice queue).
For `ATELES_NOTIFY_BASELINE_SECONDS` (default 900) after that moment, a keyed
alert whose key is not yet in the dedupe journal is recorded as already
reported and not delivered, so conditions that were already open when the
channel was switched on are not announced. Each one is logged as
`[notify] baseline: key <label> recorded as already reported, not announced`
(a key label, never the message), so it can be told from an old one. A keyed
alert whose owner retries until delivered gets `False` back for a swallowed
alert and keeps retrying quietly until the condition ends; nothing is sent.

What the baseline also swallows: any genuinely new keyed alert raised in those
first 15 minutes, including held-checkpoint notices from the dispatcher (the
checkpoint itself is still listed; only the notice is not sent). CRITICAL alerts
and the payment/consent handler are exempt. Alerts without a dedupe key are not
affected. The marker is per queue path and persists: a second channel enabled
later, or a channel re-enabled after weeks, gets no baseline. To run a fresh
baseline, remove the marker file. If the marker cannot be read or written,
new keyed alerts are held back, not recorded, and one error line an hour names
the file; they are announced once it is repaired. A marker dated later than the
clock (the clock moved back, or a bad value) is not trusted: it is rewritten to
the current time once, with one warning line, and the 15-minute baseline then
runs from that moment, so it can never hold alerts back longer than that.

### Switch-on order

1. Merge and restart the daemons with the channel still OFF. Stuck-PR alerts
   are recorded in the dedupe journal even with no transport, so the conditions
   that are open now are already quiet.
2. Enable the channel (for example `ATELES_NOTIFY_EMAIL=1`) and restart.
3. Expect the 15-minute baseline. To test the channel without the test being
   swallowed, send a message with no dedupe key (an unkeyed test message):

   ```sh
   cd ~/ateles-rc-src
   set -a; source ~/.config/neotoma/.env; set +a
   .venv/bin/python -c "from lib.notify import Notifier, Priority; print(Notifier().send('Ateles channel test, please ignore', Priority.WARN, handler='channel-test'))"
   ```

   It prints `True` and the message arrives on the enabled channel (outside any
   silence window; a WARN sent during one is held for the digest instead). It
   uses one of the 10 an hour in the WARN allowance. A keyed test message raised
   in the first 15 minutes is recorded and not sent, and prints `False`.

### Where to look

All of these are in the daemon logs (for example `~/Library/Logs/ateles/apis.log`),
logger `lib.notify.notifier`:

- `[notify] hourly cap reached for the <class> allowance (N an hour): dropped a
  send (<key label>), not queued ...` logged at the first drop of each class in
  each window, at the moment it happens.
- `[notify] N send attempt(s) dropped by the hourly cap in the previous window
  (not queued); keys: ...` once per window, logged by the first send after the
  window ends (so a quiet hour after a burst prints it with the next send). N
  counts attempts, so a keyed alert retried every pass counts each time; the
  keys list names each distinct key once. Never a message body.
- `[notify] baseline: key ...` as above.
- `[notify] hourly send cap: counter unreadable ...` and
  `[notify] armed-at marker unreadable ...` (or `dated in the future`), at most
  once an hour.

A key label is the key itself for a stuck-PR key (`red:<kind>:<repo>#<n>`), and
for any other key its first segment plus `#` and the first eight hex characters
of its SHA-256 (for example `monedula:#1a2b3c4d`), so logs never carry the
obligation or account ids a key may embed.

Red alerts about stuck pull requests from three sweeps (stalled review,
unactioned revision, approved-and-unmerged) also carry a persisted dedupe key
(`red:<kind>:...`), so restarting a daemon does not repeat them. The key is
cleared only when a complete, successful read shows the condition resolved. In
those three sweeps, a pass that failed a per-PR read, could not read a merge
state or head time, could not read a PR's parent-issue label, could not read a
deferral-comment thread to its last page, met an unreadable update time, or
listed a full page of open PRs (100, so more may follow) neither raises nor
clears alerts for that repository. A repository with 100 or more open PRs
therefore never has its keys cleared by these sweeps until it has fewer.

The missing-lens alert (a review lens that produced no verdict after its
automatic re-runs) is NOT yet persisted. It is remembered only in the daemon's
memory, so it can be announced again after a restart. It carries no dedupe key,
so the start-from-now window does not hold it back either: one that is open when
a channel is switched on can be announced in the first 15 minutes. What bounds
it is the hourly cap (the "other BLOCKER" allowance, 20 an hour). Persisting it
is a follow-up.
