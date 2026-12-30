# Retired daemons (30 Dec 2026)

## Purpose

Record the capabilities retired with Formica and cotinga, their verified repository replacements and remaining gaps.

## Scope

This inventory covers their runtime code, agent definitions, skills, callers and deployment declarations. It does not activate a replacement.

This inventory describes repository code and declarations. It does not assert that a replacement is deployed or that a historical capability is operating. Formica and cotinga have no launchd registration in the retirement decision; their code, agent definitions and skills are retained for audit. The old `morning-brief` delivery path is also not running and its configured Neotoma address needs repair before use. Source anchors below identify the implementation checked; `none found` means no equivalent implementation or schedule was found in the repository.

## Formica

| Capability | What it did | Coverage now | Check |
| --- | --- | --- | --- |
| Issue and PR event intake | Subscribed to Neotoma SSE for `issue`, `pull_request`, and `product_feedback`; hydrated snapshots. | `execution/daemons/apis/github_gateway.py:303` parses GitHub issue and PR webhooks; `execution/daemons/apis/swarm_dispatch.py:5137` handles the resulting triggers. No equivalent `product_feedback` intake found. | Compared `execution/daemons/formica/formica.py:93,401,550` with gateway event parsing and dispatcher trigger handling. |
| Label and grant gates | Required `triage:formica` and, when configured, `ATELES_SWARM_REQUIRE_LABEL` (`swarm-canary`); refused dispatch on suspended or unreadable grants. | `execution/daemons/apis/github_gateway.py:123` and `execution/daemons/apis/swarm_dispatch.py:4982` cover the canary admission lane. No replacement for the `triage:formica` label or Formica-specific grant check is intended or found. | Checked `formica.py:117-190,477-503`, gateway and dispatcher label gates. |
| Issue-to-build routing | Spawned Cicada on a newly created labelled issue. | `execution/daemons/apis/swarm_dispatch.py:5613` enters the issue workflow; its pre-implementation gates route the issue to build. | Compared `formica.py:344,401-442` with the dispatcher issue path. |
| PR-to-review routing | Spawned Vanellus on a newly created labelled PR. | `execution/daemons/apis/swarm_dispatch.py:9285,9303,9325` routes PR entrance and panel review. | Compared `formica.py:372,443-461` with dispatcher PR paths. |
| Dispatch observability | Logged dispatch activity and sent notices through `lib/notify`; the agent definition calls for auditable observations and `daemon_report` on infrastructure failures. | Dispatcher workflow observations exist in `swarm_dispatch.py`; no equivalent Formica-specific `daemon_report` or Telegram topic `TELEGRAM_TOPIC_FORMICA` delivery found. | Checked `formica.py:88,198-341,344-399`, `docs/agents/formica.md:58-72`, and notification callers. |
| Legacy approval and full PR pipeline | Header says Telegram `/shipit`, worktrees, `cursor_sdk_runner`, and `operator_queue` remained in the older Node program. | `execution/daemons/apis/swarm_dispatch.py:12605,14220` handles PR approval events and approval routing; the Node-only pipeline has no one-for-one replacement established here. | Checked `formica.py:3-18,401-475` and gateway review-event parsing at `github_gateway.py:386`. |

### No replacement found

- Formica's `product_feedback.created` log-only intake.
- Formica-specific `triage:formica` and `TELEGRAM_TOPIC_FORMICA` behavior; they are retired with the daemon.
- A one-for-one replacement for the older Node `/shipit` and full PR automation path. The current dispatcher has separate approval and PR-review paths.

## cotinga

| Capability | What it did | Coverage now | Check |
| --- | --- | --- | --- |
| Daily schedule and calendar read | Its launchd plist schedules a daily run; Python fetches today's events through `gws`, merges configured calendars and excludes noise calendars. Documentation disagrees on 05:00 versus 05:30; the plist is authoritative for the configured time. | `execution/daemons/sylvia/sylvia.py:387` reads upcoming events for task/calendar sync, but no scheduled daily meeting-prep reader was found. | Checked `execution/daemons/cotinga/com.ateles.cotinga.plist`, `cotinga.py:177-250`, and Sylvia's calendar reader. |
| Fast event and attendee briefing | Extracted attendees, resolved known people in Neotoma and sent a shallow Telegram HTML briefing, including a clear-schedule notice. | none found | Checked `cotinga.py:283,462,496,820,913-965` and searched other daemon and skill briefing paths. |
| Deep per-meeting research | Spawned one async agent per meeting to read Neotoma and Gmail first, research attendees and organizations, compose goals, agenda and questions, and send a full Telegram brief. | `.claude/skills/analyze-meeting/SKILL.md` analyzes meetings, but no scheduled pre-meeting research or delivery replacement found. | Checked `cotinga.py:599-817,950-965`, `docs/agents/cotinga.md:109-153`, and the meeting skills. |
| Prep records and tasks | Deep-prep prompt writes `meeting_prep` and `task`; daemon has an idempotent REST `task` writer. Agent definition also promises `checkpoint_brief` and `daemon_report`, but Python's scheduled path does not write those directly. | `execution/daemons/sylvia/sylvia.py:560` imports calendar tasks; it does not produce meeting prep. No equivalent `meeting_prep` or per-meeting `checkpoint_brief` producer found. | Checked `cotinga.py:548-597,706-745`, `docs/agents/cotinga.md:92-102,134-153`, and repository writers. |
| Calendar sync before prep | Agent definition calls for a background sync of Neotoma `event` entities without calendar IDs, routed by `calendar_routing_config`; this phase is not in the Python scheduled path. | Sylvia's task-to-calendar sync at `sylvia.py:489` is narrower; no equivalent generic event sync found. | Compared `docs/agents/cotinga.md:104-118` with `cotinga.py:892-965` and Sylvia. |
| Operator digest handoff | `morning-brief` waited for Cotinga `checkpoint_brief` rows and composed a 05:30 Telegram digest. | none running; `execution/daemons/morning-brief/morning-brief.py:142,162,208` retains a dormant consumer and fallback, not an active replacement. | Checked morning-brief code, its plist and repository live rosters. |
| Monthly business-signals digest and daily health report | Agent definition promises a monthly synthesis and daily phase/run reporting. | none found | Checked `docs/agents/cotinga.md:76-91` and scheduled code in `cotinga.py:892-977`. |

### No replacement found

- Scheduled daily meeting-prep scan, shallow Telegram message and clear-schedule notice.
- Asynchronous Neotoma-first deep research, `meeting_prep` persistence and pre-event tasks for every relevant meeting.
- Generic `event` to calendar sync described by the agent definition.
- Working 05:30 digest handoff; morning-brief remains dormant and depends on Cotinga-produced records.
- Monthly business-signals digest and daily health report promised by the agent definition.

The `prepare-meeting-brief` skill named in the retirement request is absent from the checked `.claude/skills/` tree. Existing `analyze-meeting`, `process-meeting`, and `record_meeting` skills do not supply a scheduled pre-meeting path.
