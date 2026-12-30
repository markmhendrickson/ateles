# Phoenicurus-Release

## Export release source

From the Ateles repository, export exactly one full commit SHA into a new folder:

```bash
python3 execution/scripts/export_release_source.py <repo_path> <40-character-commit-sha> [--dest-root DIR]
```

The destination is `<dest-root>/<repo-name>-release-<sha-first-8>-<local-YYYYMMDD>/source`.
`--dest-root` defaults to `ATELES_WORK_DIR`, then `~/.ateles-work`. The command
refuses an existing destination and symlink or submodule tree entries, writes
the exact raw blobs (ignoring archive attributes), and verifies file contents
and executable bits against the named commit. Use this single command in place of
compound export-and-delete commands.

Operator-approved release executor for Neotoma. Two halves:

- **`publish.py`** (this directory) — the **deterministic** publish core. Takes an
  already-prepared, operator-**approved** release and ships it: merge RC PR → tag →
  push → `npm publish` → GitHub Release → sandbox deploy → verify → publish draft →
  post-deploy probes → mark published → Telegram confirmation. No LLM. Invoked
  **on demand** after approval, not on a schedule.
- **`prepare.py`** — the prep run, triggered on every merge to Neotoma's main
  (with the Mon–Thu schedule kept as a safety net). Two-phase (like Cotinga):
  Phase 1 is a fast preflight gate (unreleased commits since the last tag ≥
  `PHOENICURUS_MIN_COMMITS`? main CI green? no release already in flight?); if it
  passes, Phase 2 spawns a headless `claude --print` agent that runs the
  `/release` PREPARE phase up to the RC PR, stores the `release_result` as
  `status=pending_approval`, and Telegrams the operator the full notes + RC PR
  link + advisory flags. `prepare.py` exits immediately; the agent sends its own
  Telegram. It NEVER tags, publishes, or deploys.

This split exists because release approval can take hours — a launchd daemon
cannot block in-process that long (unlike Monedula's 120 s payment approval).
Prepare runs and exits; publish fires later when the operator approves.

## Triggering (auto-release)

A merge to Neotoma's `main` prepares a release candidate immediately, instead of
waiting for the next scheduled sweep:

```
merge to main → GitHub `push` webhook → Apis gateway (github_gateway)
  → swarm_dispatch._handle_push_main → prepare.py --on-merge
```

`--on-merge` changes **only** the rate limit — from once per calendar day to once
per `origin/main` commit (state file `.phoenicurus_prepare_last_sha`). Every other
gate is unchanged: `PHOENICURUS_MIN_COMMITS`, main CI green, and the in-flight
`release_result` check all still apply, so a burst of merges cannot stack up
release candidates. The two locks are independent — a merge-triggered run never
consumes the daily lock, so the scheduled Mon–Thu run still fires as a safety net
if the webhook path is down.

**The approval gate is unchanged.** This only removes the schedule lag before the
operator is asked; publishing still requires `approve <version>`.

Tag pushes are deliberately ignored by the gateway — publishing a release pushes
a tag, which would otherwise re-trigger prepare in a loop.

## State model (`release_result` entity)

The release moves through `status` values on a single `release_result` entity
(identity = `version`, so transitions coalesce):

```
prepared → pending_approval → approved → publishing → published
                                       ↘ failed (with reason)
```

`publish.py` refuses to act unless `status == approved` (override with `--force`).

A `pending_approval` record carries the candidate head in `rc_head_sha`, which
must be a declared string field on the `release_result` schema (1.2 or later).
`store_release_result.py` reads it back and exits non-zero if it is missing or
differs, so no approval is requested for a candidate that was not recorded.

## publish.py

```bash
# Publish a specific approved release (normal path, invoked by Ateles on approval)
python3 publish.py --version v0.16.0

# Plan only — no irreversible actions (safe to run anytime)
python3 publish.py --version v0.16.0 --dry-run

# By entity id
python3 publish.py --entity-id ent_xxx

# Publish even if status != approved (manual override)
python3 publish.py --version v0.16.0 --force

# Resume from a specific step after a manual fix (e.g. after resolving a
# merge_rc_pr/insufficient_permissions failure — see Troubleshooting below)
python3 publish.py --version v0.16.0 --resume-from=tag_and_push
```

`--resume-from` skips every step before the named one (`preflight`,
`merge_rc_pr`, `tag_and_push`, `npm_publish`, `github_release`,
`deploy_sandbox`, `publish_github_release_draft`, `post_release`) — useful
when an earlier step already completed (e.g. the RC PR was merged manually)
and re-running it would be redundant or unsafe.

### Safety properties

- **Approval gate**: won't publish unless the `release_result` is `approved`
  (or `--force`).
- **Clean-tree guard**: refuses to publish if the Neotoma working tree has
  uncommitted non-release files.
- **No-clobber**: aborts if the git tag already exists.
- **`preflight/version-match`**: after the RC PR is merged and before tagging,
  confirms the checked-out `package.json` version matches the target release
  version — hard-refuses (no continue-anyway path) if the version-bump commit
  is missing from the merge. See Troubleshooting for the exact failure/fix.
- **Detached-HEAD checkout**: `merge_rc_pr` checks out `origin/main` via
  `git fetch` + `git checkout --detach FETCH_HEAD` instead of `git checkout
  main`, so it is safe to run even when the operator's primary checkout
  already has `main` checked out in another worktree.
- **No redundant push**: since the RC PR is always merged server-side via
  `gh pr merge`, `tag_and_push` no longer runs a follow-up `git push origin
  main` — only the release tag is pushed.
- **npm publish runs in CI** (neotoma#2015): the tag push fires
  `.github/workflows/npm-publish.yml`, which builds on a pinned Node 20 and
  publishes with **provenance** (a signed attestation binding the tarball to the
  commit — not obtainable from a local publish). `publish.py` then polls the
  registry until the version appears.
  - **Bounded, loud wait**: moving the publish off-box turns a synchronous
    failure into an asynchronous one, so the poll has a hard timeout
    (`PHOENICURUS_NPM_PUBLISH_WAIT_S`, default 900s) that **fails the release**
    with a Telegram alert rather than falling through to `github_release` with
    nothing on npm.
  - **Local fallback**: set `PHOENICURUS_NPM_PUBLISH_MODE=local` to publish from
    this host instead (keeps the old `npm whoami` preflight + registry verify).
- **Registry verify**: confirms `npm view neotoma version` matches after publish.
- **Sandbox verify**: confirms `version` + `mode: sandbox` on the live host
  before publishing the GitHub Release draft.

## Configuration (env, from `~/.config/neotoma/.env`)

| Var | Purpose |
|-----|---------|
| `NPM_TOKEN` | npm granular automation token. Only needed for `PHOENICURUS_NPM_PUBLISH_MODE=local`; the default CI path uses the `NPM_TOKEN` **repo secret** instead. |
| `PHOENICURUS_NPM_PUBLISH_MODE` | `ci` (default — await the Actions publish) or `local` (publish from this host). |
| `PHOENICURUS_NPM_PUBLISH_WAIT_S` | How long to wait for CI to land the version (default 900). Timeout fails the release loudly. |
| `NEOTOMA_BEARER_TOKEN` | Neotoma API auth (omitted automatically on loopback). |
| `NEOTOMA_BASE_URL` | Neotoma API base (default `http://localhost:3180`). |
| `NEOTOMA_REPO_ROOT` | Neotoma source checkout to release from (default `~/repos/neotoma`). |
| `NEOTOMA_SANDBOX_URL` | Sandbox host to verify (default `https://neotoma-sandbox.fly.dev`). |
| `TELEGRAM_BOT_TOKEN` / `TELEGRAM_CHAT_ID` | Telegram push (via shared `send.mjs`). |
| `TELEGRAM_TOPIC_PHOENICURUS` | Optional Telegram topic/thread id for release messages. |
| `OPERATOR_EMAIL` | Where release RC notifications are emailed (in addition to Telegram). Unset → email is skipped, Telegram only. |
| `ATELES_SWARM_EMAIL` | Required swarm `From:` address for release email; it must differ from `OPERATOR_EMAIL`. |
| `ATELES_SWARM_GWS_CONFIG_DIR` | Required existing gws configuration directory signed in to the separate swarm mailbox. |

## Notification channels

A prepared release candidate is sent to the operator on **both Telegram and
email**. The spawned prepare agent (step 11–12 of its prompt) posts the full
rendered notes + RC PR link + `approve/skip` instruction to Telegram, and emails
the same via `gws gmail +send` (subject `🚀 Release <TAG> ready to approve`) using
the separate swarm mailbox. Release email requires all three values:
`OPERATOR_EMAIL`, `ATELES_SWARM_EMAIL`, and `ATELES_SWARM_GWS_CONFIG_DIR`.
It never falls back to the ambient gws configuration or the operator mailbox.
If any value is missing or invalid, or sending fails, email is skipped and
Telegram stays available. Configure the separate swarm mailbox to restore email.

## Approval routing — two channels

A prepared release can be approved on **either channel**:

**Telegram** — the operator replies `approve <version>`; Ateles flips the
`release_result` to `approved` and runs `python3 publish.py --version <version>`.
See the Ateles SOUL.md "Release approval" section.

**Email reply** — the operator replies `approve <version>` to the RC email. The
routing mirrors the swarm PR-approve flow:

```
reply "approve <version>" to the RC email
  → Turdus (Gmail poll) verifies: sender == operator, subject has "ready to
    approve", body has `release-approve: <version>` token AND unquoted
    `approve <that exact version>`
  → POST /approve-release (Apis, loopback + X-Approve-Secret)
  → swarm_dispatch._handle_release_approve
  → publish.py --version <version> --from-email-approval
     (flips pending_approval → approved, refusing any other state, then ships)
```

Safety properties (match the PR-approve flow + one extra):
- **Operator-sender check** — only replies from `OPERATOR_EMAIL` count.
- **Loopback + shared secret** — `/approve-release` is 127.0.0.1-only and
  requires `APIS_APPROVE_EMAIL_SECRET`; unset → 503, wrong → 401. An email alone
  can't drive a publish without the secret on both daemons.
- **Unquoted-text guard** — the word `approve` must be the operator's own text,
  not the quoted `Reply approve …` from the original email.
- **Exact-version match** (operator ruling 2026-07-27) — the reply must name
  *this* release's version, so a stale `approve` from an old release thread can
  never trigger the wrong publish.
- **State gate** — `--from-email-approval` publishes only from
  `pending_approval`; a duplicate or stale reply on an already-published version
  is refused.

Config: set `APIS_APPROVE_EMAIL_SECRET` (shared, Turdus + Apis) and
`APIS_APPROVE_RELEASE_URL` (default `http://127.0.0.1:8742/approve-release`).

### Publishing on the operator's GitHub review (off by default)

`ATELES_PUBLISH_ON_OPERATOR_REVIEW` lets the operator's approving review on a
release pull request (head branch `release/<version>` in
`PHOENICURUS_RELEASE_REPO`) publish that release. Only the exact value `1`
turns it on; unset or any other value leaves Apis exactly as it is without the
flag. The flag governs the dispatcher's routes only: what Apis does with a
review, comment or email approval on a release pull request. It changes nothing
in publish.py's own command line.

It is **off by default**, and it is set nowhere in this repository (no plist,
env file or workflow). It is enabled only after a separate prerequisite change
has been verified in place. Until then, a release needs the operator's go
relayed to the session running it.

When it is on, Apis (`execution/daemons/apis/release_review_approval.py`):

- never sends a release pull request review to the merge path; the comment and
  email approval commands are refused for a release pull request too, and the
  email release approval (`/approve-release`, the `release_approve` trigger)
  starts no publish at all: it sends the refusal notice below instead;
- publishes only when every condition holds, each read live at decision time:
  the review is the operator's (not a bot), is APPROVED on the current head, and
  its own comment box is empty (whitespace counts as empty); and the approval
  is bare. No word, time or edit is compared: the publish refuses if the
  operator login has, at any time before or after the approval, (a) any
  conversation comment on the pull request, (b) any inline review comment,
  including one that belongs to the approving review itself, or (c) any
  review, of any state or age, that is not APPROVED with an empty body. An
  earlier empty approval is allowed. Comments and reviews by the swarm App,
  bots and other logins are ignored. Every list is read to its last page or
  the publish refuses, and a row whose author, id or state cannot be read
  refuses. The pull request is
  open, based on the release branch, from the same repository and not behind it;
  exactly one `release_result` matches the version and pull request URL, with
  status `pending_approval` and `rc_head_sha` equal to the head; the panel gate
  of `execution/scripts/approve_pr_as_app.py` passes on the head; and the swarm
  App's approval review is on the head;
- then runs `publish.py --version <v> --entity-id <id> --from-github-review
  <review id> --approved-head <sha>` once, under a per-version lock. The panel
  gate is slow, so it runs after a first pass over the other conditions; then,
  under the lock and immediately before the start, every other condition is
  read again (the review by id, every review and comment, the App approval,
  the pull request state, head, base and behind count, and the release record)
  and must give the same result, so a withdrawal made while the gate ran stops
  the publish. `--from-github-review` requires `--approved-head`, moves
  `pending_approval` to `approved` only from `pending_approval`, and never
  combines with `--force`. publish.py refuses unless the record's
  `rc_head_sha` equals the approved head, merges with `--match-head-commit`
  pinned to it, and, after the merge and before any tag or publish step,
  checks that the tree it will tag equals the approved head's tree; a
  different tree (the base branch moved) stops the run and publishes nothing
  (see "Tree check stopped a publish after the merge" below). Anything the
  operator posts after publish.py has started is not re-read: from then on
  only stopping publish.py itself halts the release;
- starts publish.py in its own session (`start_new_session=True`), as the email
  approval path also does, so a restart of Apis does not stop a publish
  mid-step;
- holds every dispatcher merge of a release pull request (`_merge_pr`, whichever
  caller asks, auto-merge included); the head branch is read live and an
  unreadable pull request is held too;
- runs the panel gate as its own process (`approve_pr_as_app.py --json`, a dry
  run that prints one JSON result), so its report never mixes with Apis's
  output.

Any condition that fails or cannot be read starts no publish. Apis logs the
reason, sends a notice, and posts one pull request comment as the App. Every
refusal, every closed entrance (comment, email and email release approval) and
every unexpected error raised before a publish start uses the same notice:

> No new publish was started: <reason>. This notice does not say whether a
> release of this version is already under way or done; check the release log
> and the package registry. To release, give your go to the session running the
> release.

`<reason>` is a short factual phrase, for example "the pull request head is
behind main" or "another approval of v1.2.3 is already being handled". A
review or comment from the operator login other than a bare approval, or a
dismissed review, gives the reason "the pull request carries a review or
comment from the operator login other than a bare approval, or a dismissed
review". The notice never says whether anything was released and never asks
for another approval. An unexpected error before a start also raises a red
alert carrying the same notice. An error raised after a publish start never
uses this notice: it raises the publish-outcome alert, which says the publish
may be partly done.
The dispatcher forgets which versions it started when it restarts; the
release record's status is then the guard. Apis reads
reviews, conversation comments and inline review comments only; it does not
read commit comments, reactions, labels, title or description edits, or the
draft state. The release records are read through Apis's own Neotoma client;
publish.py is never imported inside Apis, only started as its own process.
A failed
or timed-out publish raises a red alert through the
dispatcher's alert path.

Turdus also keeps a local consumed-reply state file, `.turdus_state.json`, and
an `.initialized` marker beside it. An unreadable or malformed state, or a
missing state after initialization, holds all email approval routing and sends
one Telegram blocker notice. Restore both files only from a backup taken after
the most recent approval reply Turdus consumed within the three-day reply
window. The backup must retain consumed IDs and pending approval routes. If
that timing cannot be confirmed, leave Turdus held or approve through Telegram;
wait until the three-day reply window has passed before restoring or resetting
state. To reset after that window, stop Turdus, move both files aside, then
start Turdus again. Deleting or resetting sooner can replay consumed approvals.
The first clean poll recreates the state and marker. A fresh installation with
neither file starts with empty state.
If both files are lost before the first successful write, that loss cannot be
distinguished from first use.

An `approval_route_pending` entry means Turdus saved a reply before attempting
the Apis POST, but cannot prove its final routing outcome. It will not replay
that email approval. Resolve the target through Telegram, then clear the entry
only after checking the current PR or release state; leave other state fields
and consumed IDs intact.

## Troubleshooting

### Worked example: missing version-bump commit (the v0.18.8 incident)

During the v0.18.8 release, the RC PR merged without the `chore(release): bump
version to v0.18.8 + supplement` commit. Without the `preflight/version-match`
guard, `publish.py` would have tagged and published the *previous* version's
code as `v0.18.8`. This was caught manually and required reverting main to
v0.18.7 to re-run the pipeline cleanly (neotoma#1920).

With the guard in place, the operator now sees this instead:

```
Preflight FAILED: package.json version (0.18.7) does not match target release version (0.18.8).
This means the version-bump commit is missing from the merged RC PR — publishing now would tag/publish the WRONG version (this is the exact defect that caused the v0.18.8 incident).
Fix: verify the RC PR included a `chore(release): bump version to v0.18.8` commit. If missing, run `npm version 0.18.8 --no-git-tag-version`, commit as `chore(release): bump version to v0.18.8 + supplement`, push, and re-merge before re-running publish.py.
```

**Fix steps:**
1. Confirm the RC PR is missing the bump commit (`git log release/v0.18.8`).
2. On the RC branch: `npm version 0.18.8 --no-git-tag-version`.
3. Commit as `chore(release): bump version to v0.18.8 + supplement` (matching
   precedent commit `01344fec9`).
4. Push, re-merge the RC PR, and re-run `python3 publish.py --version v0.18.8`.

### `merge_rc_pr/insufficient_permissions`

If the `gh` account running `publish.py` lacks merge rights on the RC PR, the
pipeline fails loud with a distinct, named failure class instead of a generic
error:

```
merge_rc_pr FAILED: the gh account running this command does not have permission to merge pull request 9 on owner/repo (GitHub returned: "does not have the correct permissions to execute MergePullRequest").
This is an operator action, not a retryable pipeline error.
Fix: have an operator with merge rights run `gh pr merge 9 --merge` (or merge via the GitHub UI), then re-run: python publish.py --resume-from=tag_and_push --version=v0.18.8
```

This does not retry automatically and does not fall through to `tag_and_push`
against an unmerged PR.

**Known limitation**: `ateles-agent` cannot merge PRs today, so
`merge_rc_pr/insufficient_permissions` is expected/normal until
[ateles#202](https://github.com/markmhendrickson/ateles/issues/202) lands
standing merge-rights/approval-routing changes — it is not a regression.

### Tree check stopped a publish after the merge

On the GitHub-review path, publish.py checks the tree only after merging the
release pull request, because the tree to tag exists only then. When the check
refuses, the merge has already landed on main, but nothing was tagged, pushed
as a tag or published to the registry, and the `release_result` is marked
`failed`. The notice and publish.py's message both say so.

What to do:
1. Read what main carries beyond the approved head:
   `git log <approved head>..origin/main` and
   `git diff <approved head> origin/main`.
2. Do not re-run publish.py with `--from-github-review` (the record is no
   longer `pending_approval`, so it refuses) and do not tag main by hand.
3. Let the next prepare run cut a fresh release candidate from the current
   main, or start one, so the extra changes get their own review; then approve
   that new release pull request as usual.

## Install

`publish.py` is invoked on demand, so it does **not** need a scheduled launchd
agent. `install.sh` only verifies prerequisites (node, npm, gh, flyctl, the env
vars) and prints the invocation Ateles should use. Run it once to validate the
environment:

```bash
bash install.sh
```

## Logs

`~/Library/Logs/ateles/phoenicurus-release.log`
