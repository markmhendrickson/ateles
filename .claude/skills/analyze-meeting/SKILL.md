---
name: analyze-meeting
description: "General-purpose meeting analysis. Reads a transcript (file path, transcription entity, or pasted text), extracts a structured analysis (summary, decisions, action items, open questions), persists records to Neotoma (meeting_analysis, task, recap_message, proposed_github_issue), looks up the corresponding Google Calendar event by recording time to resolve participant emails and store a linked calendar_event entity, (opt-in via --recap) drafts recap messages per participant (email via Gmail when address is known, otherwise generic message text), and (opt-in) opens public follow-up issues in relevant repos with PII scrubbed. Recap drafting is off by default; without --recap no recap_message is created and no Gmail draft is staged. Designed to be auto-invoked by /record_meeting on stop, but also runs standalone."
triggers:
  - analyze meeting
  - analyze this meeting
  - meeting analysis
  - meeting recap
  - /analyze-meeting
user_invocable: true
entity_id: ent_c6077840664ee87ae30b7922
---

# Analyze Meeting

Produce a structured, actionable analysis of a meeting transcript and stage all follow-ups (Neotoma tasks, proposed public issues). Recap messages are drafted only on request (see Step 5). Complement to [`analyze-neotoma-feedback`](../analyze-neotoma-feedback/SKILL.md): that skill is Neotoma-customer-development-specific; this one handles any meeting type and focuses on follow-through rather than positioning analysis.

When both skills fire on the same transcript (typical for a Neotoma evaluator call), this skill produces the operational follow-up; `analyze-neotoma-feedback` produces the customer-development analysis. They do not duplicate each other — they are linked via shared `transcription` and `contact` entities.

## When to use

- Auto-invoked by [`record-meeting`](../record_meeting/SKILL.md) after a successful stop+transcribe.
- Invoked manually with `/analyze-meeting <source>` for an existing transcript on disk or a Neotoma `transcription` entity id.
- Skip silently when the transcript is empty, was clearly not a meeting (e.g. solo voice memo without action content), or when `RECORD_MEETING_AUTO_ANALYZE_MEETING=0` is set in env.

## Invocation

```
/analyze-meeting <source>
/analyze-meeting <source> --open-issues          # open real GH issues instead of staging drafts
/analyze-meeting <source> --recap                # ALSO draft recap messages per participant (off by default)
/analyze-meeting <source> --participants "Alice <alice@x>, Bob <bob@y>"
```

`<source>` is auto-detected:
- **Absolute file path** (exists on disk) — read the file. Handles transcripts produced by `transcribe_audio.py`, including `last_meeting_transcription.txt`.
- **Neotoma entity reference** — a `transcription` entity id, or a name / canonical identifier resolvable to a transcription via `retrieve_entity_by_identifier`.
- **Raw pasted text** — anything that doesn't match the above.

Flags:
- `--open-issues` — actually open public issues in relevant repos via the GitHub MCP. Default is **off**: issues are staged as `proposed_github_issue` entities in Neotoma and written to the local report only. Same effect as setting `MEETING_ANALYSIS_OPEN_GH_ISSUES=1` in env.
- `--recap` — draft recap messages per participant (email when address is known, otherwise generic message text). Default is **off**: no recap is drafted and no Gmail draft is staged. Same effect as setting `MEETING_ANALYSIS_RECAP=1` in env. Without this flag, Step 5 and Step 8 are skipped entirely and no `recap_message` entities are created.
- `--participants` — comma-separated `Name <email>` overrides when speaker labels in the transcript are unreliable (diarization missed names, etc.).

## Person-data checks (run before any attendee is stored or any participant is linked)

See CLAUDE.md "People-data processing" and the "Data minimization" section below. Storing a calendar attendee or linking a meeting to a person is processing under RGPD Art. 6(1)(f) legitimate interest, which is purpose-bound to the operator's actual relationships. Two checks gate it. Both run BEFORE the store, and both fail closed: when a step cannot be confirmed, treat it as failed.

**Relationship and objection, as used by both checks.** An entity *records a relationship to the operator* when it carries a relationship or context field, or a linked prior interaction (an earlier meeting, email thread, task or commitment); a stub holding only a name or an email does not count. An entity *carries an objection or stop-tracking marker* when it records that the person asked not to be tracked, objected to processing, or asked what is held about them.

**ELIGIBILITY CHECK (calendar attendees).** An attendee is ELIGIBLE only if:
- (a) it is the operator, OR
- (b) it resolves to an existing `contact` / `person` entity by an exact email or other exact identifier match (a name-only or fuzzy match does not count), AND that entity records a relationship to the operator, AND it carries no objection or stop-tracking marker.

Run it in Step 1.4, BEFORE the `calendar_event` is stored and before any attendee email is cross-referenced onto a participant. Only eligible attendees' names and emails are stored in the `calendar_event` `attendees` or used anywhere else. For every other attendee store nothing, and record only a count in the report: `N other attendees, not stored: no recorded relationship`. Never put an ineligible attendee's name or email in the analysis, the `meeting_analysis` entity, tasks, recap drafts, issue drafts or the reply. An attendee with an objection marker is also surfaced to the operator (Step 11), by role label, not by name.

**CONTACT-LINK CHECK (participants).** Before creating any `REFERS_TO` edge from a `transcription` or the `meeting_analysis` to a `contact` / `person`, confirm in order:
1. The participant resolved by an exact identifier — email, phone, or an existing speaker mapping — not by a first name or a diarization label alone.
2. The resolved entity records a relationship to the operator.
3. The entity carries no objection or stop-tracking marker.

If any step fails: do NOT create the edge, and do NOT create a new `contact` for that participant. List the participant in the report as `not linked: <reason>` (`no exact identifier`, `no recorded relationship`, or `objection recorded`), identified by a role or diarization label (`Speaker 2`, `an evaluator`), never by name. Surface an objection to the operator (Step 11) and do not enrich that entity further. A participant who passes is LINKED and still gets only the minimized facts the "Data minimization" section allows.

**REUSE CHECK (retrieved records).** A record retrieved rather than created by this run may predate these checks. Before any edge is created to it, its id is recorded on the analysis, or its content is copied into a field, READ it and run the check its type needs:

| Retrieved record | Person data in it | Passes when |
|---|---|---|
| `calendar_event` (by `calendar_event_id`) | `attendees` | every stored attendee passes the ELIGIBILITY CHECK today |
| `contact` / `person` (participant, task owner, recap recipient, or a Step 1.6 match that is an individual) | the entity itself | the CONTACT-LINK CHECK passes |
| prior `meeting_analysis` (Step 1.6 thread) | `participant_names`, `participant_contact_entity_ids`, `action_items_theirs.person`, `decisions.who`, `risks_or_blockers.raised_by` | every named person is the operator, a role label, or passes the CONTACT-LINK CHECK today; no field holds a current withheld-set item |
| existing `task` reused to avoid a duplicate, `dispute_note`, `plan`, organization or matter entity (Step 1.6) | any field naming an individual (a sole trader's org name, an owner, a description) | the same as a prior `meeting_analysis` |
| `transcription` (the source) | the raw transcript | exempt: it IS the source record and the opaque provenance reference (below); linking to it adds no person data to it. Its existing speaker-to-`contact` edges are not reused; new ones need the CONTACT-LINK CHECK |

When a record FAILS, or its person fields cannot be read (retrieval error, partial or truncated read, unknown shape): do NOT link it, do NOT copy from it, and do NOT edit or delete it. For a `calendar_event`, leave `calendar_event_entity_id` null and write `_Calendar: matched event not linked: stored attendee data predates the checks._` in the report; for any other record write `_<entity type> not linked: stored person data predates the checks._`. List each such entity id (an opaque id, never its title) on the report's `Objections and exceptions surfaced to the operator` line and in the Step 11 reply, so the operator can repair it.

An unlinked participant's contributions may still be analysed (decisions, action items, risks), but are attributed by the same role label everywhere: the report, the `meeting_analysis` fields, tasks, recap drafts and issue drafts. Behaviour for eligible attendees and linked participants is unchanged.

### Withheld set and redaction pass (every free-text field)

The two checks above exclude people; free text can carry them back in. A calendar title, a quote or a summary can still name someone the checks excluded. One set and one pass close that path.

**WITHHELD SET.** Build it in Step 1, from the results of both checks, and keep it in working memory only (never store it, never print it). It holds every identifier of every ineligible attendee and every unlinked participant: full names, first names, surnames, nicknames, speaker labels that carry a name (`[Alice]`), email addresses, email local parts (`alice.r`), phone numbers, an email or web domain when it identifies one person (a personal domain, not a shared employer domain), and an organization name, user handle or repository owner that identifies one person (a sole trader named after them, `github.com/<their handle>`). A `--participants` value naming an unlinked participant adds its name and email too. A LINKED participant, an eligible attendee and the operator are never in the set.

**REDACTION PASS.** Run it on EVERY field in the table below, after the field's text is generated or copied and BEFORE it is written to the report, stored in Neotoma, staged as a draft or put in the reply. Fail closed: a field that was not passed is not written.
- Replace each occurrence of a withheld-set item with that person's role label (`an evaluator`, `Speaker 2`, `an attendee`), inside longer text too (an email inside a quote, a first name inside a title). Matching compares NORMALIZED forms, never raw text, per the MATCHING RULE below.
- A field that contains nothing but an excluded identifier (a path, file name or slug) is replaced by the opaque reference (below), not by a role label.
- A quote that cannot be redacted without changing its meaning is not stored verbatim: store a paraphrase attributed to the role label, marked `paraphrase: …`.
- The calendar title is stored and shown only after the pass. When the title is mostly names (for example `Alice / Mark sync`), use a neutral title: `<meeting type> on YYYY-MM-DD`.
- Count the fields checked and the fields in which anything was replaced or paraphrased, and write in the report header: `**Redaction pass:** N fields checked, M replaced`. A report without this line means the pass did not run.

**MATCHING RULE.** Normalize every field's text and every withheld-set item the same way, in this order, then match the normalized forms:

| # | Normalization | Defeats |
|---|---|---|
| 1 | Decode percent escapes (`%40`), HTML entities (`&#64;`, `&amp;`) and `\uXXXX` escapes, repeatedly until the text stops changing; at most 8 rounds | encoded and doubly encoded forms |
| 2 | Unicode NFKC | full-width letters, ligatures, compatibility forms |
| 3 | Remove zero-width, bidi-control, soft-hyphen and other control/format characters (Unicode Cc, Cf) | an invisible character inside a name |
| 4 | Case-fold | case |
| 5 | NFD, drop combining marks, NFC | accents present in one form and absent in the other |
| 6 | Map homoglyphs that NFKC keeps (Cyrillic or Greek letters shaped like Latin) to Latin | look-alike letters |
| 7 | Email: drop a `+tag` from the local part, and drop dots, hyphens and underscores in it | `a.lice+x@`, `a_lice@` |
| 8 | Separators: turn every run of spaces, dots, hyphens, underscores, plus signs, slashes and other punctuation into one space | `Alice-Robinson`, `Alice_R` |

Match each normalized item on word boundaries in the normalized text. ALSO match, for every item of four or more letters, its separator-free form against the separator-free text (`a l i c e`, `A.L.I.C.E`, `alicerobinson`). A false match over-redacts, which is the safe direction. Keep a map from normalized offsets back to the ORIGINAL text, and replace the smallest original span covering each match with the role label; when the map cannot place a match, treat the whole field as matched and store the role-label paraphrase.

**Fail closed.** If a field does not reach a stable form within 8 decode rounds, or holds text the pass cannot interpret (an unknown or invalid encoding, binary, mixed scripts it cannot map), the field is NOT stored or written verbatim: store a role-label paraphrase, or omit it (empty value), and add `Redaction pass: field not stored (could not normalize)` to the report. A field over 100,000 characters is treated the same way.

**OPAQUE PROVENANCE REFERENCE.** File names, directory names and calendar titles can carry a withheld name (a transcript saved as `alice-call.txt`), so no stored or written path, slug, key or identifier is built from them. Use one opaque reference, `<ref>`:
- the `transcription` entity id when one is linked; otherwise
- `sha256:<hex>` of the UTF-8 string `<absolute transcript path>\n<file mtime, ISO 8601 UTC>`; for pasted text, of the text itself.

`<ref>` and its first 12 hex characters `<ref12>` (for an entity id, the sha256 of the id) are what Neotoma and every file path receive. Source lookup stays possible: the report's `**Source path (operator-private):**` line holds the real path, and it is the only place it is written. That report is a local file, never attached to a `store`, a draft or an issue, and it is not stored in Neotoma.

| Field (report / entity) | Where it is written |
|---|---|
| Report title (`# Meeting Analysis: <short title>`) and `meeting_analysis.title` | Step 6, Step 7 |
| Calendar title: report `**Calendar event:**` line and `calendar_event.title` | Step 1.4, Step 6, Step 7 |
| Report header lines (`**Participants:**`, `**Source:**`, `**Person-data checks:**`) and `participant_names` | Step 6, Step 7 |
| Summary bullets and `summary_bullets` | Step 6, Step 7 |
| Decisions (`what`, `who`, `quote`) and `decisions` | Step 6, Step 7 |
| Action items mine, theirs, joint (`person`, `description`) and `action_items_*` | Step 6, Step 7 |
| Each `task.description` and the report's follow-up tasks | Step 6, Step 7 |
| Open questions and `open_questions` | Step 6, Step 7 |
| Topics (`topic`, `synthesis`) and `topics` | Step 6, Step 7 |
| Risks / blockers (`risk`, `raised_by`, `quote`) and `risks_or_blockers` | Step 6, Step 7 |
| Repo / project signal and `repo_signal` | Step 6, Step 7 |
| Issue drafts: title, body, and the private verbatim citation (report `Backed by` line, `proposed_github_issue.title`, `body_scrubbed`, `backed_by_quote`) | Step 4, Step 6, Step 7, Step 9 |
| Recap subject and body (`recap_message.subject`, `body`, Gmail draft) | Step 5, Step 6, Step 7, Step 8 |
| Person-data checks section and `person_data_checks.not_linked` labels | Step 6, Step 7 |
| PII inventory (report section and `pii_inventory`) | Step 6, Step 7 |
| `data_source` text (holds `<ref>`, never a path) | Step 7 |
| Meeting-type explanation (when `other` or ambiguous) and report notes (`Out-of-scope repo mentioned: <name>`, calendar notes) | Step 1.5, Step 4, Step 6 |
| `delivery_status` / `open_error` reasons (an error class, never the raw tool message, which can echo an address) | Step 5, Step 8, Step 9 |
| The stored user `agent_message` (a `--participants` value), the assistant `agent_message`, and a `conversation` title set by this run | Step 7, Step 10 |
| The reply: headline, action-item list, issue lines, and the Neotoma display (an entity that failed a check is shown by type and id only, never its name or title) | Step 11 |

Paths, keys and identifiers use the OPAQUE PROVENANCE REFERENCE instead of the pass:

| Field | Value |
|---|---|
| `meeting_analysis.source_reference`, report `**Source:**` line | `<ref>` |
| `meeting_analysis.report_path`, the report file name, the reply's report path | `data/imports/audio/<YYYY-MM-DD>_<ref12>_meeting_analysis.md` under the repo root (Step 6); never the transcript's directory, whose name can also carry a person's name |
| `meeting-…` idempotency key, and any `canonical_name` or identifier derived for a stored entity | `meeting-<ref12>`; other identifiers are derived from fields already through the pass |
| The raw transcript attached to the `store` | not attached when the withheld set is non-empty (the `transcription` entity or the private source path keeps it); when attached, under the file name `<ref12>.txt` |
| Report `**Source path (operator-private):**` | the real path; exempt because the report is local and never stored or sent |
| Completion marker beside a file transcript (Step 6) | named after the transcript's existing stem, content `Analysis written: <ref12>` only; exempt because it is local, holds no analysis and is never stored or sent |

The pass is in addition to Step 3's scrub for public issues, not a replacement: Step 3 removes every name from a public body; this pass removes withheld-set identifiers from every field, private ones included.

**Worked examples (synthetic names).** The operator meets Dana (LINKED), and the calendar lists Alice (ineligible: no recorded relationship). Speaker 2 in the transcript is unlinked.
- Calendar title `Alice / Mark: pricing` → stored and shown as `an attendee / Mark: pricing`; title `Alice + Mark` → neutral `partner_call on 2026-01-15`.
- Speaker 2 is quoted by a speaker label `[Bob]: "we'll ship Friday"` → decision `who: Speaker 2`, quote `"we'll ship Friday"`.
- Quote `"send it to alice@example.com"` → `"send it to an attendee"`; if the address is the point of the quote, store `paraphrase: an attendee asked for the file by email`.
- A first name alone, `"Alice thinks it's too expensive"` → `"an attendee thinks it's too expensive"`.
- Speaker label `[Bob]` in a risk's `raised_by` → `Speaker 2`.
- `"Dana will send the contract"` → unchanged: Dana is LINKED and not in the set; `dana@example.org` in a linked recap header stays as written.
- Percent-encoded email in a calendar title, `Call w/ alice%40example.com` → `Call w/ an attendee`.
- Full-width letters, `ＡＬＩＣＥ approved it` → `an attendee approved it` (NFKC).
- Accents removed, the set holds `Zoë Quint` (synthetic) and the quote says `Zoe Quint said no` → `an evaluator said no`.
- Dots and a plus tag, `a.lice.r+news@example.com` in a quote → `an attendee` (matches the set's `alice.r@example.com`).
- A zero-width space (U+200B) inside a name, written `Al<U+200B>ice` → `an attendee`.
- Doubly encoded, `Alice%2520R` (decodes to `Alice%20R`, then `Alice R`) → `an attendee`.
- A transcript file named `alice-call-2026-01-15.txt` → `source_reference: sha256:…`, report at `data/imports/audio/2026-01-15_<ref12>_meeting_analysis.md`.
- A field still changing after 8 decode rounds → not stored; the report notes `Redaction pass: field not stored (could not normalize)`.
In this example the report header reads `**Redaction pass:** 23 fields checked, 4 replaced` (counts illustrative).

## Step 1: Resolve source + identify participants

1. Resolve the source per the input modes above. Capture raw transcript text.
2. Resolve associated `transcription` entity (when the source is a file produced by `transcribe_audio.py`, search Neotoma by `audio_file_path` per `is_already_transcribed` in `execution/scripts/transcribe_audio.py`). Reuse if present; otherwise note that no `transcription` entity is linked (skill still proceeds — meeting_analysis stands alone).
3. **Identify participants:**
   - Speaker labels in diarized transcripts (`[Speaker 1]`, `[Mark]`, `[System]`/`[Mic]`).
   - Name mentions in transcript ("Thanks, Alice"), salutations, sign-offs.
   - Honor `--participants` flag overrides.
   - For each non-`Mark` participant, resolve via `retrieve_entity_by_identifier` against `contact` / `person`. Capture `entity_id` and `email` when present.
   - Run the **CONTACT-LINK CHECK** (Person-data checks above) on each resolved participant, and mark it LINKED or `not linked: <reason>`. Only LINKED participants are named, linked or written to a `contact` in later steps; the rest are referred to by role label. Re-run the check for any participant whose identifier is completed in step 4.
4. **Resolve missing emails via Google Calendar** (run after step 3, before moving on):
   - Determine the recording timestamp from the transcript source file's mtime or filename (format `YYYY-MM-DD-HHMMSS`).
   - Use `gws calendar events list --timezone Europe/Madrid` to fetch events within a ±90-minute window around that timestamp. Pick the best-matching event (title overlap with transcript topics, attendee names matching identified participants, or timing overlap). Matching the event is not storing it: names used to pick the event are not retained.
   - If a match is found:
     - Extract attendee names and emails from the calendar event, in working memory only.
     - Run the **ELIGIBILITY CHECK** (Person-data checks above) on every attendee. Discard the names and emails of attendees who are not eligible; keep only their count.
     - Cross-reference eligible attendees only with participants identified in step 3: update any participant whose email was previously unknown, then re-run the CONTACT-LINK CHECK for that participant.
     - If a `calendar_event` with this `calendar_event_id` is already stored, do not store or edit it: run the REUSE CHECK (Person-data checks above) and link it only if it passes.
     - Otherwise store a `calendar_event` entity in Neotoma (fields: `title` after the REDACTION PASS, `start_time`, `end_time`, `attendees` as array of `{ name, email }` holding **eligible attendees only**; `calendar_event_id` = the API event `id`, never `iCalUID`, which can embed an organizer's address). Link it to the `meeting_analysis` via `REFERS_TO` in the Step 7 store.
     - Record `calendar_event_entity_id` on the `meeting_analysis` only for an event stored by this run or one that passed the REUSE CHECK.
     - If no attendee is eligible besides the operator, treat it as a missing match: do not store the `calendar_event`, set `calendar_event_entity_id` to null, and note `_Calendar: matched event not stored — no attendee besides the operator is eligible._` in the report.
   - If no calendar match is found: note `_Calendar: no matching event found._` in the report and proceed without it.
5. **Classify meeting type** based on participants + content. Pick one:
   - `customer_call` — external customer/evaluator/prospect call (Neotoma or other product feedback).
   - `partner_call` — external partner or vendor.
   - `1_on_1` — peer / advisor / mentor / friend conversation.
   - `internal` — multi-party Mark-internal meeting (rare; flag explicitly).
   - `interview` — Mark interviewing or being interviewed.
   - `other` — anything else; explain.

If classification is ambiguous, pick the most defensible and explain in the report. Do not refuse.

6. **Resolve the meeting's SUBSTANTIVE entities against Neotoma (required — run before Step 2 composition):** a transcript's real subject is rarely in the invoking text ("transcribe and analyze"); it is in the *content*. Before composing any analysis, extract the substantive entities the meeting is *about* — not just its participants — and look each up in Neotoma so the analysis is written against existing memory, not from scratch. For each of these that appears in the transcript, run `retrieve_entity_by_identifier` (concrete names) or `retrieve_entities` (topical search):
   - **Organizations / vendors / builders / counterparties** named or alluded to (e.g. a contractor, a company, a firm).
   - **Ongoing disputes, claims, projects, or matters** the meeting advances (search by topic + any proper noun: property address, product, matter name).
   - **Properties, assets, or locations** central to the discussion.
   - **Prior meetings / transcriptions / dispute_notes / plans** on the same matter (topical search), so this analysis links into an existing thread instead of forking a parallel one.

   Use the matches to (a) reuse existing entity_ids and link into them via `REFERS_TO`, each only after it passes the REUSE CHECK (Person-data checks above); search terms taken from the transcript are not stored, (b) name entities correctly instead of as generic stand-ins ("the builder" → the actual org), and (c) reconcile your findings against what memory already records (open questions already owned, prescriptions/deadlines already tracked, commitments already logged). **Do NOT treat the source-file dedup lookup (Step 1.2) or participant resolution (Step 1.3) as satisfying this step — those find the recording and the people, not the matter.** If nothing matches, note it and proceed; but the lookup is not optional.

## Step 2: Extract structured analysis

Read the full transcript. Extract the following with verbatim quotes from the transcript where possible (never invent quotes — paraphrase is labeled `paraphrase: …`):

1. **Summary** — 3–5 bullets capturing why the meeting happened, what was discussed, and the outcome.
2. **Decisions made** — short list. Each decision: what was decided + who decided + verbatim quote when present.
3. **Action items**, split three ways:
   - **Mine** — things Mark committed to. Each item: description, target date if mentioned, related repo / project if relevant.
   - **Theirs** — things a participant committed to. Each item: who, description, target date if mentioned.
   - **Joint / TBD** — items raised but unowned.
4. **Open questions** — questions left unresolved that need a future answer (mine, theirs, or shared).
5. **Topics + key threads** — short list of topics with one-line synthesis each. Useful for searching and clustering across meetings.
6. **Risks / blockers raised** — anything either party flagged as a concern or blocker.
7. **Repo / project signal** — extracted mentions of repos, products, or projects (e.g. `neotoma`, `ateles`, `markmhendrickson.com`, named features). For each: which action items or open questions relate to it; whether the related work belongs in a public issue (see Step 4).
8. **PII inventory** — names, emails, phone numbers, employer references, internal project names, customer names, or anything else that should be scrubbed before going public. Build this list explicitly — it drives Step 3.

If a section has no signal, render it as an explicit `_None._` marker rather than omitting it, so the report shape stays stable across meetings.

### Data minimization (RGPD legitimate-interest discipline)

See CLAUDE.md "People-data processing". Neotoma's storage of meeting participants and transcripts runs under RGPD Art. 6(1)(f) legitimate interest, **not** the household exemption, because the data drives professional action. When extracting people into durable `contact`/`person` profiles:

- Extract into a durable profile only a participant who passed the CONTACT-LINK CHECK (Person-data checks above); never build a profile on someone with no recorded relationship to the operator.
- Keep relationship-relevant facts (role, context, commitments, follow-ups).
- Do NOT persist incidental Art. 9 sensitive disclosures (health, finances, family situations, political/religious views) into contact profiles unless directly relevant to a stored task — summarize rather than store verbatim when a sensitive detail is incidental.

This governs what **enters** the graph (inbound). It is in addition to Step 3's PII scrubbing, which governs what **leaves** for public issues (outbound). The two are complementary, not duplicative.

## Step 3: PII scrubbing rules (for public issue drafts only)

Any text destined for a public GitHub issue MUST be scrubbed:

- **Names → roles.** Replace participant names with role labels (`an evaluator`, `a partner`, `a customer at a Series-B fintech`). Never use a real name in a public issue body unless the participant is a public-facing collaborator on that repo AND has clearly consented in the conversation (e.g. an OSS contributor offering to file the issue themselves).
- **Emails / phone numbers → removed.** Strip entirely; do not replace with `[redacted]` mid-sentence — rewrite the sentence.
- **Employer / customer names → generalized.** "Acme Corp asked …" → "An evaluator asked …".
- **Internal product / project names → check carefully.** If a name appears in the public site (`../neotoma/frontend/src/site/site_data.ts`, `../personal/websites/*`) or has been published in a blog post / tweet, it's public; otherwise generalize.
- **Verbatim quotes → reframed.** Quotes from non-public participants are reframed as observations ("Users on the evaluator track report friction around X") rather than quoted with attribution.
- **Internal URLs / paths → removed.** Strip absolute paths, internal dashboard links, prod URLs that aren't public.

If a proposed issue cannot be cleanly scrubbed (e.g. the bug is fundamentally a story about one named user's setup), demote it from `proposed_github_issue` to a Mark-internal `task` and note why in the report.

## Step 4: Derive proposed public issues

Public issues are not generated by default for every action item — they are generated only when:
1. The action item maps to a specific repo (from Step 2 #7).
2. The work makes sense to track in public (bug, feature request, doc gap, comparison page idea, etc.).
3. After PII scrubbing, the issue body still conveys the actual problem.

For each proposed issue capture:
- **Repo**: `<owner>/<repo>` — must match the allowlist below. Skip if no confident repo match.
- **Title**: short, problem-statement-first ("FAQ entry: difference between Neotoma and Mem0", not "Alice asked about Mem0").
- **Labels**: best-guess based on issue kind (`bug`, `enhancement`, `docs`, `discussion`).
- **Body**: scrubbed per Step 3. Must include:
   - One-paragraph context (why this matters).
   - Specific ask or expected behavior.
   - Acceptance criteria when concrete.
   - Source attribution: `Surfaced in a meeting on YYYY-MM-DD; participants and direct quotes recorded privately.` — never link the recording or transcript publicly.
- **Backed by**: which action item / open question / decision; verbatim transcript quote (kept in Neotoma entity, NOT in the issue body).
- **Confidence**: `high` (concrete bug or explicit feature ask), `medium` (implied), `low` (speculative — usually demote to task instead).

**Repo routing** (default — override via `MEETING_ANALYSIS_ALLOWED_REPOS` env, comma-separated `owner/repo`):
- **`markmhendrickson/ateles`** — default repo for all issues unless a more specific match applies. Use for swarm tooling, skills, daemon work, and anything that doesn't clearly belong elsewhere.
- **`markmhendrickson/neotoma`** — use when the issue is specifically about Neotoma: its MCP, schema, API, product behaviour, data model, or SDK.

When the signal from Step 2 #7 points clearly to Neotoma, route there; otherwise default to `ateles`. Do not create issues for repos outside this list — note them in the report as `_Out-of-scope repo mentioned: <name> — no issue staged._`.

## Step 5: Draft recap messages (opt-in — only when `--recap` / `MEETING_ANALYSIS_RECAP=1`)

**Skipped by default.** Recap messages are NOT drafted unless the user explicitly opts in with the `--recap` flag or `MEETING_ANALYSIS_RECAP=1` in env. When neither is set, skip this entire step: create no `recap_message` entities, stage no Gmail draft, and render `## Recap messages` in the report as `_Not drafted (pass --recap to draft)._`. If the user later asks for a recap, re-run with `--recap` or draft on request.

When `--recap` is active, for each LINKED external participant produce one recap. Unlinked participants and ineligible attendees get no recap, and their names and emails appear in no recap body. The format depends on whether their email address is known:

**When email is known** (resolved from Neotoma `contact`, transcript, or an eligible Google Calendar attendee in Step 1):
- Draft a **recap email** with:
  - **Subject**: `Recap: <short meeting topic>` or `Following up on <topic>`.
  - **Greeting**: first name.
  - **Recap paragraph**: 2–4 sentences capturing the gist of the conversation.
  - **Decisions / next steps** (when any): short bulleted list.
  - **My action items**: short bulleted list, with target dates when committed.
  - **Their action items**: short bulleted list, framed as `Just to capture what you mentioned: …`. Soft — never demanding.
  - **Issue links**: only when issues were actually opened (`--open-issues` mode). Omit when still drafts.
  - **Sign-off**: `Mark` (or `Best, Mark`).
- Stage in Gmail: use `gws gmail draft create` (per the `Always use GWS CLI for Gmail` rule). On failure, record the reason in `recap_message.delivery_status` and continue.

**When email is not known**:
- Draft a **generic recap message** — same content structure as above, but without subject line or email greeting formality. Format it as plain conversational text suitable for sending via Messages, WhatsApp, or any other channel.
- Do **not** attempt Gmail staging. Set `recap_message.delivery_channel` to `message` and `delivery_status` to `pending_manual_send`.

In both cases, group participants from the same organization into a single recap when natural; otherwise one per participant.

Tone matches the meeting tone: warm and direct, no corporate filler. Never invent commitments. Frame tentative items as `Happy to look at X next week if useful`.

Each recap is stored in Neotoma as a `recap_message` entity (not `email_draft`) with fields: `to_name`, `to_email` (or null), `format` (`email` | `message`), `subject` (email only), `body`, `participant_contact_entity_id`, `delivery_channel` (`gmail` | `message`), `delivery_status` (`staged` | `failed:<reason>` | `pending_manual_send`), `gmail_draft_id` (when staged).

## Step 6: Write the report

Output location, for every source type: `data/imports/audio/<YYYY-MM-DD>_<ref12>_meeting_analysis.md` under the repo root.

For a file source, ALSO write a completion marker at `<transcript_dir>/<transcript_stem>_meeting_analysis.md`, the sidecar the recording watchers (piculet, cyphorhinus) check to report that analysis is complete. Its only content is `Analysis written: <ref12>`: no title, path, name or analysis text. The marker's name repeats a file name already on that disk, it is never stored in Neotoma, attached, sent or put in the reply.

The path never uses the transcript's directory, its stem or a title (`<ref12>`: OPAQUE PROVENANCE REFERENCE, Person-data checks above).

Template:

```markdown
# Meeting Analysis: <short title>

**Date:** YYYY-MM-DD
**Meeting type:** customer_call | partner_call | 1_on_1 | internal | interview | other
**Source:** <ref>
**Source path (operator-private):** <real transcript path, or `_none_`>
**Transcription entity:** ent_… (or `_not linked_`)
**Calendar event:** <title> @ <start_time> (ent_… or `_not found_`)
**Participants:** Name <email or _unknown_> (LINKED participants only), <role label> (unlinked), …
**Person-data checks:** attendees stored: N, not stored: M (no recorded relationship); participants linked: X, not linked: Y
**Redaction pass:** N fields checked, M replaced
**Analyst turn:** <conversation_id>:<turn_id>

## Summary

- bullet
- bullet

## Decisions

- <what was decided> — <who> — "<verbatim quote when present>"
- _None._  (when no decisions made)

## Action items

### Mine
- <description> — due: YYYY-MM-DD (or `unspecified`) — repo: <owner/repo> (or `none`)

### Theirs
- <person, or role label when not linked>: <description> — due: YYYY-MM-DD (or `unspecified`)

### Joint / TBD
- <description>

## Open questions

- <question> — owner: mine | theirs | shared

## Topics

- <topic> — <one-line synthesis>

## Risks / blockers

- <risk> — raised by: <person> — "<quote>"

## Repo / project signal

- <repo or project> — related items: <bullet refs above> — public-issue candidate: yes | no | demoted (<reason>)

## Proposed public issues

One entry per proposed issue. If none warranted, render `_None._`.

- **<owner/repo>** — `<labels>` — confidence: <high|medium|low>
  - Title: <title>
  - Body:
    > <scrubbed body, multi-line>
  - Backed by: action item / open question reference + verbatim quote (private, kept in Neotoma entity not in this rendered body)

## Recap messages

Rendered only when `--recap` was passed. Otherwise render `_Not drafted (pass --recap to draft)._`.

One block per participant (or participant group).

- **To:** Name <email or _no email — send via message_> — format: email | message
  - Subject: <subject> (email only)
  - Body:
    > <full recap body>
  - Delivery: <gmail:<draft_id> | pending_manual_send | failed:<reason>>

## Person-data checks

- Calendar attendees: N stored (eligible), M other attendees, not stored: no recorded relationship
- Participants linked: <names of LINKED participants>
- Not linked: <role label>: <no exact identifier | no recorded relationship | objection recorded> (one line each)
- Not linked (predates the checks): <`_Calendar: matched event not linked: stored attendee data predates the checks._` and one line per other record, or `_None._`>
- Redaction notes: <`Redaction pass: field not stored (could not normalize)` per field, or `_None._`>
- Objections and exceptions surfaced to the operator: <role labels for objections; entity ids of records not linked under the REUSE CHECK; or `_None._`>

## PII inventory (private)

- Names: <list — LINKED participants and eligible attendees only; others by role label>
- Emails: <list — LINKED participants and eligible attendees only>
- Other sensitive: <list>

## Follow-up tasks (Mark-internal)

- <task> — due: YYYY-MM-DD (or `unspecified`) — links to: <repo, contact, etc.>
```

Sections with no content render as `_None._` rather than being omitted.

## Step 7: Persist to Neotoma (same turn)

Follow Neotoma MCP turn lifecycle and `[PROVENANCE]` rules.

### Entity-type reuse check (before first store in a fresh session)

Before storing, call `list_entity_types` with keywords `meeting`, `task`, `recap`, `issue`, `calendar` to check whether the following types already exist. Reuse exact strings when present; introduce only when missing:

- `meeting_analysis` (this skill's primary output)
- `task` (Mark-internal action items)
- `recap_message` (drafted recap messages — only when `--recap`; email or generic)
- `proposed_github_issue` (drafted public issues)
- `calendar_event` (matched Google Calendar event)
- `contact` (participants — reuse existing LINKED contacts only; never create one, see Person-data checks)

### Retrieve first

- `transcription` by audio_file_path (when source is a file produced by `transcribe_audio.py`).
- `contact` / `person` for each participant by exact identifier (email, phone, existing speaker mapping), to run the CONTACT-LINK CHECK. A name-only hit does not link.
- The **substantive matter entities** resolved in Step 1.6 (org/vendor/counterparty, dispute/claim/project, property/asset, prior meetings/dispute_notes/plans on the same matter) — reuse their entity_ids and `REFERS_TO`-link the `meeting_analysis` into them so the analysis joins the existing thread rather than forking a duplicate.
- `calendar_event` by `calendar_event_id` (when a match was found in Step 1) — if already stored, READ its `attendees` and run the REUSE CHECK; link it only if it passes, never edit or delete it.
- Every other record this run will link or copy from (prior `meeting_analysis`, matter entities, reused `task`, `contact`) — READ it and run the REUSE CHECK first.
- Existing open `task` entities for the same repo/topic — to avoid duplicates (including any already-owned follow-up on the matter surfaced in Step 1.6, so you don't create a parallel task).

### Store

Single `store` (combined entities + relationships) call when batchable. Every free-text field below has been through the REDACTION PASS (Person-data checks above) before it is stored. Entities (typical order):

1. `conversation` — current chat conversation (turn lifecycle); a title set by this run goes through the REDACTION PASS.
2. `agent_message` — current user message, `turn_key: "{conversation_id}:{turn_id}"`.
3. `meeting_analysis` with fields:
   - `title`, `meeting_date`, `meeting_type`
   - `source_type` (file | entity | text)
   - `source_reference` (`<ref>`: the transcription entity id, else `sha256:` of path + mtime — never a path)
   - `report_path` (absolute `data/imports/audio/<YYYY-MM-DD>_<ref12>_meeting_analysis.md` — never built from a directory, file stem or title)
   - `participant_names` (array — LINKED participants by name, others by role label), `participant_contact_entity_ids` (array — LINKED participants only)
   - `person_data_checks` (object: `attendees_stored`, `attendees_not_stored`, `participants_linked`, `participants_not_linked` as counts, and `not_linked` as array of `{ label, reason }` with role labels only)
   - `calendar_event_entity_id` (when stored by this run or passed the REUSE CHECK; otherwise null)
   - `summary_bullets` (array)
   - `decisions` (array of `{ what, who, quote? }`)
   - `action_items_mine` (array of `{ description, due_date?, repo? }`)
   - `action_items_theirs` (array of `{ person, description, due_date? }` — `person` is a role label for an unlinked participant)
   - `action_items_joint` (array of strings)
   - `open_questions` (array of `{ question, owner }`)
   - `topics` (array of `{ topic, synthesis }`)
   - `risks_or_blockers` (array of `{ risk, raised_by, quote? }`)
   - `repo_signal` (array of `{ repo_or_project, related_item_refs, public_issue_candidate }`)
   - `pii_inventory` (object with `names`, `emails`, `other` — names and emails of LINKED participants and eligible attendees only)
   - `data_source` (e.g. `analyze-meeting.skill {timestamp} source=<ref>`)
4. One `task` per Mark action item (no ineligible attendee's or unlinked participant's name or email in `description`; use a role label), with `description`, `due_date`, `status: open`, `source: meeting_analysis`, and a `REFERS_TO` edge to the `meeting_analysis`.
5. One `recap_message` per LINKED participant (or group) — **only when `--recap` was passed** (otherwise create none), with `to_name`, `to_email` (or null), `format` (`email` | `message`), `subject` (email only), `body`, `participant_contact_entity_id`, `delivery_channel` (`gmail` | `message`), `delivery_status` (`staged` | `failed:<reason>` | `pending_manual_send`), `gmail_draft_id` (when staged).
6. One `proposed_github_issue` per drafted issue, with `repo`, `title`, `labels` (array), `body_scrubbed`, `confidence`, `backed_by_quote` (verbatim — private), `opened_url` (null until Step 9 runs).
7. `calendar_event` — store when a match was found and at least one attendee besides the operator passed the ELIGIBILITY CHECK (fields: `title` after the REDACTION PASS, `start_time`, `end_time`, `attendees` holding eligible attendees only, `calendar_event_id`). Skip if already retrieved: a retrieved event is never edited or deleted, and is linked only after the REUSE CHECK.
8. `contact` — never created by this skill. Reuse the entity_ids of LINKED participants only; a participant that failed the CONTACT-LINK CHECK gets no new `contact` (including no stub).

Attach the transcript as a `file_path` on the combined store (if the source is a file) so the raw artifact is preserved per `[PROVENANCE]` — only when the withheld set is empty, under the file name `<ref12>.txt`. Otherwise do not attach it: the `transcription` entity or the private source path keeps it. The report file itself is never attached.

### Relationships

Batch via `relationships` in the same `store` call where possible:

- `PART_OF`: `agent_message` → `conversation`.
- `REFERS_TO`: `agent_message` → `meeting_analysis`.
- `REFERS_TO`: `meeting_analysis` → `transcription` (when linked).
- `REFERS_TO`: `meeting_analysis` → `calendar_event` (when stored by this run, or retrieved and passed the REUSE CHECK).
- `REFERS_TO`: `meeting_analysis` → each Step 1.6 matter entity — only after the REUSE CHECK passed.
- `REFERS_TO`: `meeting_analysis` → each LINKED participant `contact` — only after the CONTACT-LINK CHECK passed; no edge for an unlinked participant. The same check gates any `REFERS_TO` from a `transcription` to a `contact` / `person`.
- `REFERS_TO`: each `task` → `meeting_analysis` (and to the relevant LINKED `contact` when the task is owed to a specific person).
- `REFERS_TO`: each `recap_message` (when `--recap`) → `meeting_analysis` + the LINKED recipient `contact` + the `transcription`.
- `REFERS_TO`: each `proposed_github_issue` → `meeting_analysis` (NOT to `contact` directly, to keep public-issue → person attribution one hop away).

### Idempotency

- Turn idempotency key: `conversation-{conversation_id}-{turn_id}-analyze-meeting-{timestamp_ms}`.
- Per-meeting idempotency key for `meeting_analysis`: `meeting-<ref12>` (OPAQUE PROVENANCE REFERENCE) — prevents duplicate analyses when re-run on the same transcript.

## Step 8: Deliver recap messages (opt-in — only when `--recap`)

**Skipped by default.** Runs only when Step 5 drafted recaps (i.e. `--recap` / `MEETING_ANALYSIS_RECAP=1`). When not opted in, there are no `recap_message` entities and this step is a no-op.

For each `recap_message` produced in Step 5:

**Email format** (`delivery_channel: gmail` — participant email is known):
- Run `gws gmail draft create --to "<name> <email>" --subject "<subject>" --body "<body>"` (per the `Always use GWS CLI for Gmail` rule — never use the Gmail MCP directly).
- On success: set `delivery_status: staged`, `gmail_draft_id` to the returned id. Update the stored entity via a narrow `store` call.
- On failure: set `delivery_status: failed:<reason>`. Do not retry within the same turn. Continue with remaining recaps.
- Do not auto-send. Drafts wait in Gmail for explicit user review.

**Message format** (`delivery_channel: message` — no email address):
- No automated delivery. Set `delivery_status: pending_manual_send`.
- Surface the full message body in the report under `## Recap messages` so it can be copied and sent manually (via Messages, WhatsApp, etc.).

## Step 9: Open GitHub issues (opt-in)

Default is **off**. Issues are opened only when:
- `--open-issues` flag is passed, OR
- `MEETING_ANALYSIS_OPEN_GH_ISSUES=1` is set in env.

When opt-in is active, for each `proposed_github_issue`:

- Verify the target repo is in the allowlist (Step 4). Skip silently otherwise.
- Re-verify the body has been scrubbed (no participant names, no emails, no internal URLs). If the body fails the scrub check, demote to task and log a warning.
- Call the GitHub MCP `issue_write` (create) with `owner`, `repo`, `title`, `body`, `labels`. Capture the issue URL.
- Update the `proposed_github_issue` entity's `opened_url` field. When `--recap` was also passed and a recap email is connected to that work item, append the URL to the recap email body's `Issue links` section.
- On failure: leave `opened_url` null and record the error in `open_error`.

When opt-in is **off**: issues stay as drafts. Any recap email (only present under `--recap`) omits issue links (do not promise links that don't exist).

## Step 10: Close the turn

After producing the user-visible reply, store the assistant `agent_message` per the closing-store step of the Neotoma MCP turn lifecycle and link `PART_OF` to the same conversation entity.

## Step 11: Surface to the user

Reply with:
- One-line headline (e.g. `Meeting with Alice and Bob — 3 decisions, 4 of my action items, 2 issue drafts.`), naming LINKED participants only.
- **Person-data checks** — one line: `attendees stored N / not stored M; participants linked X / not linked Y`. When an objection or stop-tracking marker was found, surface it on its own line by role label, stating that enrichment on that entity was stopped. List each record not linked under the REUSE CHECK by entity type and id, so the operator can repair it.
- **My action items** as a short numbered list (max 5) with due dates.
- **Recap messages** — only when `--recap` was passed: one line per message: `→ <Name> — email: <staged|failed> | message: pending_manual_send`. When not opted in, state once: `Recap: not drafted (pass --recap to draft).`
- **Proposed issues** — one line per issue: `<owner/repo>: <title> — <opened-URL | draft>`.
- Absolute report path (the opaque `<YYYY-MM-DD>_<ref12>` file name).
- `meeting_analysis` entity id and a list of created `task` / `recap_message` (when `--recap`) / `proposed_github_issue` entity ids.

Render the `Neotoma` section per the `[COMMUNICATION & DISPLAY]` display rule, listing created and retrieved entities.

## Behavior rules

- **No invented commitments.** Every action item, decision, and quote MUST trace to specific transcript text. Paraphrase is labeled `paraphrase: …`. Never put words in a participant's mouth in the recap email or in a quoted block in the report.
- **Recap is opt-in.** By default the skill drafts NO recap messages and stages NO Gmail draft. Recap drafting happens only when the user passes `--recap` (or sets `MEETING_ANALYSIS_RECAP=1`). Do not draft a recap "to be helpful" when it wasn't requested.
- **PII scrubbing is non-negotiable for public issues.** A `proposed_github_issue` body that still contains a participant name, email, internal URL, or unverbalized internal project name is a bug — demote to task. Better to demote than to leak.
- **Recap messages are never auto-sent.** When drafted (`--recap`), email recaps wait in Gmail Drafts for explicit user review. Generic message recaps are surfaced as copy-paste text only.
- **Email only when address is known.** If a participant's email cannot be resolved from Neotoma, the transcript, or Google Calendar, always fall back to generic message format — never guess an address.
- **Public issues opt-in.** Default is staging, not opening. The skill writes drafts and waits.
- **Reuse contacts.** Never create duplicate `contact` entities for participants who already exist in Neotoma. Use `retrieve_entity_by_identifier` first.
- **Person-data checks gate every write about a person.** No calendar attendee is stored before the ELIGIBILITY CHECK, and no `transcription` or `meeting_analysis` is linked to a person before the CONTACT-LINK CHECK (Person-data checks above). Data excluded by either check is not re-introduced by a later step: not in the report, the `meeting_analysis` fields, task descriptions, recap drafts, issue drafts or the reply. Free text (titles, quotes, citations, summaries) is covered by the REDACTION PASS, which runs on every field in its table before any write, matching normalized forms. A retrieved record is linked or copied from only after the REUSE CHECK, and stored paths and keys use the OPAQUE PROVENANCE REFERENCE, never a file name, directory or title.
- **Stable shape.** Empty sections render as `_None._` in the report AND as empty arrays in the entity, so cross-meeting queries are reliable.
- **Skip silently on empty / non-meeting transcripts.** Short solo voice memos and accidental recordings do not get analysis treatment. The auto-invoke from `/record_meeting` checks for at least one of: ≥2 distinct speakers (when diarization present), ≥200 words, or at least one second-person pronoun followed by a verb of commitment. Otherwise: silent skip.
- **No claims about side effects you didn't perform.** If Gmail staging failed, say so. If issues were not opened (default), say `drafted` not `opened`. If recap wasn't requested, say `not drafted` — never imply a recap exists. The summary line matches reality.
- **Retrieve the matter, not just the recording.** Composing a meeting analysis before resolving the meeting's substantive entities (Step 1.6 — the org/counterparty, the dispute/claim/project, the property, prior meetings on the same matter) against Neotoma is forbidden. The source-file dedup and participant lookups do not satisfy this. Writing an analysis that invents generic stand-ins ("the builder", "a contractor") or forks a parallel task/claim when memory already holds the named entity and its tracked follow-ups is the failure this rule prevents.

## Out of scope

- Drafting recap messages by default — recap is opt-in (`--recap`); without it, the skill produces analysis, tasks, and issue drafts only.
- Sending the recap emails — handled by the user via Gmail review.
- Closing the loop on action items — handled by other workflows (task completion, follow-up meetings).
- Producing the customer-development analysis when the meeting is Neotoma feedback — handled by [`analyze-neotoma-feedback`](../analyze-neotoma-feedback/SKILL.md). Both skills run in parallel when the Neotoma heuristic in [`record_meeting`](../record_meeting/SKILL.md) fires; the two analyses cross-link via the shared `transcription` and `contact` entities.
- Speaker name correction when diarization mislabels — the user can pass `--participants` to override; deeper diarization-repair lives in `transcribe_audio.py`.
