# Entity schemas for process-meeting version 1

The live Neotoma schema is authoritative. Never print raw speech or raw command stderr to tool output; inspect only bounded, redacted excerpts from private capture files. Exact versioned definitions for the two new types live in `execution/schemas/transcription_profile.json` and `execution/schemas/meeting_topic_read.json`; those files are the single source of their identity, fields, and reducer policies. Call `list_entity_types` and `describe_entity_type` before storing. Register missing fields on extendable types and read the schema back. The known `transcription` and `meeting_analysis` extension blockers below require verified `raw_fragments` preservation. A raw fragment is preserved but not queryable.

**Person-data boundary.** No new field, record, array entry, key, relationship, quote, URL, or free-text value contains a real person's name, email, handle, phone number, or contact link. Use `Speaker 1`, `Speaker 2`, and so on for attribution. Do not store a speaker-to-name map. Do not write `contact`, `person`, `participant_position`, `meeting_value_assessment`, `recommended_message`, `recommended_rendered_page`, or `recap_message`. Do not populate legacy participant, contact, calendar, relationship-significance, communication, or audience fields on `meeting_analysis`. Original spoken words may be retained only in uploaded source audio/transcript artifacts and private capture files; the transcription text field and all derived values are sanitized. A relations sidecar is uploaded only after its person/contact values are removed from a temporary copy. This version creates no person records, so an objection check cannot be bypassed. Meeting-to-person links and recommendations about people require a later reviewed version.

**Array semantics.** `frame_source_ids` and `raw_transcript_source_ids` on `transcription` are append-only evidence: union confirmed artifact IDs on rerun, deduplicate by ID, and keep prior IDs. Historical source artifacts and prior finding entities are separate append-only evidence records. Every other array in this reference is intended as a fully replaced current-state value on rerun. For a reused type, verify the live reducer policy supports replacement before writing; if it does not or cannot be read, stop that write and report the field as unsupported. Read the prior entity, calculate the complete current set, write the entire array, and verify by readback. Never use `merge_array` for a current-state array. If an array on a reused legacy record contains person data, write the complete sanitized replacement or stop if a safe replacement cannot be established.

## Session and child identity

Resolve or create the source-level `transcription` before deriving a key. Path and entity-ID invocations of the same source use the same transcription ID; pasted text gets a new ID retained for retries. Assign `segment-1` to one session; multiple sessions get `segment-1` through `segment-N` in 1-based start-time order, with transcript order breaking ties. Each segment has one `meeting_analysis` whose `source_reference` is `transcription:<transcription_entity_id>#segment-N` and whose new key is `meeting-<sha256(transcription_entity_id)[:12]>-<segment_id>`.

Before creation, search by transcription relationship, source-only reference, path reference, and segment-bearing reference. For a one-session legacy migration, exhaust every page of child lookup by parent ID and old key, then read every page of direct relationships on the analysis and each child and resolve both endpoint types before retaining any relationship or changing a record. Stop the entire migration if a child lookup or relationship read is failed or incomplete, an endpoint type is unknown, or any relationship touches `contact` or `person`; do not silently keep or drop that link. Inspect legacy fields and write complete sanitized replacements or stop when a safe replacement is unavailable. Otherwise reuse the analysis as `segment-1`, preserving its entity ID, correcting source reference, segment marker, boundary markers, and mutable key/name in place, then reading it back. Keep an immutable old key as a lookup alias. If an old analysis covers multiple sessions or its coverage is unclear, stop per-meeting writes for a boundary/migration decision. Safe child entities retain their IDs during migration; update mutable identity/provenance and read them back. Every segment child key and canonical name contains the segment-specific parent and `segment-N`. The profile remains source-level. No key is derived from a person's identity.

## Existing `transcription` type

The existing type lacks identity configuration, so `update_schema_incremental` can fail with `ERR_SCHEMA_MISSING_IDENTITY_CONFIG`. Do not re-register the type merely to add these fields. Preserve them in `raw_fragments` while blocked and verify readback.

| Intended field | Type | Meaning and rerun rule |
|---|---|---|
| `audio_source_id` | string | Confirmed uploaded recording |
| `mic_audio_source_id` | string | Confirmed companion audio |
| `video_source_id` | string | Confirmed video |
| `frame_source_ids` | array | Uploaded still IDs; **append-only evidence** |
| `frame_count` | number | Total extracted frames |
| `frame_interval_seconds` | number | Capture interval |
| `frame_sampling` | string | Exact selected frame set |
| `raw_transcript_source_ids` | array | Engine JSON, text, and realtime source IDs; **append-only evidence** |
| `capture_started_at` | date | Capture start |
| `duration_seconds` | number | Recording duration |
| `channel_layout` | string | `stereo_separated`, `mono`, or `two_file_merge` |
| `device_notes` | string | Sanitized capture configuration |
| `preservation_status` | string | `complete` or `partial:<artifact class>` |

`capture_method` already exists. The existing text field contains only the sanitized, anonymous transcript. For audio requiring transcription, use `execution/scripts/transcribe_audio.py --no-store` with stdout and stderr redirected to private files in the recording working folder, as Phase 2 specifies; its normal store path writes raw transcript and audio path fields and is outside this version's person-data boundary. For a transcript file or pasted text, preserve the unmodified text as a verified uploaded artifact, sanitize it, and write the text field without invoking the audio script. Store neutral path/name metadata through the resolved entity, and leave an identifying original path out of every field. There is no `speaker_label_map`.

## Existing `meeting_analysis` type

The type-name linter may reject an incremental update to `meeting_analysis` by treating the `-is` ending as plural. Do not assume an extension is queryable. Store intended fields in `raw_fragments` while blocked, verify preservation, and query declared child types by `meeting_analysis_entity_id`.

Use declared fields `title`, `meeting_date`, `meeting_type`, `source_type`, `source_reference`, `report_path`, `summary_bullets`, `decisions`, `action_items_mine`, `action_items_theirs`, `action_items_joint`, `open_questions`, `topics`, `risks_or_blockers`, `repo_signal`, `pii_inventory`, `data_source`, and `tags`, only with sanitized values. Leave `report_path` unset if the local path contains a personal identifier. Do not populate `participant_names`, `participant_contact_entity_ids`, `calendar_event_entity_id`, or `artifact_recommendations`. Legacy fields leaked from other types, including message and task fields, are not part of this skill.

| Intended extension | Type | Meaning and rerun rule |
|---|---|---|
| `segment_id` | string | Stable `segment-N` |
| `segment_start_approx` | string | Source offset/timestamp for boundary reuse |
| `segment_end_approx` | string | Source offset/timestamp for boundary reuse |
| `entity_mentions` | array | Sanitized non-person `{mention, mention_type, verbatim_or_offset}`; **replace** |
| `graph_reconciliation` | array | Sanitized `{mention, resolved_entity_id, classification, action_taken, evidence_or_offset}`; **replace** |
| `matter_entity_ids` | array | Non-person matter IDs only; **replace** |
| `transcription_profile_entity_id` | string | Source-level current profile |
| `topic_analysis_entity_ids` | array | Segment topic-read IDs; **replace** |
| `research_inquiry_entity_ids` | array | Segment inquiry IDs; **replace** |
| `preservation_status` | string | Mirrors verified source preservation |
| `depth` | string | `quick`, `standard`, or `deep` |
| `skipped_for_depth` | array | `{what, why}`; **replace** |

Declared `summary_bullets`, `decisions`, `action_items_mine`, `action_items_theirs`, `action_items_joint`, `open_questions`, `topics`, `risks_or_blockers`, `repo_signal`, `pii_inventory`, and `tags` are **fully replaced current-state arrays** whenever the live schema represents them as arrays. `pii_inventory` may hold counts of named people and emails, and organization names, but never the names or addresses themselves. Action item and question entries use `owner_label`, not `person`. Evidence quotes in any array are sanitized or replaced with a source offset.

## New `transcription_profile` type

`execution/schemas/transcription_profile.json` defines the source-level identity, declared fields, and replacement reducer for every current field, including the metrics object and the `problems`, `lessons`, and `operations_skipped` arrays. Upsert the registered entity on each processed run, including supplied text, and read back its current fields. Keep uploaded raw sources as separate evidence; do not make a same-source historical profile or `SUPERSEDES` link. Before audio transcription, retrieve profiles for other sources by capture method and channel layout; compare device, engine, model, and language for applicable lessons. Never use a participant signature. Link the profile `PART_OF` its transcription.

## New `meeting_topic_read` type

`execution/schemas/meeting_topic_read.json` defines the segment-and-topic identity, declared fields, and replacement reducer for every current field, including `affected_entities`, `implications`, `contradicts`, `open_threads`, and `recommended_actions`. Upsert one registered entity per topic in each segment and read back its current fields and arrays. Constructed keys and names contain `segment-N`; no affected entity or relationship may be a person/contact.

## Reused types and link limits

- `research_inquiry` and `research_finding`: one per question/finding under a segment-specific key. `raised_by` is an anonymous speaker label or `unspecified`. `sources` and `options` arrays, where present, are **fully replaced current state**; sanitize titles and URLs, and store no person links. Historical finding entities remain separate evidence.
- `task`: reuse by matching plan, repo, and non-person topic. Notes and description are sanitized. Any arrays on a task or plan that this skill corrects are **fully replaced current state**, assembled from the live value plus the intended changes, and read back; do not use `merge_array`. A task may refer to a meeting analysis, plan, repo, or other non-person entity, never a participant.
- `proposed_github_issue`: store only a scrubbed body, sanitized evidence offset, confidence, and allowlisted repo. `labels` and any other proposal array are **fully replaced current state**. An opened URL is read back before reporting publication.
- `plan`: update only the fields supported by its live schema. For array fields such as decisions, next steps, or todos, read the full existing value, make the evidence-backed change, write the whole array, and read it back. A failed or partial read blocks the write.
- No `calendar_event`, `contact`, or `person` record or relationship is written. Allowed links are listed in the main skill. On every input path, read every page of direct relationships on the transcription and resolve both endpoint types immediately after identity resolution, before reuse or Phase 2 work, after an audio script or text write, and before the first derived write. A failed, incomplete, or unknown-type read or an existing person/contact link stops processing without mutating relationships. Legacy analysis and child relationships receive the same complete endpoint check before migration.

Before any store, inspect every array entry, free-text field, key, and relationship for the person-data boundary. After each write, read back the field; a success response alone is not proof.
