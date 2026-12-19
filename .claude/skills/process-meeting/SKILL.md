---
name: process-meeting
description: "Process an explicitly supplied meeting recording, transcript, or transcription entity into preserved sources, anonymous analysis, research, and tasks."
triggers:
  - process meeting
  - process this meeting
  - ingest meeting
  - process meeting recording
  - /process-meeting
user_invocable: true
---

# Process Meeting

Run only on explicit invocation with a recording, transcript file, `transcription` entity ID, or pasted text. This version produces one sanitized report and uses existing Neotoma record types only. It does not route from another skill or daemon.

**Version 1 boundary:** Do not create, update, resolve, or link a `contact` or `person` entity. Do not store names, email addresses, handles, phone numbers, contact links, or speaker-to-name mappings in structured or derived fields. Use anonymous `Speaker 1`, `Speaker 2`, and so on. Preserve original speech only as private source material and uploaded source artifacts. Sanitize the stored transcript, report, and all derived records. Person-linked processing, stored transcription profiles, and stored per-topic records require later versions with their own schema review.

## Context and invocation

`/process-meeting <source> [--no-research] [--retranscribe] [--depth quick|standard|deep]`

Confirm the operator's production Neotoma instance before reading or writing. Read the current `transcription`, `meeting_analysis`, and `task` schemas; use only declared fields. Resolve `locale_profile` for language/timezone, a matching non-person `plan`, `priority_rubric`, and `task_policy` when available. Missing context stays unresolved in the report; do not invent values. Depth defaults to `standard`: up to three topics and five researchable questions. `deep` covers all, while `quick` skips detailed topic reads and external research but still creates tasks for action items. Name capped or skipped work.

## 1. Preserve and prepare the source

Resolve the source-level `transcription` by entity ID or existing source identity before creating one. If multiple records appear to match, stop writes and report the ambiguity. Read every page of its direct relationships and both endpoint types before reuse or correction; an incomplete, unreadable, or person-linked result stops processing. Check reused fields for identifying data and sanitize them before derived writes, with readback. For pasted text, retain the returned transcription ID for retries; text similarity alone never establishes identity.

Preserve the available original recording, mic recording, video, frames, raw transcript, engine response, and realtime chunks as private source artifacts. Upload only an available artifact, retain only confirmed source IDs, and report failed classes as partial preservation. A relations sidecar may be uploaded only after person data is removed from a private copy. Keep originals in place. Do not store identifying local paths or basenames in entity fields.

**Private working directory is mandatory before any command that may write audio, transcript, engine response, or diagnostics.** Under the recording's private working folder, create an owner-only directory with `umask 077` and `mkdir -m 700`; verify its mode is exactly `700` using `stat` before invoking a tool. Stop if that cannot be established. Put a neutral-named audio copy and any companion mic copy there. Put all output redirections there. `transcribe_audio.py` writes unredacted transcript and engine-response sidecars beside its input even with `--no-store`, so the input copy, every sidecar, and all intermediate ffmpeg or Whisper outputs must remain in this same owner-only directory. Never put them beside the original recording or in a shared or world-readable temporary folder. Use private copies for any other conversion or sidecar preparation. Verify the input directory has no relations sidecar before invoking the script.

For audio, invoke `execution/scripts/transcribe_audio.py` on the private audio copy with `--no-store`, redirecting stdout to a private raw transcript file and stderr to a private diagnostics file in that directory. Use `--mic-file` only with the private mic copy. Do not pass a contact-linking argument or environment value. Never run ffmpeg, Whisper, `cp`, `mv`, or a redirection with an output outside that directory. Never send raw stdout or stderr through `tee` or to terminal/tool output. Inspect raw files only through bounded, redacted excerpts; never print whole speech, diagnostics, or identifying paths. If the command fails, report a sanitized error summary. Upload raw outputs as source artifacts when authorized, then write only sanitized `transcription_text` to the resolved `transcription` record and read it back. The script's storage path is outside this version.

For a transcript file or pasted text, preserve exact supplied text as a private source artifact, read it without printing it, anonymize speakers, and write sanitized `transcription_text` to the resolved record. No audio engine runs for text input. After either path, repeat the complete relationship guard before the first derived write. End by deleting the temporary audio copy and sidecars after confirmed preservation and processing, unless the operator's preserved-source rule requires retention; retained files stay in the owner-only directory. On interruption or retry, inspect and clean the private directory under that same rule. Never delete or move originals.

## 2. Assess transcript and sessions

Record a **transcription profile in report text only**: source/mode, engine/model when known, language, word count, anonymous speaker count, unlabeled ratio, inaudible count, duration/cost when known, grade, problems, lessons, and operations skipped. `excellent` means all speakers labeled with no inaudible runs; `good` means at most 5% unlabeled; `degraded` means usable content with attribution loss; `poor` means unsafe conclusions; `failed` means no usable transcript. Reuse a good or excellent sanitized transcript unless `--retranscribe` is requested. A poor or failed result stops analysis and yields a capture-repair task when its cause is actionable. For supplied text, reimporting never invokes an audio engine. Do not promise profile lookup, profile identity, profile upsert, or replacement of profile records.

Split sessions only at timestamped start/stop or clear session/context changes; never at topic changes. Use `segment-1` for one session, otherwise number sessions by start time and transcript order. Keep uncertain spans together. Find existing `meeting_analysis` records by their declared `source_reference` and their transcription relationship before creating one. Reuse an unambiguous record for the same session; stop if boundaries or legacy coverage conflict. Do not create a second analysis to work around an ambiguous match. Store no new segment identity field; use a sanitized `source_reference` with the transcription ID and segment label only when the live schema accepts it.

## 3. Analyze and reconcile

For each session, fill only declared `meeting_analysis` fields: `title`, `meeting_date`, `meeting_type`, `source_type`, `source_reference`, `summary_bullets`, `decisions`, `action_items_mine`, `action_items_theirs`, `action_items_joint`, `open_questions`, `topics`, `risks_or_blockers`, `repo_signal`, `pii_inventory`, `data_source`, and `tags` as supported by the live schema. Use the existing field shapes. Anonymous labels or source offsets replace attribution; omit quotes whose redaction would change their meaning. Leave participant, contact, calendar, and communication fields unset. Store a neutral `report_path` only if the existing schema allows it and the path contains no person identifier. The report holds all detail that has no declared field.

Reconcile only non-person matter entities. Resolve a sanitized mention, check duplicates, and classify it in the report as confirms, extends, contradicts, introduces, stale, or ambiguous. Write a correction or observation only when supported by evidence and the existing schema; read it back. An incomplete read or ambiguous match is unknown and must not trigger a new entity. Do not store a new graph-reconciliation field.

At standard depth, choose the top three topics by active plan impact, contradiction, and commitment; at deep depth, cover all topics. Write each **per-topic read in the report only**, with synthesis, evidence offsets, affected non-person entities, implications, open threads, and proposed actions. The existing `topics` field may hold only its already-declared shape. Do not store per-topic identity, records, or links.

For researchable questions, use available web and graph tools, prioritizing primary sources and blockers. At standard depth research up to five; at deep depth research all. With `--no-research`, quick depth, or no web tool, leave questions open and name them. Put findings and source citations in the report only. Never research a named person.

Retrieve existing tasks for the matching plan, repo, and non-person topic before task writes. Reuse a matching task; otherwise create a `task` with only live declared fields such as `title`, `description`, `status: open`, `due_date` when known, and `priority` when the rubric supports it. Include sanitized evidence in an existing notes/description field, and link to the meeting analysis and matching plan only when those relationships are allowed. Update a task's status only with meeting evidence and `task_policy` permission. A failed write or readback leaves status unknown. No task or report recommends contacting or evaluating a person.

## 4. Report and verify

Rewrite the combined report file **as a whole** on rerun, using an owner-only location under the recording's private working folder, or the operator's private working folder for text-only input. A supplied report path is acceptable only if its directory is owner-only and verified with `stat`; otherwise use that private working folder. Do not write beside an original in an unverified directory. Keep all report text anonymous. Sections: Summary, Decisions, Action items, Open questions, Topics and per-topic reads, Research, Graph reconciliation, Tasks, Risks/blockers, Repo signal, Transcription profile, PII inventory counts, and Preservation. Use `_None._` for empty sections. For multiple sessions, repeat sections under `Meeting N of M (segment-N)`.

On rerun, update an existing stored record only through its existing fields. For each array, inspect the live reducer policy before writing; if replacement is unsupported or unreadable, stop that field write and report it. Read back every stored field and relationship after a write. A success code alone does not establish persistence. Do not claim that a report-only profile or topic read is a stored record. Report the resulting IDs, grade, preservation status, incomplete work, and private report path without exposing raw speech.
