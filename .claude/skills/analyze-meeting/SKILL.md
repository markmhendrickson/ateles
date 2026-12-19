---
name: analyze-meeting
description: "Deprecated alias for process-meeting. Invoking this skill forwards to process-meeting with the same arguments: raw-material preservation, best-fidelity transcription with a learned transcription profile, matter and participant resolution, graph reconciliation, swarm task creation and update, per-topic strategic sub-analyses, participant argument evaluation, external research, a meeting-value and relationship-significance assessment, and recommendations (never drafts) for follow-up messages and a recap page. `/analyze-meeting --legacy` runs the earlier, lighter pipeline instead, as a fallback."
triggers:
  - /analyze-meeting
user_invocable: true
entity_id: ent_c6077840664ee87ae30b7922
superseded_by: process-meeting
deprecated: true
---

# analyze-meeting (deprecated alias)

This skill has been superseded by [`process-meeting`](../process-meeting/SKILL.md).

**Do this now for an explicit operator or agent invocation:** unless the arguments include `--legacy`, invoke `process-meeting` with the arguments this skill received, unchanged, and follow that skill in full. The existing recording daemon still invokes `analyze-meeting` automatically; when its Tyto pre-analysis context is present, follow the legacy pipeline below. Automatic routing to `process-meeting` requires a later daemon change. Any calendar or person-linked write in either path must wait for that path's relationship and objection checks.

## Fallback: `--legacy`

`/analyze-meeting --legacy <source> [flags]` runs the earlier analyze-meeting pipeline, kept unchanged in [`references/legacy_pipeline.md`](references/legacy_pipeline.md). Read that file and follow it, dropping `--legacy` from the arguments. It is the fallback for one recording when process-meeting is too slow or too costly for it.

This switch belongs to the skill invocation: `--legacy` selects the earlier pipeline for that source. Automatic selection for new recordings requires a later daemon and importer change.

The legacy pipeline can stage Gmail recap drafts when `--recap` is passed; process-meeting never drafts anything outbound.

## What carries over to process-meeting

`--open-issues` and `--participants` behave identically. Source auto-detection is a superset of the old behavior: file paths, `transcription` entity ids, and pasted text all still work, and raw audio/video files are now accepted too.

`process-meeting` adds `--no-research`, `--retranscribe`, and `--depth quick|standard|deep`.

## What changed

**`--recap` is gone from the default path, and no message is ever drafted.** `process-meeting` drafts nothing outbound under any flag. It recommends which follow-up messages are worth sending (recipient, channel, intent, the points to cover, tone, timing) as `recommended_message` entities, each backed by a task. The writing stays with the operator or a later drafting run.

It also recommends a participant-facing recap **rendered page** when the meeting warrants one, as a `recommended_rendered_page` entity plus a task. It does not build or publish the page; [`draft-rendered-page`](../draft-rendered-page/SKILL.md) does that when the operator runs the task.

Consequently `process-meeting` creates **no `recap_message` entities**. Existing ones from prior runs stay valid and readable.

## Continuity

All other outputs are still produced (`meeting_analysis`, `task`, `proposed_github_issue`, `calendar_event`) alongside the new `transcription_profile`, `meeting_topic_read`, `participant_position`, `research_inquiry`, `research_finding`, `meeting_value_assessment`, `recommended_message`, and `recommended_rendered_page` entities.

Existing `meeting_analysis` entities remain valid. `process-meeting` resolves the recording-level transcription before deriving a segment key, then reuses or migrates a matching source-only analysis and its children on the existing entity IDs. A legacy analysis spanning multiple sessions requires a boundary and migration decision before per-meeting writes. Re-running with the same boundaries deepens the same segment rather than merging separate sessions from one recording.
