# Content calendar feed: where it runs and what it needs

**Design basis:** `docs/foundation/principles.md#7-unknown-stays-distinct-from-a-conclusion`
(a source read that is failed or partial is *unknown*, served as a 503, never as
an empty or short calendar that looks complete);
`docs/foundation/principles.md#5-fail-closed-on-the-field-that-carries-the-safety-meaning`
(an unknown, malformed or revoked access token gets nothing; a missing
credential or unwritable store refuses to serve); and
`docs/foundation/principles.md#6-extend-the-mechanism-that-already-generalizes-do-not-build-a-parallel-one`
(the hosting follows the existing small-Fly-app pattern of the task dashboard,
and deploy facts live in a `deployment_configuration` entity, as for every
other hosted instance).

## Scope and status

This is a design only. Nothing is deployed, no Fly app, volume, DNS record or
credential exists for it, and no subscription link has been issued. The
operator approved hosting the feed; this note says how, and what must be put to
the operator before the build may create anything. The follow-up build is filed
separately once this design is accepted.

The feed is an existing offline package (standard-library Python, tested
locally) that answers `GET /calendar/<token>.ics`, where `<token>` is 64
lowercase hex characters (256 bits). It builds the calendar from two sources —
the content schedule (Neotoma `content_schedule_item` records) and Typefully
drafts — and keeps two private files: `tokens.json` (hashes of issued access
tokens) and `history.json` (feed history), both written under file locks. Its
HTTP handler is framework-neutral.

Two facts about the package drive this design:

1. **Its source readers expect an HTTPS base URL serving two paged JSON
   endpoints, each with an explicit completeness field.** Neither Neotoma nor
   Typefully serves that shape, so something must adapt them (section 2).
2. **The access token is in the URL path.** Anything that records request
   paths — app logs, a proxy log, an analytics or error-reporting tool, a
   public repository, page or issue — records a working credential.

## 1. Host

| Option | What it needs | Verdict |
| --- | --- | --- |
| **A small dedicated Fly app**, one machine, one volume, scale-to-zero | A new Fly app (a new deploy target); one small volume for `tokens.json` and `history.json`; the source credentials as Fly secrets; a per-instance Fly config naming no app; a `deployment_configuration` entity | **Recommended.** It is the existing hosting pattern here (the task dashboard runs the same way), it gives private writable storage, it is separate from the Neotoma product instance, it is always on from the subscriber's point of view (a stopped machine auto-starts on request), and idle it costs close to nothing. |
| A route inside an existing app | An existing app that already has private writable storage **and** does not log request paths **and** can expose an unauthenticated route | **Rejected.** No such app exists. The task dashboard has no volume and sits behind Google sign-in, which a calendar client cannot pass; opening an unauthenticated route on it would widen a surface that guards the whole task graph. The Neotoma instance is the product and must not carry swarm-side content features or their path-borne tokens. |
| The operator's own machine | An always-on, publicly reachable HTTPS listener on a personal computer | **Rejected.** A calendar subscription is polled by the client's servers on their schedule, at any hour; a laptop that sleeps or is offline returns nothing, and exposing it publicly is a larger risk than the feed is worth. |

**Shape of the Fly app (for the build).**

- One machine only. A Fly volume attaches to one machine, and the file locks
  only serialize writers on one host, so the config pins a single machine
  (`min_machines_running = 0`, no horizontal scale). Two machines would split
  the token store.
- `auto_stop_machines = "stop"`, `auto_start_machines = true`. A cold start
  adds a few seconds to a poll that calendar clients make hours apart.
- `force_https = true`, so plain HTTP only redirects. A redirect does not
  protect a token already sent over plain HTTP, so every issued URL is written
  `https://`, and the issuing command refuses to print any other scheme.
- Smallest shared VM. The work per request is two bounded reads and one
  render.
- A per-instance config file (for example `apps/content-calendar-feed/fly.content-calendar-feed.toml`)
  with the same header as `apps/task-dashboard/fly.dashboard.toml`: no app
  name, hostname or region in the public repo; those come from the
  `deployment_configuration` entity.
- The app's own default Fly hostname is enough. A custom domain is not needed
  and would be a new DNS record (see section 3).

**Routes the build serves, and nothing else.**

| Route | Auth | Returns |
| --- | --- | --- |
| `GET /calendar/<64 hex>.ics` | the token | 200 calendar, 404 unknown/revoked/malformed token, 503 source unknown |
| `GET /healthz` | none | liveness, the build's `git_sha`, `storage_writable`, `sources_configured` (booleans only, no schedule data) |
| anything else | — | 404 |

**No path logging.** The handler and server must not log the request path,
query string or full URL at any level, including in exception traces (the build
wraps the handler so an exception logs its type and a fixed route label, never
the path). Where a request needs identifying in a log, use a short prefix of the
token's stored *hash*, never the token. The app attaches no log shipper,
analytics, error-reporting SDK or CDN. Whether Fly's edge proxy retains request
paths anywhere readable is **not established by this note**; the build checks
Fly's documentation and the app's own log stream (section 5, check 5) and
reports what it found. If Fly does retain paths in a place others can read, the
build stops and puts it to the operator before any link is issued.

## 2. The adapter

**Where it runs: in the same process as the feed, on the same machine.** No
second app, no second public endpoint. The recommended form replaces the
package's two HTTP readers with in-process readers that return exactly the
result the HTTP readers return today (the items plus the explicit
completeness value they read from each page), so the feed's renderer and its tests are unchanged and only
the reader layer is swapped. If keeping the HTTP readers unchanged is preferred,
the same adapter code may instead be served on `127.0.0.1` inside the machine,
and the readers point at that loopback base URL; it is never bound to the public
listener. Either way the adapter is one module with one contract.

**What it reads.**

- **Neotoma:** `content_schedule_item` records only, through the narrow
  read-only identity in section 3, using the existing paginated retrieve. It
  reads no other entity type and writes nothing.
- **Typefully:** the drafts list (scheduled and draft items) through the
  Typefully API with the key in section 3. Read only; no create, schedule or
  publish call is present in the code.

**How it is bounded.**

- Fixed page size and a maximum page count per source (the build sets both
  from the current volume, with headroom). Hitting the page cap is
  *incomplete*, not "done".
- A per-request timeout per HTTP call and a total wall-clock deadline for the
  whole feed request, below the calendar client's own timeout.
- A maximum item count; exceeding it is incomplete.
- A date window (for example from 30 days back to 180 days ahead) applied in
  the query where the source supports it, else after reading.
- At most one source read in flight at a time per machine; a request arriving
  while one is running waits for it rather than starting a second.

**Completeness, and why failure is a 503.** A source read is `complete` only
on positive evidence that the list ended:

- Neotoma: the number of rows collected equals the reported total, or the last
  page reports `has_more: false`. A missing or non-numeric total *and* a
  missing `has_more` is incomplete.
- Typefully: the last page carries the provider's explicit end-of-list marker
  (an absent or null next cursor, per the provider's documented pagination).
  The build confirms the field name against Typefully's documentation; if the
  response has no explicit end marker, every read is incomplete and the feed
  cannot ship until that is resolved.

Any of these makes the source *unknown*, and the feed answers
`503 Service Unavailable` with `Retry-After` and an empty body: a timeout, a
connection error, any non-2xx, a body that does not parse, a page missing the
completeness field, a page cap or item cap reached, a duplicate or missing page
cursor, or a record that fails validation. A failed read is never coerced to
"zero items". A calendar client that gets a 503 keeps its previous copy, which
is the right behaviour: the subscriber sees slightly stale events rather than a
calendar that silently lost them. There is no fallback to a cached "last good"
feed in the first build; if one is wanted later, it must carry its age and be a
separate decision.

The token check runs **before** any source read, so an unknown token causes no
read and leaks no timing about the sources.

## 3. Credentials and decisions for the operator

Every credential below is held only as a Fly secret on this app, presented
from the environment, never written to the volume, the repo, a log or a PR.
None is created by the design task or by the build without the operator's
decision where marked.

| Credential / grant | Used for | Issued by | Decision |
| --- | --- | --- | --- |
| **Neotoma read identity**, scoped to reading `content_schedule_item` | adapter's Neotoma read | Neotoma side, through the narrow signed-read approach already under design, or an existing read-only identity if one already covers this entity type | **Operator decision: new grant and new audience** (a new identity reading the record from a cloud host). Never the operator's full bearer token; the build refuses to start if it is given a token whose scope it cannot confirm as read-only. |
| **Typefully API key** | adapter's Typefully read | Typefully (provider-issued); **minted by the operator**. After minting, storing it as a Fly secret and presenting it is the swarm's. | **Operator decision: new provider key on a new host.** Prefer a key dedicated to this app so it can be revoked alone; use a read-only scope if Typefully offers one. |
| **Fly app and its deploy token** (app-scoped) | creating and deploying the app | Fly organisation owner | **Operator decision: new deploy target and new identity.** Creating the app and volume is the build's first effect and waits on this. |
| **Subscriber access tokens** (the 64-hex link secrets) | subscribers' calendar clients | minted by the feed's own issuing command (swarm-issued, swarm-consumed) | **Operator decision: the audience.** Who receives a link is a new audience; issuing a link is a send and stays per action. |
| Custom domain / DNS record | — | DNS provider | **Not needed.** Use the app's default hostname. Any custom domain is a separate operator decision. |

No root secret is involved. If the package hashes tokens with a keyed hash,
that key is swarm-issued and swarm-consumed, held as a Fly secret, and its
rotation invalidates every link (section 4); with a 256-bit random token an
unkeyed SHA-256 is sufficient and needs no extra secret.

## 4. Token storage, backup, revocation and rotation

**Storage.** `tokens.json` holds only hashes of issued tokens with a label and
issue time; the token itself is shown once, at issue, to the issuing operator
and never stored. Both files live on the volume (mounted at, say, `/data`),
mode 0600, owned by the app user, written by write-to-temp then atomic rename
under the package's file lock. The server refuses to start (and `/healthz`
reports `storage_writable: false`) if the volume is missing or unwritable;
it never falls back to the container's ephemeral disk, where tokens would
vanish on the next restart. An unreadable or malformed `tokens.json` means
every request gets 404 and the condition is reported, not repaired by
rewriting the file empty.

**Backup.** Fly takes automatic daily snapshots of volumes; the build confirms
the current retention and records it in the `deployment_configuration` entity.
That is the only backup. Losing `tokens.json` fails closed (every link stops
working; nothing is exposed), so the cost of loss is reissuing links, not a
leak. Losing `history.json` costs whatever the package uses it for (for example
stable event identities across renders); the build states that cost in its PR.
No copy of either file is taken off the volume.

**Revocation.** A command on the machine removes a hash from `tokens.json`
under the lock; the next request with that token gets 404. Revocation needs no
deploy and no restart. Revoking every link is removing the file's entries or
detaching the volume.

**What rotation costs.**

| Rotated | Effect | Cost |
| --- | --- | --- |
| One subscriber's link | issue a new token, revoke the old | the subscriber removes the old subscription and adds the new URL by hand in their calendar app — a manual step per subscriber |
| All links (suspected leak, or a hash key change) | revoke all, issue new | that manual step for every subscriber |
| Neotoma read identity or Typefully key | `fly secrets set`, which restarts the machine | none for subscribers; a few seconds of 503 at most |
| Fly deploy token | replaced in the operator's store | none for subscribers |

## 5. Deploy plan, verification and rollback

**Source of truth.** Before the first deploy the build creates (after the
operator's decisions in section 3) a `deployment_configuration` entity for this
instance carrying: app name, region, config file path, volume name and size,
the names (never values) of its secrets, the verified `deploy_command`, the
snapshot retention, and the checks below as its `gotchas`. Every deploy
retrieves that entity and runs its `deploy_command` verbatim, of the form
`flyctl deploy -c <config path> -a <app from entity>`, always with `-c`, so a
deploy cannot reapply some other app's VM block. The first build deploys by
that command; an automatic deploy workflow is a later, separate change.

**Verification after every deploy** (a zero exit from `flyctl deploy` proves
nothing on its own):

1. `GET /healthz` returns 200 and its `git_sha` equals the commit just
   deployed.
2. `/healthz` reports `storage_writable: true` and `sources_configured: true`.
3. `flyctl machine list` shows exactly one machine with the volume attached.
4. `GET /calendar/<64 random hex, never issued>.ics` returns 404, and
   `GET /calendar/not-a-token.ics` returns 404, both with no calendar body.
5. `flyctl logs` for the minutes covering checks 1–4 contains neither probe
   path nor any part of the probe tokens.
6. `GET /` and an unknown path return 404, so nothing else is served.

These prove the instance is live, current, fail-closed for unknown tokens and
not logging paths. They do **not** prove a complete feed renders, because that
needs an issued token; the first end-to-end check happens when the operator
authorises the first link, and is: the issued URL returns 200 with
`Content-Type: text/calendar` and the events expected for a known scheduled
item; then, with one source credential temporarily unset, the same URL returns
503, not an empty calendar; then the credential is restored.

**Rollback.** `flyctl releases -a <app>` to find the previous release, then
`flyctl deploy -c <config path> -a <app> --image <previous image>`, then rerun
checks 1–6 and confirm `git_sha` is the previous commit. Volume data is not
touched by a code rollback; the build keeps the files' format
backward-compatible so an older release can read them. If the files themselves
are damaged, restore the volume from its latest snapshot (which may revoke
links issued since). To take the feed down entirely, stop the machine: clients
keep their last copy and get errors until it returns.

## 6. Out of scope

- No link is issued, and no URL containing a token appears in this repository,
  any PR, issue, page or log.
- Nothing is deployed. No Fly app, volume, DNS record or credential is created
  by this design or by its review.
- No secret, app name, hostname or region is committed; those live in the
  `deployment_configuration` entity and Fly secrets.
- No change to the Neotoma product, to Typefully, or to the existing task
  dashboard app.
- No write path: the feed and adapter never create, change or publish a
  schedule item or draft.

## Build checklist (for the follow-up build, once accepted)

1. Operator decisions in section 3 recorded (Neotoma read identity, Typefully
   key, Fly app, first audience).
2. Bring the package into the repo under `apps/content-calendar-feed/`.
3. Replace the HTTP readers with in-process readers (or a loopback adapter)
   with the completeness rules and bounds in section 2; tests for each 503
   cause, including a page with no completeness field, a page cap reached and a
   timeout, each asserting a 503 and no calendar body.
4. Tests that no log line contains the request path or token, including on an
   exception.
5. Startup refusal tests: missing volume, unwritable volume, missing
   credential, unconfirmed Neotoma scope.
6. Fly config naming no app; `/healthz` as specified.
7. Regenerate any generated file the new tests touch (test catalog).
8. Create the `deployment_configuration` entity, then the app and volume, then
   deploy and run checks 1–6; read the entity back.
