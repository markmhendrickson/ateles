# Fly jobs: Neotoma reads beside web search

Operator ruling, 2026-12-15: a cloud (Fly) job may read only the Neotoma
entity types named on its task. A scoped read job has no WebSearch or WebFetch.
The feature remains off for every role by default.

## Switch

`APIS_FLY_CLOUD_WEB_NEOTOMA_READS` remains a comma-separated list of exact,
lowercase role names. Only a named role can qualify; it now enables scoped
reads without web. Unset, empty or any malformed entry names no role. No role
is added by this change.

A task that needs the scoped read path sets `fly_neotoma_entity_types` to a
nonempty JSON array of exact entity type names. The dispatcher passes this to
`run_skill`; the job spec records the names, web-off state and key age. The
proxy admits only `retrieve_entities` and `retrieve_entity_by_identifier`
calls with an `entity_type` in that array. It refuses every other tool call.
An absent, empty, wildcard or malformed array grants no scoped reads. A task
that names types but whose role is not eligible is refused before launch.
The existing no-network Claude class also requires named types now. Without
them its built command stays identical, but the runner starts no Neotoma
proxy and supplies no static bearer to the child.

The role's private JWK must contain an ISO 8601 `created_at` timestamp with a
timezone. The default maximum age is 30 days. The dispatcher setting
`APIS_FLY_NEOTOMA_KEY_MAX_AGE_DAYS` may set 7 through 90 days. Missing,
invalid, future or expired timestamps refuse the scoped dispatch. Expiry
also files an idempotent rotation task through the existing task writer.
Rotation remains a staged operator procedure; no scheduler is added.

Every run record carries the named types, web-off state, key age in days when
known, and the proxied read count by type. Scoped run stdout and stderr are omitted from
the stored record because they may contain private record text. Proxy logs
use a fixed path label and omit record identifiers.

## Before switching it on

Do not name a role until the operator has seen the exact entity types and
rotation period and explicitly approved a live run. Codex roles remain
ineligible because they have a shell.
