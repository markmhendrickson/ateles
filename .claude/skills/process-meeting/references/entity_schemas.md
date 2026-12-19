# Existing entity contracts for process-meeting version 1

The production Neotoma schema is authoritative. Call `list_entity_types` and `describe_entity_type` for each type before storing; use only fields and relationships present in the active schema. Do not register a new type, add a field, or assume a reducer policy. A failed or partial schema read blocks that record write. Read each write back.

## Stored records

| Existing type | Use | Field limits |
|---|---|---|
| `transcription` | Reuse or create one source-level record; store sanitized text | Use declared `title`, `transcription_text`, `language`, `transcription_date`, `audio_duration_seconds`, `file_size_bytes`, `import_date`, `import_source_file`, `audio_content_sha256`, `audio_file_name`, `original_source_file`, `data_source`, `transcription_engine`, `transcription_model`, `capture_method`, and `consent_basis` only when available and safe. Omit identifying path/name fields; preserve exact originals as private source artifacts. |
| `meeting_analysis` | One unambiguous analysis per session | Use declared `title`, `meeting_date`, `meeting_type`, `source_type`, `source_reference`, `report_path`, `summary_bullets`, `decisions`, `action_items_mine`, `action_items_theirs`, `action_items_joint`, `open_questions`, `topics`, `risks_or_blockers`, `repo_signal`, `pii_inventory`, `data_source`, and `tags` only in their live shapes. |
| `task` | Action items and capture repairs | Use declared `title`, `description`, `status`, `due_date`, `priority`, and notes when present. Match an existing task before creating one. |
| `plan` | Context for tasks and decisions | Correct only declared fields after reading the complete existing value and confirming write semantics. |

Transcription profiles and per-topic reads are **not stored** in version 1. Their content lives in the report text. Persisting them as records is a later version with its own schema review. There is no per-profile or per-topic record identity, upsert, or replace-on-rerun promise.

## Privacy and reruns

Stored values use anonymous `Speaker N` labels and sanitized evidence offsets. Do not populate `participant_names`, `participant_contact_entity_ids`, `calendar_event_entity_id`, or person-bearing values in any field. Do not create a person/contact relationship. The raw source is preserved only as a private artifact. A relations sidecar is sanitized in the owner-only working directory before upload.

For the same source, resolve the existing `transcription` and `meeting_analysis` records before any write. Read all relationship pages and endpoint types; incomplete, unreadable, ambiguous, or person-linked results stop processing. On rerun rewrite the private report as a whole; update existing stored records only through existing declared fields. For arrays, verify the live reducer supports full replacement before writing the complete current value, then read it back. If it does not, leave the field untouched and report the gap. A crash between writes requires source and record lookup plus readback before retry; never infer completion from an idempotency key or success response.

All file-producing commands follow the shared private-root procedure in `SKILL.md` §1. Establish `umask 077`; create and verify owner-only `WORKDIR` and `WORKDIR/tmp` with `mkdir -m 700` and `stat`; set `TMPDIR`, `TEMP`, and `TMP` to the absolute `WORKDIR/tmp` path for each child; and confirm `tempfile.gettempdir()` under the same Python interpreter and environment before transcription. This covers `transcribe_audio.py` in every mode, paired tracks, Whisper and local engines, ffmpeg conversion, chunking, copies, moves, and redirections. Set explicit input/output paths inside `WORKDIR` as well. `transcribe_audio.py --no-store` still writes sidecars beside its input, so place its input copy there. After the run, list both directories, compare process-owned entries in the default temporary location with the pre-run inventory taken with `TMPDIR`, `TEMP`, and `TMP` unset, and stop on a file from this run or uncertain attribution. Inspect raw files only in bounded, redacted excerpts. Delete temporary copies, chunks, intermediate audio, and sidecars after processing unless the operator's preserved-source rule requires them; retained files stay in `WORKDIR`. Never write beside or move an original recording.
