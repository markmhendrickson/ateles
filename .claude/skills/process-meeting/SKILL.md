---
name: process-meeting
description: "Process an explicitly supplied meeting recording, transcript, or transcription entity into preserved sources, anonymous analysis, graph updates, research, and tasks."
triggers:
  - process meeting
  - process this meeting
  - ingest meeting
  - process meeting recording
  - /process-meeting
user_invocable: true
---

# Process Meeting

Process a meeting from capture through source preservation, transcription, topic analysis, graph reconciliation, research, tasks, and a combined report. Run only on explicit invocation. No other skill, importer, or daemon is claimed to route here.

**Version 1 boundary:** Do not create, update, resolve, or link a `contact` or `person` entity. Do not store a real person's name, email, handle, phone number, or contact link as an individual record, array entry, relationship, or value in a derived field. Do not store a speaker-to-name map. Use only anonymous `Speaker 1`, `Speaker 2`, and so on in every stored field, including quotes, action items, inquiries, task notes, and graph evidence. Exclude person entities from every entity-id array and relationship. The raw capture artifacts may contain the original words and are preserved as source files; sanitize the `transcription` text field, local report, and all derived records. Linking meetings to people, evaluating people, enriching contacts, and recommending communications or recap pages about people belong to a later version with its own review. This version writes no person records, so there is no objection check to bypass.

## Context entities

Resolve these from the operator's production Neotoma instance before Phase 1. Confirm which connected server targets that instance before the first write. Before reading a profile or writing either new type, run the schema preflight in Phase 14 and verify both active definitions by readback. A failed or partial verification stops processing that relies on them. The server and live entities are the authority; the skill contains no operator identity or defaults.

| Need | Source | Use |
|---|---|---|
| Timezone and spoken languages | `locale_profile` | Known transcription language and report date |
| Workstream plan | `plan` matching the non-person matter or repo | Topic reads and tasks |
| Priority rubric | `priority_rubric` | Task priority |
| Repositories allowed for issues | `MEETING_ANALYSIS_ALLOWED_REPOS` or `product_profile` repositories | Phase 14 |
| Public product and project terms | `product_profile` | Public issue scrubbing |
| Protected task classes | `task_policy` | Phase 10 status changes |

If locale is absent, auto-detect language and use UTC; report `locale_unresolved`. If no plan matches, leave `PART_OF` unset on new tasks and record `plan_unresolved`. If the rubric is absent, leave priority unset. If no repository allowlist resolves, create no issue proposal and use internal tasks. Never substitute an unrelated entity.

## Invocation and depth

`/process-meeting <source> [--open-issues] [--no-research] [--retranscribe] [--depth quick|standard|deep]`

`<source>` may be a recording, transcript file, `transcription` entity identifier, or pasted text. `--open-issues` or `MEETING_ANALYSIS_OPEN_GH_ISSUES=1` opts into filing scrubbed issues; default is private proposals. `--no-research` records inquiries without web research. For audio, `--retranscribe` explicitly forces a rerun, including for a good transcript; without that flag, rerun a poor or failed result only when its profile identifies a remedy now available. For supplied text, the flag means reimport that text, never run an audio script. Depth defaults to `standard`: three topics and five inquiries at most. `deep` covers every topic and researchable inquiry. `quick` skips topic reads and external research but still reconciles Phase 5 action items into tasks. Name everything omitted by a cap or flag. No participant-name override or drafting flag exists.

| Phase | Result |
|---|---|
| 1 Preserve raw materials | `transcription` and uploaded source artifacts |
| 2 Prepare transcript | audio transcription or supplied text, then sanitized transcript text |
| 3 Transcription profile and session identity | `transcription_profile`, stable `segment-N` |
| 5 Core analysis | `meeting_analysis` |
| 6 Graph reconciliation | non-person entity corrections and observations |
| 7 Topic reads | `meeting_topic_read` |
| 9 External research | `research_inquiry` and `research_finding` |
| 10 Task and plan reconciliation | `task` and plan corrections |
| 14 Report, issues, persistence | one local report and Neotoma records |

Phases 4, 6b, 8, 11, 12, and 13 are not part of version 1. There is no participant resolution, contact enrichment, participant argument evaluation, meeting value or relationship significance assessment, follow-up communication recommendation, or recap-page recommendation. Do not populate their entity types, fields, arrays, links, or report sections.

## Phase 1: Preserve raw materials

1. Resolve the source-level `transcription` first. For an entity invocation, retrieve it and require a good or excellent current profile before analysis. For an audio or transcript file, search by `audio_file_path`, `original_source_file`, and transcript path; reuse a match or create a transcription for that file. For pasted text, create a transcription and retain its returned entity ID for retries; a later invocation must use that ID, not guess identity from text. If several entity IDs appear to refer to the same source, stop per-meeting writes for resolution. On every path, immediately after resolving or creating the transcription and before reuse, import, correction, or transcription, read **all pages** of its direct relationships and resolve both endpoint types. If the read fails, is incomplete, an endpoint type is unknown, or either endpoint is `contact` or `person`, stop without modifying the entity or its relationships and report the unknown or linked state. Inspect a reused record's text, title, source-path, and other metadata for person identifiers; preserve any unredacted words as a source artifact, then correct identifying fields to sanitized values and read back before any derived write. Stop if safe correction is unavailable. The transcription entity ID is the canonical identity for file, text, and entity invocations. A path or text digest is a fallback only for diagnostics; it never authorizes analysis writes.
2. Enumerate the capture set available for this source: audio and companion mic file, video, extracted frames, relations sidecar, raw engine JSON, existing text transcript, and realtime chunks. For pasted text, write the exact supplied text to a neutral temporary file outside the repository as a raw source artifact; do not put it in a structured field. For a transcript file, preserve that file as the raw source artifact; never print its raw contents or path to command output. Use neutral temporary copies outside the repository when a source path or basename contains a personal identifier; the bytes remain unchanged and the originals stay in place. Upload each available artifact with `store(file_path=...)` and retain returned source IDs. A relations sidecar is the exception: remove person/contact IDs, names, emails, handles, and contact links from a temporary copy before upload. Leave the original sidecar local and report `partial:relations-sidecar-person-data-omitted` if anything was removed. Source audio and transcript artifacts may contain original speech, including personal names; never parse those names into structured records. Create or update the `transcription` with neutral path/name metadata; Phase 2 writes its sanitized speaker-labeled text field, replacing names and contact details with anonymous labels or neutral redactions. Keep unredacted spoken words only in uploaded source artifacts and private capture files. If a safe neutral path and field set cannot be made, stop before a store.
3. Record `audio_source_id`, `mic_audio_source_id`, `video_source_id`, `frame_source_ids`, `raw_transcript_source_ids`, `frame_count`, `frame_interval_seconds`, and `frame_sampling` on the transcription. At `deep` upload all frames. At `standard` upload all up to 60; above 60 sample evenly, always including first and last, and record exactly which were kept. Also record `capture_method`, `capture_started_at`, `duration_seconds`, `channel_layout`, `device_notes`, and `preservation_status`. Device notes must contain no personal identifier.
4. Never delete or move originals. For audio requiring transcription, run the script on a neutral temporary recording copy outside the repository, in a directory without a relations sidecar. Preserve a sidecar by uploading it from a separate neutral temporary directory; never place it beside the script's input. Clean temporary recording copies after verified preservation and Phase 2 processing, without touching originals or private raw capture files. After interruption, verify the script input directory still contains no sidecar before retry.

A failed upload sets `preservation_status: partial:<artifact class>`. Report the failed classes. Do not claim full preservation after a partial upload. Store only source IDs confirmed by readback. `frame_source_ids` and `raw_transcript_source_ids` are **append-only evidence**: union verified source IDs across reruns, deduplicate by source ID, and never discard a previously preserved artifact.

## Phase 2: Prepare the transcript

First repeat the complete direct-relationship and endpoint-type guard from Phase 1. This applies to every source kind, including an existing good or excellent transcription that will be reused. A linked or unreadable result stops processing before analysis; do not detach or silently ignore a link. Read matching profiles before choosing an operation. Do not use attendee names or contact data as hints.

- **Audio file:** Reuse its existing good or excellent sanitized text unless `--retranscribe` was requested. Rerun a poor or failed result when `--retranscribe` was requested or its profile identifies a remedy now available; otherwise preserve and report the unsafe result without analysis. If transcription is needed, use the audio script below. Supply a known language from non-person context; otherwise let the engine detect it.
- **Existing `transcription` entity:** Reuse its sanitized text only with a good or excellent current profile and no `--retranscribe` flag. If the flag is set, or its profile is absent or worse, follow the audio rule only when a preserved audio file is available; otherwise stop before analysis and report that audio is unavailable or transcript quality cannot support reuse. Never pass an entity ID to the audio script as though it were a file.
- **Transcript file:** Preserve the original file in Phase 1, read its text privately without printing it to command output, anonymize speaker labels and redact names/contact details, then write the sanitized text to the resolved transcription. The supplied file takes precedence over older text on a matching entity. No audio is required or inferred.
- **Pasted text:** Preserve the exact supplied text as the Phase 1 raw artifact, anonymize speaker labels and redact names/contact details, then write the sanitized text to the newly resolved transcription. No audio is required or inferred.

For both text inputs, append the verified raw artifact ID to `raw_transcript_source_ids`; confirm it by readback before analysis. If its upload fails, stop and report partial preservation. Check the sanitized text write and source ID by readback. Grade the supplied text from its observable completeness and attribution; missing speaker attribution is `degraded`. Continue to Phase 3 to record the profile; only usable text proceeds to segmentation and analysis. `poor` or `failed` content stops before analysis. `--retranscribe` on text reimports that supplied text and does not invoke an audio engine.

**Audio transcription only:** Use `execution/scripts/transcribe_audio.py --no-store` and its configured engine routing. Its `--no-store` path prints raw transcript text to stdout. Set `WORKDIR` to a mode-0700 private directory in the neutral recording working area and `AUDIO_COPY` to the neutral recording copy; set `umask 077` and redirect **both** streams before invocation: `python3 execution/scripts/transcribe_audio.py "$AUDIO_COPY" --no-store > "$WORKDIR/transcript.raw.txt" 2> "$WORKDIR/transcribe.err"` (put engine, `--diarize`, or `--mic-file` options before the redirections). Keep these files private with the preserved source artifacts; upload the raw transcript file as a source artifact and confirm its source ID. If the command fails, inspect only a sanitized error summary; the error file may contain speech. Never send either stream to terminal or tool output, including through `tee`. Prepare a sanitized local transcript from the private file and inspect only bounded, redacted excerpts needed for analysis. Never run `cat`, `head`, `tail`, `grep`, `echo`, Whisper, ffmpeg, or any other command in a way that prints raw speech, raw stderr, or identifying file paths to command output; capture any command that may emit them to private files first. No step may print raw transcript text to command output. The script's normal store path writes the raw transcript and audio path into fields, so `--no-store` is mandatory in version 1. Local transcription is the default; pass `--diarize` when speakers need separation. The script handles stereo or `--mic-file` companion merge. A metered backend requires explicit operator configuration and a prior profile lesson showing it is a suitable remedy. Preserve raw engine response, merged text, and realtime chunks as separate uploaded artifacts; add their source IDs to the append-only evidence list. Then write only a sanitized transcript to the already resolved Phase 1 `transcription` entity and read it back; never call the script's `save_transcription` path. The `transcription` text field and every derived transcript excerpt use `Speaker N` labels with names, emails, handles, and contact links removed.

**Prevent person links during script invocation and reuse.** Repeat the complete relationship guard after the audio script or any Phase 2 text write, and again immediately before the first derived write; an unreadable or linked result stops processing without changing relationships. Never pass `--relate-contact-entity-id` or the Python equivalent. Remove `NEOTOMA_TRANSCRIPTION_CONTACT_ENTITY_IDS` from the audio script process environment. Verify `--no-store` and sidecar-free temporary input before audio invocation. Confirm the sanitized text write and verified source ID on the Phase 1 entity by readback before deriving a meeting key; the script does not return a stored entity ID in this mode.

Record word count, detected speaker count, unlabeled segment ratio, mean word confidence when available, and inaudible/empty count. Keep diarization labels anonymous in all fields. A plain-text fallback with lost attribution is `degraded`.

## Phase 3: Transcription profile and session identity

Before audio transcription, retrieve `transcription_profile` records by capture method and channel layout, then compare device, engine, model, and language. Apply matching executable lessons; skip operations a profile for another source found useless and record that decision. Do not use a participant signature or identify recurring speakers by voice.

After Phase 2, upsert the current profile under the registered `execution/schemas/transcription_profile.json` identity with `transcription_entity_id`, capture signature, engine/model/mode/language, `quality_grade`, quality metrics, duration, wall time, cost when known, `problems`, `lessons`, and `operations_skipped`. For supplied text, set mode to `supplied_text`, engine/model to `none`, and cost to zero; use only available metrics. Each lesson needs a concrete action. `excellent` means all speakers labeled, no unlabeled or inaudible runs; `good` means at most 5% unlabeled; `degraded` means usable content with attribution loss; `poor` means conclusions unsafe; `failed` means no usable transcript. A poor or failed grade creates a capture-repair task in Phase 10. Link the profile `PART_OF` the transcription. `problems`, `lessons`, and `operations_skipped` are **fully replaced current-state arrays** on rerun; read old values only to decide which lessons apply, then write the complete current set and read it back.

**Session boundaries.** Split only at timestamped start/stop or clear session/context changes; do not split for a topic change. Sort by start time and transcript order for ties. Use `segment-1` for a single session, otherwise `segment-1` through `segment-N` by 1-based start order. Before writing, find analyses linked to the transcription and those with old source-only, path, or segment-bearing `source_reference`. Reuse recorded boundaries on rerun. Keep uncertain spans together. If boundaries conflict with stored analyses, stop per-meeting writes until resolved.

For a legacy source-only analysis covering exactly one session, exhaust every page of child lookup by parent ID and old source-only key. Before changing the analysis or retaining any child relationship, read **all pages** of direct relationships on the analysis and each child and resolve both endpoint types. If any child lookup or relationship read fails or is incomplete, an endpoint type is unknown, or any relationship touches `contact` or `person`, stop the entire migration without updating those records; report the linked or unknown state for resolution. Do not drop a link and continue. Inspect legacy analysis and child fields for person data and replace with complete sanitized values or stop if safe replacement is unavailable. Then retain the analysis entity ID, correct `source_reference` to `transcription:<transcription_entity_id>#segment-1`, preserve `segment_id` and boundary markers, add the transcription link, and update mutable name/key in place. Read it back. Keep immutable old keys as lookup aliases. If a legacy analysis covers multiple sessions or coverage is unclear, stop for a boundary/migration decision. Retain safe child IDs and relationships, update mutable names/keys and parent references to include `segment-N`, and read back. Never duplicate a child merely to adopt a new key.

## Phase 5: Extract the core analysis

For each segment, fill `meeting_analysis` with title, date, meeting type, source reference, report path, depth, and:

- `summary_bullets`, `decisions`, `action_items_mine`, `action_items_theirs`, `action_items_joint`, `open_questions`, `topics`, `risks_or_blockers`, and `repo_signal`.
- Decisions record the decision and supporting source offset; use anonymous speaker labels if a speaker matters. Action items use `owner_label` (for example `Speaker 2` or `unassigned`), description, due date when said, and repo when relevant. They never use a person field. Open questions include `researchable` and an anonymous owner label.
- `pii_inventory` stores counts by class, such as `named_people_count` and `email_count`, plus organization names where relevant. It stores no names, emails, handles, phone numbers, or contact links. `entity_mentions` includes only non-person entities: organizations, products, projects, places, dates, amounts, and commitments. Its `mention` and `verbatim` values are sanitized; omit a quote if sanitization would change its evidentiary meaning, and retain only source offset.
- `matter_entity_ids` points only to non-person entities. Never populate `participant_names`, `participant_contact_entity_ids`, or `calendar_event_entity_id`. Do not copy person details into title, tags, report path, or any free text.

All Phase 5 arrays, including `pii_inventory` if represented as an array, are **fully replaced current-state arrays** on rerun. Compute the complete set from the current segment, write once, and read back. Empty sections are empty arrays and render `_None._` in the report. Source artifact ID arrays remain append-only as Phase 1 states.

## Phase 6: Reconcile against the graph

Reconcile only non-person matter entities. Resolve a sanitized mention with `retrieve_entity_by_identifier`, then `identify_entity_by_signals` and duplicate checks where needed. A person mention is excluded even if a matching record exists. Do not create, update, correct, or link a `person` or `contact` entity, or create a relationship involving one.

Classify each non-person mention as `confirms`, `extends`, `contradicts`, `introduces`, `stale_marks`, or `ambiguous`. Confirmations need no write. Extend with a provenance-bearing observation. Correct contradictions with source evidence and a per-segment idempotency key. Mark a stale value uncertain and file a task to determine its current value. Create a genuinely new entity only after duplicate checking. A failed or partial entity read is unknown; do not guess or create a duplicate. Create only non-person relationships already used by the graph.

Store `graph_reconciliation` entries with sanitized mention, non-person entity ID, classification, action, and sanitized evidence or source offset. This is a **fully replaced current-state array** on rerun: reconcile against current graph state, write the complete result, and read it back. If a write fails or readback differs, leave the outcome unknown and report it.

## Phase 7: Per-topic sub-analyses

At standard depth, rank topics by existing non-person entities touched, contradiction of a stored assumption, active plan blocker, and concrete commitment; analyze the top three. At deep depth, analyze all. Record rank and skipped topics.

Upsert one `meeting_topic_read` per topic and segment. Store synthesis with sanitized evidence, non-person `affected_entities`, plan-grounded `strategic_read`, `implications` with confidence and horizon, `changes_our_position` with explanation, `contradicts`, `open_threads`, `recommended_actions`, and `strategic_weight`. Only link non-person entities. `affected_entities`, `implications`, `contradicts`, `open_threads`, and `recommended_actions` are **fully replaced current-state arrays**; compute each complete set and read it back. Independent topic reads may run concurrently if subagents are available.

## Phase 9: Proactive external research

Build inquiries from Phase 5 researchable open questions, Phase 7 open threads, and implicit factual or product/organization questions. Do not create inquiries about a named person or search for a person. Store each `research_inquiry` with sanitized question, `origin`, `raised_by` as an anonymous speaker label or `unspecified`, rationale, blocking flag, and status. Reuse inquiries by segment-specific key.

Research blockers first using available web and graph tools. At standard depth research up to five; at deep depth research all; at quick depth or with `--no-research` keep inquiries open and report what was not researched. Prefer primary sources and cross-check load-bearing claims. Store `research_finding` with title, subject, method, summary, conclusion, confidence and basis, sources, options when applicable, and research date. Sanitize all fields and source titles/URLs so they contain no person name, handle, email, or contact link; omit an unsuitable source from derived storage and cite its private source offset in the local report if needed. Link findings to inquiry, analysis, and non-person affected entities. Update inquiry status to `answered`, `partially_answered`, or `unresolved` and read it back. Send fact changes through Phase 6 and task changes through Phase 10. "Could not determine" is a valid conclusion.

Any `sources` or `options` array in a finding is **fully replaced current state** on rerun. Prior findings and uploaded raw sources remain separate append-only evidence records; do not merge old source arrays into a current finding.

## Phase 10: Swarm task creation and update

Retrieve open tasks by plan, repo, and non-person topic, including bodies, before any task write. Exclude person-based lookup. For each Phase 5 action item, poor/failed capture problem, Phase 6 ambiguity or stale fact, Phase 7 action, and Phase 9 unresolved or actionable finding, match an existing task before creating one. At quick depth the Phase 5 action items still become ordinary tasks.

For a matching task, update notes and date with sanitized evidence; mark done or superseded only when the meeting proves it and `task_policy` permits the status change. For a new task, store description, due date or `unspecified`, `status: open`, rubric-based priority if available, `source: process-meeting`, and a sanitized evidence reference. Link `PART_OF` the bound plan and `REFERS_TO` the meeting analysis and relevant non-person matter entities. A task may describe work arising from an anonymous speaker's commitment but must not name, link, or profile that speaker. Never create a follow-up communication or recap-page task in this version.

Correct the bound plan's settled decisions, changed blockers, and completed todos with source evidence and a per-segment idempotency key. Read each write back. A failed status write leaves the task's state unknown; do not count it as done. Deduplicate against existing tasks and do not close a task on uncertain attribution.

## Phase 14: Report, issues, persist, surface

### Public text scrubbing

Before an issue or any public text is sent, replace people with roles or anonymous labels; remove email, phone, handle, and contact links; generalize private organizations and internal projects; remove internal URLs and paths; paraphrase quotes without attribution. A public product term is allowed only after checking the relevant `product_profile`. Scrub before filing because editing cannot erase public history. If a proposal cannot be scrubbed safely, demote it to an internal task.

### Proposed issues

Only propose an issue when it maps to an allowlisted repository, belongs in public tracking, and its scrubbed body still states a concrete problem. Store repo, title, labels, `body_scrubbed`, sanitized evidence offset, and confidence. Do not store `backed_by_quote` if it contains person data. Demote low-confidence items to tasks. Default to `proposed_github_issue` only; `--open-issues` or `MEETING_ANALYSIS_OPEN_GH_ISSUES=1` permits actual filing after a second scrub check. Verify the allowed repository and read back any recorded URL; a failed filing remains a draft with an error recorded. Never call an unopened issue "opened."

### Local combined report

Write one combined report next to a known recording as `<recording_stem>_meeting_analysis.md`. An explicit `Report path:` takes precedence; when no recording path exists, use a timestamped imports report path and state that no recording watcher will announce it. For multiple sessions repeat the sections under `Meeting N of M (segment-N)`; keep each segment's analysis and tasks separate. A local report is not stored as a Neotoma field or uploaded artifact. If its local path contains a personal identifier, leave the stored `report_path` unset and record only the source-level transcription entity ID; never store the identifying path. Anonymize people in the local report; no name exception applies.

Report sections: Summary, Decisions, Action items, Open questions, Topics, Research findings and unresearched inquiries, Graph reconciliation, Tasks, Risks/blockers, Repo/project signal, Proposed public issues, Transcription profile, PII inventory counts, and Preservation. Empty sections render `_None._`. Do not include sections for value, relationships, participant positions, recommended follow-ups, or recap pages.

### Persist and close

Call `list_entity_types` and `describe_entity_type` before storing. Reuse `transcription`, `meeting_analysis`, `task`, `proposed_github_issue`, `research_inquiry`, and `research_finding`. Introduce only `transcription_profile` and `meeting_topic_read`. Their exact versioned registration bodies are `execution/schemas/transcription_profile.json` and `execution/schemas/meeting_topic_read.json`. Before the first write of either type, apply both definitions with `execution/scripts/apply_process_meeting_schemas.py --apply` against the confirmed production instance, then read back the active schemas and verify version, identity, every field type, and every reducer policy. If registration or readback fails or differs, stop before storing either new type; never invent a fallback schema or claim upsert/replacement. A later invocation must verify the live definitions again before relying on identity or replacement. The existing `meeting_analysis` type-name linter and `transcription` identity configuration may block incremental extension; store their intended extension values in `raw_fragments`, verify preservation by readback, and do not claim those fields are queryable. Query declared child types by `meeting_analysis_entity_id`. Register any other missing field on an extendable type before storing and verify it. If an unknown value is not preserved, report the exact missing data.

Allowed links: `transcription_profile PART_OF transcription`; `meeting_topic_read PART_OF meeting_analysis`; `task PART_OF plan`; `meeting_analysis REFERS_TO transcription` and non-person matter entities; `task REFERS_TO meeting_analysis` and non-person matter entities; `research_finding REFERS_TO research_inquiry`, analysis, and non-person matter entities; `proposed_github_issue REFERS_TO meeting_analysis`; `transcription EMBEDS uploaded artifacts`. No person/contact or calendar link is created.

Use `meeting-<sha256(transcription_entity_id)[:12]>-<segment_id>` for a new analysis only after legacy lookup. Use `<meeting_idempotency_key>-<phase>-<slug>` for children, with the segment-specific parent entity ID in each child's identity fields and `segment-N` in every constructed key and canonical name. The profile remains source-level under the schema's single mutable identity rule. On rerun, **replace every current-state array** named above and in the schema reference with the complete newly computed set; never use `merge_array` for them. For reused types, first verify the live reducer policy permits replacement; if it merges or is unreadable, stop that write and report the unsupported field rather than claiming replacement. Only uploaded source ID collections and historical evidence records are append-only. Check every array, key, and relationship for person data before storing, then read the written values back. A failure or partial read blocks claims of complete persistence. A crash between writes is repaired by idempotent lookup and readback on rerun.

Close the Neotoma turn according to its turn lifecycle, storing only sanitized assistant-message fields. Reply with summary counts, action items, research results, graph and task changes, transcription grade, preservation status, the report path, and entity IDs. Do not include person-linked recommendations.

## Concurrency and behavior

Preservation, transcript preparation, profile, segmentation, analysis, and reconciliation run in order. Topic reads may run concurrently; research follows them; task reconciliation follows research. With no subagent tools, process selected topics sequentially. With no web tools, leave inquiries open and list them as unresearched. Never silently exceed or truncate depth caps.

Preserve before analyzing. Do not claim a write from a success code alone: read it back. Do not invent decisions, commitments, quotes, or corrections. On a non-meeting, preserve and prepare the transcript only; an explicit segment qualifies when it has at least two distinct anonymous speakers, at least 200 words, or a second-person commitment. Never send messages, build pages, or publish anything except an explicitly requested, scrubbed issue. Do not move or delete source materials.
