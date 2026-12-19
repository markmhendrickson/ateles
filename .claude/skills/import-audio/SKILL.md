---
name: import-audio
description: "Import and transcribe audio files from Desktop and Voice Memos. Use when user says \"import audio\", \"import audio files\", \"transcribe audio from desktop\", or \"import voice memos\". Can be invoked via /import-audio."
triggers:
  - import audio
  - import audio files
  - transcribe audio from desktop
  - import voice memos
  - import-audio
user_invocable: true
entity_id: ent_f971d8f20a9d26cc15acdf10
---

# Import Audio

Import audio files from Desktop and macOS Voice Memos, transcribe with Whisper, and store transcriptions. Follows data entry and migration rules for locations and storage order.

## When to Use

Use this skill when:
- User says "import audio", "import audio files", "transcribe audio from desktop", or "import voice memos"
- User wants to batch-import and transcribe audio from Desktop or Voice Memos

## Required Documents (load first)

1. **Audio import workflow:** [docs/data_entry_requirements_rules.mdc](docs/data_entry_requirements_rules.mdc) (Audio File Import Workflow)
2. **Storage order:** [docs/neotoma_parquet_migration_rules.mdc](docs/neotoma_parquet_migration_rules.mdc) (Neotoma first, then Parquet if still used)

## Workflow

1. **Scan sources** for audio files (`.wav`, `.mp3`, `.m4a`, `.ogg`, `.flac`, `.aac`, `.wma`, `.mp4`, `.webm`, `.qta`):
   - `~/Desktop`
   - `~/Library/Group Containers/group.com.apple.VoiceMemos.shared/Recordings/` (macOS Voice Memos)
2. **Import** files to `$DATA_DIR/imports/audio/` with timestamped names:
   - Desktop files are **moved**.
   - Voice Memos files are **copied** (system-managed; do not move).
3. **Transcribe** using OpenAI Whisper via `execution/scripts/transcribe_audio.py`, or run the full pipeline with `execution/scripts/import_audio_from_desktop.py`.
4. **Store** transcriptions: Neotoma MCP first per migration rules; if transcriptions still in Parquet, use `$DATA_DIR/transcriptions/transcriptions.parquet` via Parquet MCP.
5. **Offer explicit meeting processing for each successfully transcribed file.** Give the operator or invoking agent the source reference and offer [`/process-meeting <source>`](../process-meeting/SKILL.md). For an explicit lighter fallback, offer [`/analyze-meeting --legacy <source>`](../analyze-meeting/SKILL.md). Do not claim the importer automatically selects either skill; that routing is a later code change. The selected skill handles the non-meeting gate for voice memos, lectures, and ambient recordings. `process-meeting` drafts no outbound messages; the legacy path stages a recap draft only on an express `--recap` request or `MEETING_ANALYSIS_RECAP=1`. Disable analysis per run with `--no-analyze`.
6. **Link continuations**: After all transcriptions are stored, review the batch for recordings that are continuations of each other (same topic, recorded within minutes, or explicitly referencing a previous memo). Create a `continues` relationship between them in Neotoma (earlier → later).
7. **Extract and relate non-person entities only for non-meeting audio.** When a meeting skill is explicitly invoked, that skill owns meeting extraction and relationships; do not run a second extraction pass. With `--no-analyze`, defer meeting extraction until the operator explicitly invokes a meeting skill. For a non-meeting memo, identify places, organizations, topics, tasks, decisions, and feedback without person attribution; resolve existing entities before writing and link the transcription to each non-person entity produced or updated. Never create or update a `person` or `contact`, a person profile or note, or a person-linked `mentions` relationship from this importer. Meeting participant writes belong only to [`process-meeting` Phase 4 and Phase 6b](../process-meeting/SKILL.md), under its relationship and objection checks; the legacy fallback reads existing contacts without writing them.

## Entity Extraction Guidelines

- **People**: do not create, update, or link a `person` or `contact` here, including when a name appears in a transcription. Meeting participant resolution belongs to `process-meeting`; the legacy fallback uses existing contacts read-only.
- **Feedback**: any opinion, reaction, or evaluation of a product/feature in a non-meeting memo. Entity type: `feedback`. Include `subject` (product/feature); do not add a person's name to `source` here.
- **Tasks / to-dos**: anything actionable the speaker intends to do. Entity type: `task`. Mark `status: open`.
- **Decisions**: resolved choices stated as facts ("we decided to…"). Entity type: `decision`.
- **Places**: locations mentioned in context (addresses, named places). Entity type: `place`.
- **Topics / themes**: recurring subjects that don't fit a narrower type. Entity type: `topic`.
- Always search Neotoma first (`retrieve_entities` / `retrieve_entity_by_identifier`) before creating — update existing entities rather than duplicating.
- Relate the transcription to each non-person entity created or updated here: `mcp__mcpsrv_neotoma__create_relationship` with predicate `mentions`.

## Continuation Detection

- Check recording timestamps: files recorded within ~5 minutes of each other from the same session are candidate continuations.
- Check content: does the transcript begin mid-thought, reference "as I was saying", or clearly continue a prior topic?
- When confirmed, create a `continues` relationship: earlier transcription entity → later transcription entity.

## Constraints

- Use `$DATA_DIR/imports/audio/` for imported files; use timestamped filenames.
- **Never move Voice Memos files** — always copy them; the Recordings directory is managed by macOS.
- Store transcriptions in Neotoma first; only then use Parquet if the data type still uses Parquet.
- Prefer `import_audio_from_desktop.py` when running the full workflow from repo root (scans both Desktop and Voice Memos by default).
- To scan a specific source only: `import_audio_from_desktop.py --source ~/Desktop`
- Always perform continuation linking after transcription. Run the non-person extraction in step 7 for non-meeting audio, even when short; a meeting's extraction belongs to the selected meeting skill.
- Analysis is LLM-driven via the selected meeting skill; the old `--analyze` keyword-count flag has been removed.

## Related Rules

- [docs/data_entry_requirements_rules.mdc](docs/data_entry_requirements_rules.mdc) — Audio File Import Workflow
- [docs/neotoma_parquet_migration_rules.mdc](docs/neotoma_parquet_migration_rules.mdc) — Write path (Neotoma first)
