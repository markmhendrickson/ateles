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

See CLAUDE.md "People-data processing" and the "Data minimization" section below. Storing a calendar attendee or linking a meeting to a person is processing under RGPD Art. 6(1)(f) legitimate interest, which is purpose-bound to the operator's actual relationships. Two checks gate it. Both run BEFORE the store. A verified ineligible result blocks storage or linking; an unavailable, unreadable or incomplete check is UNVERIFIED, blocks that person's storage or link, and requires a reported id and retry action.

**Relationship and objection, as used by both checks.** An entity *records a relationship to the operator* only when the record's content states a relationship to the operator (for example a recorded role, organisation relationship or prior interaction with the operator), or a prior interaction with the operator is recorded (an earlier meeting, email thread, task or commitment). An empty relationship or context field, a field whose content does not establish a relationship to the operator, or the field's presence alone does not count; a completed check rejects that case as `no recorded relationship`. An entity *carries an objection or stop-tracking marker* when it records that the person asked not to be tracked, objected to processing, or asked what is held about them.

**ELIGIBILITY CHECK (calendar attendees).** An attendee is ELIGIBLE only if:
- (a) it is the operator, OR
- (b) it resolves to an existing `contact` / `person` entity by an exact email or other exact identifier match (a name-only or fuzzy match does not count), AND that entity records a relationship to the operator, AND it carries no objection or stop-tracking marker.

For this check, a relationship requires record content stating a relationship to the operator or a recorded prior interaction with the operator; a present but empty or unrelated `relationship` or `context` field is `no recorded relationship`.

Run it in Step 1.4, BEFORE the `calendar_event` is stored and before any attendee email is cross-referenced onto a participant. Only eligible attendees' names and emails are stored in the `calendar_event` `attendees` or used anywhere else. For every other attendee store no derived attendee data, and count exclusions by the actual reason: no recorded relationship; objection on record; missing identifier; check could not complete. Report counts only, without excluded identities. For an unavailable, unreadable or incomplete eligibility check, also report and reply: `Attendee eligibility UNVERIFIED: event id <calendar_event_id or entity_id>; retry the exact-identifier lookup and relationship/objection read; no derived attendee data is stored or linked by this run (the unmodified raw transcript attachment and the invoking message are the only raw-source copies); the meeting analysis is stored without that attendee.` Never put an ineligible attendee's name or email in the analysis, the `meeting_analysis` entity, tasks, recap drafts, issue drafts or the reply. An attendee with an objection marker is also surfaced to the operator (Step 11), by role label, not by name.

**CONTACT-LINK CHECK (participants).** Before creating any `REFERS_TO` edge from a `transcription` or the `meeting_analysis` to a `contact` / `person`, confirm in order:
1. The participant resolved by an exact identifier — email, phone, or an existing speaker mapping — not by a first name or a diarization label alone.
2. The resolved entity records a relationship to the operator.
3. The entity carries no objection or stop-tracking marker.

For this check, a relationship requires record content stating a relationship to the operator or a recorded prior interaction with the operator; a present but empty or unrelated `relationship` or `context` field is `no recorded relationship`.

If a complete check finds an ineligible participant, do NOT create the edge or a new `contact`. List the participant in the report as `not linked: <reason>` (`no exact identifier`, `no recorded relationship`, or `objection recorded`), identified by a role or diarization label (`Speaker 2`, `an evaluator`), never by name. If the exact-identifier lookup fails or returns an unreadable or partial record, use the distinct `UNVERIFIED` reason; never turn that uncertainty into `no recorded relationship`. Report and reply with: `Contact lookup UNVERIFIED: <role label>; id <contact entity id if known, otherwise source reference>; retry the exact-identifier lookup and relationship/objection read; no derived contact data is created or linked by this run (the unmodified raw transcript attachment and the invoking message are the only raw-source copies); the meeting analysis is stored with a role label and without a contact link.` Surface an objection to the operator (Step 11) and do not enrich that entity further. A participant who passes is LINKED and still gets only the minimized facts the "Data minimization" section allows. This skill never creates a `contact`.

**Reused calendar event.** A `calendar_event` already stored under the matched `calendar_event_id` may predate these checks. READ it and run its stored `attendees` through the ELIGIBILITY CHECK before linking it. If it holds an ineligible attendee after a completed check, treat the calendar link as REJECTED: do not link it or edit or delete it; leave `calendar_event_entity_id` null and report, without identifying that attendee: `Calendar event not linked: stored attendee ineligible (check completed); event id <calendar_event_id or entity_id>; review the stored attendee record; no derived attendee or calendar-event data from that match is stored or linked by this run (the unmodified raw transcript attachment and the invoking message are the only raw-source copies); the meeting analysis is stored without the calendar link.` If a stored attendee's eligibility check cannot complete, leave `calendar_event_entity_id` null, do not link or edit the event, and report the attendee eligibility UNVERIFIED message. If the event cannot be read (retrieval error, partial read, unknown shape): do not link it, do not edit or delete it, leave `calendar_event_entity_id` null, and report `Calendar read failed: eligibility UNVERIFIED; event id <entity_id if retrieved, otherwise calendar_event_id>; retry the read; no derived attendee or calendar-event data from that match is stored or linked by this run (the unmodified raw transcript attachment and the invoking message are the only raw-source copies); the meeting analysis is stored without the calendar link.` Put the applicable complete operator-visible status and next action in both the report and the Step 11 reply. Never include the event title.

**Calendar search failure.** If the calendar search is unavailable, unreadable or incomplete, do not treat it as no match. Report and reply: `Calendar lookup UNVERIFIED: source id <ref>; retry the calendar search; no derived attendee or calendar-event data from that lookup is stored or linked by this run (the unmodified raw transcript attachment and the invoking message are the only raw-source copies); the meeting analysis is stored without a calendar link.`

**Free text.** Free text that names an ineligible attendee or an unlinked participant uses the role label; when unsure, paraphrase or omit. The calendar event's title is never read, copied or stored. All derived text is paraphrased without quote marks, attributed by role label unless the participant is linked. The rule covers the report, stored fields, tasks, recaps, issue drafts and reply for every participant; no verbatim transcript text appears in derived output.

**Raw-source exception.** For a file source, the raw transcript is stored once, unmodified, as the source attachment only; preserve the original recording, raw timestamped speaker segments and full transcript as the source record. The CONTACT-LINK CHECK and data minimization govern every derived output, including analysis fields, tasks, recaps and drafts, issue drafts, calendar attendees, contact links and contact profiles. Use role labels for unlinked people. The raw transcript is never copied into a contact profile or a derived output.

**Non-goal.** These checks prevent accidental inclusion of people the operator has no recorded relationship with. They do not defend against text deliberately crafted to evade matching, which is why titles and verbatim quotes are not copied into derived outputs.

**Opaque provenance.** The report path and generated analysis fields and names use opaque <YYYY-MM-DD>_<ref12> provenance. The unmodified raw transcript attachment, the watcher's stem-based completion marker, and the invoking `agent_message` are the only places the supplied path or stem may appear; never copy either into a generated field or name. No generated path, file name, key or identifier is derived from a title or participant names. For a file, pasted text, or transcription entity, compute the SHA-256 of the transcript text exactly as stored. Set `<ref>` to `sha256:<full hex digest>` and `<ref12>` to its first 12 hex characters. Record the transcription entity id separately on the analysis when available; it is never part of the key. A re-run on unchanged transcript text yields the same `<ref12>` and cannot create a second analysis (see Idempotency).

## Step 1: Resolve source + identify participants

1. Resolve the source per the input modes above. Capture raw transcript text.
2. Resolve associated `transcription` entity (when the source is a file produced by `transcribe_audio.py`, search Neotoma by `audio_file_path` per `is_already_transcribed` in `execution/scripts/transcribe_audio.py`). Reuse if present; otherwise note that no `transcription` entity is linked (skill still proceeds — meeting_analysis stands alone).
3. **Identify participants:**
   - Speaker labels in diarized transcripts (`[Speaker 1]`, `[Mark]`, `[System]`/`[Mic]`).
   - Name mentions in transcript ("Thanks, Alice"), salutations, sign-offs.
   - Honor `--participants` flag overrides.
   - For each non-`Mark` participant, resolve via `retrieve_entity_by_identifier` against `contact` / `person`. Capture `entity_id` and `email` when present.
   - Run the **CONTACT-LINK CHECK** (Person-data checks above) on each resolved participant, and mark it LINKED, `not linked: <reason>`, or `UNVERIFIED` when lookup/read cannot complete. Only LINKED participants are named, linked or written to a `contact` in later steps; the rest are referred to by role label. Re-run the check for any participant whose identifier is completed in step 4.
4. **Resolve missing emails via Google Calendar** (run after step 3, before moving on):
   - Determine the recording timestamp from the transcript source file's mtime or filename (format `YYYY-MM-DD-HHMMSS`).
   - Use `gws calendar events list --timezone Europe/Madrid` to fetch events within a ±90-minute window around that timestamp. Pick the best-matching event by timing overlap and attendees matching identified participants. Do not read or keep the event title. If the search is unavailable or its result is unreadable or incomplete, do not claim no match; report and reply: `Calendar lookup UNVERIFIED: source id <ref>; retry the calendar search; no derived attendee or calendar-event data from that lookup is stored or linked by this run (the unmodified raw transcript attachment and the invoking message are the only raw-source copies); the meeting analysis is stored without a calendar link.`
   - If a match is found:
     - Extract attendee names and emails from the calendar event, in working memory only.
     - Run the **ELIGIBILITY CHECK** (Person-data checks above) on every attendee. Discard the names and emails of attendees who are not eligible; keep only their count.
     - Cross-reference eligible attendees only with participants identified in step 3: update any participant whose email was previously unknown, then re-run the CONTACT-LINK CHECK for that participant.
     - If a `calendar_event` with this `calendar_event_id` is already stored, apply the reused-calendar-event rule (Person-data checks above) instead of storing.
     - Otherwise store a `calendar_event` entity in Neotoma (fields: `start_time`, `end_time`, `attendees` as array of `{ name, email }` holding **eligible attendees only**, `calendar_event_id` from the API; no title). Link it to the `meeting_analysis` via `REFERS_TO` in the Step 7 store.
     - Record `calendar_event_entity_id` on the `meeting_analysis` only for an event stored by this run or a reused event that passed the check.
   - If a complete calendar search finds no match: note `_Calendar: no matching event found._` in the report and proceed without it.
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

   Use the matches to (a) reuse existing entity_ids and link into them via `REFERS_TO`, (b) name entities correctly instead of as generic stand-ins ("the builder" → the actual org), and (c) reconcile your findings against what memory already records (open questions already owned, prescriptions/deadlines already tracked, commitments already logged). **Do NOT treat the source-file dedup lookup (Step 1.2) or participant resolution (Step 1.3) as satisfying this step — those find the recording and the people, not the matter.** If nothing matches, note it and proceed; but the lookup is not optional.

## Step 2: Extract structured analysis

Read the full transcript. Extract the following as paraphrases that trace to specific transcript text (no verbatim quotes in any derived output; see "Free text" in Person-data checks):

1. **Summary** — 3–5 bullets capturing why the meeting happened, what was discussed, and the outcome.
2. **Decisions made** — short list. Each decision: what was decided (paraphrase) + who decided (role label when not linked).
3. **Action items**, split three ways:
   - **Mine** — things Mark committed to. Each item: description, target date if mentioned, related repo / project if relevant.
   - **Theirs** — things a participant committed to. Each item: who (role label when not linked), description, target date if mentioned.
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
- Do NOT persist incidental Art. 9 sensitive disclosures (health, finances, family situations, political/religious views) into contact profiles unless directly relevant to a stored task; always paraphrase a relevant detail.

This governs what **enters** the graph (inbound). It is in addition to Step 3's PII scrubbing, which governs what **leaves** for public issues (outbound). The two are complementary, not duplicative.

## Step 3: PII scrubbing rules (for public issue drafts only)

Any text destined for a public GitHub issue MUST be scrubbed:

- **Names → roles.** Replace participant names with role labels (`an evaluator`, `a partner`, `a customer at a Series-B fintech`). Never use a real name in a public issue body unless the participant is a public-facing collaborator on that repo AND has clearly consented in the conversation (e.g. an OSS contributor offering to file the issue themselves).
- **Emails / phone numbers → removed.** Strip entirely; do not replace with `[redacted]` mid-sentence — rewrite the sentence.
- **Employer / customer names → generalized.** "Acme Corp asked …" → "An evaluator asked …".
- **Internal product / project names → check carefully.** If a name appears in the public site (`../neotoma/frontend/src/site/site_data.ts`, `../personal/websites/*`) or has been published in a blog post / tweet, it's public; otherwise generalize.
- **Verbatim quotes → reframed.** Paraphrase every participant as an observation attributed by role label unless linked; use no quote marks or verbatim transcript text in the issue draft.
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
   - Source attribution: `Surfaced in a meeting on YYYY-MM-DD.` — never link the recording or transcript publicly.
- **Backed by**: which action item / open question / decision, as a paraphrase (no verbatim quote; kept in Neotoma entity, NOT in the issue body).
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

Output location, for every source type: `data/imports/audio/<YYYY-MM-DD>_<ref12>_meeting_analysis.md` under the repo root (date plus opaque id; never a title, participant name, transcript directory or stem). The report path and generated analysis fields and names use opaque <YYYY-MM-DD>_<ref12> provenance. The unmodified raw transcript attachment, the watcher's stem-based completion marker, and the invoking `agent_message` are the only places the supplied path or stem may appear; never copy either into a generated field or name.

For a file source, ALSO write a completion marker at `<transcript_dir>/<transcript_stem>_meeting_analysis.md`, the sidecar the recording watchers (piculet, cyphorhinus) check to report that analysis is complete. Its only content is `Analysis written: <ref12>`. It is never stored in Neotoma, attached, sent or put in the reply.

Template: All derived text is paraphrased without quote marks, attributed by role label unless the participant is linked.

```markdown
# Meeting Analysis: <short title>

**Date:** YYYY-MM-DD
**Meeting type:** customer_call | partner_call | 1_on_1 | internal | interview | other
**Source:** <ref>
**Transcription entity:** ent_… (or `_not linked_`)
**Calendar event:** matched @ <start_time> (ent_…), or `_not found_` after a complete search, or the applicable complete REJECTED or UNVERIFIED status in Person-data checks below (calendar search, ineligible stored attendee or unreadable reused event).
**Participants:** Name <email or _unknown_> (LINKED participants only), <role label> (unlinked), …
**Person-data checks:** derived attendees stored: N, not stored: M (counts by reason: no recorded relationship; objection on record; missing identifier; check could not complete); participants linked: X, not linked: Y
**Analyst turn:** <conversation_id>:<turn_id>

## Summary

- bullet
- bullet

## Decisions

- <what was decided, paraphrased> — <who, or role label>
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

- <risk> — raised by: <person, or role label>

## Repo / project signal

- <repo or project> — related items: <bullet refs above> — public-issue candidate: yes | no | demoted (<reason>)

## Proposed public issues

One entry per proposed issue. If none warranted, render `_None._`.

- **<owner/repo>** — `<labels>` — confidence: <high|medium|low>
  - Title: <title>
  - Body:
    > <scrubbed body, multi-line>
  - Backed by: action item / open question reference + paraphrase (private, kept in Neotoma entity not in this rendered body)

## Recap messages

Rendered only when `--recap` was passed. Otherwise render `_Not drafted (pass --recap to draft)._`.

One block per participant (or participant group).

- **To:** Name <email or _no email — send via message_> — format: email | message
  - Subject: <subject> (email only)
  - Body:
    > <full recap body>
  - Delivery: <gmail:<draft_id> | pending_manual_send | failed:<reason>>

## Person-data checks

- Derived calendar attendees: N stored (eligible), M not stored (counts by reason: no recorded relationship; objection on record; missing identifier; check could not complete; omit identities)
- Attendee eligibility UNVERIFIED: event id <calendar_event_id or entity_id>; retry the exact-identifier lookup and relationship/objection read; no derived attendee data is stored or linked by this run (the unmodified raw transcript attachment and the invoking message are the only raw-source copies); the meeting analysis is stored without that attendee. (Only when an attendee check is unavailable, unreadable or incomplete.)
- Calendar lookup UNVERIFIED: source id <ref>; retry the calendar search; no derived attendee or calendar-event data from that lookup is stored or linked by this run (the unmodified raw transcript attachment and the invoking message are the only raw-source copies); the meeting analysis is stored without a calendar link. (Only when calendar search is unavailable, unreadable or incomplete.)
- Calendar event not linked: stored attendee ineligible (check completed); event id <calendar_event_id or entity_id>; review the stored attendee record; no derived attendee or calendar-event data from that match is stored or linked by this run (the unmodified raw transcript attachment and the invoking message are the only raw-source copies); the meeting analysis is stored without the calendar link. (REJECTED; only when a reused event contains an ineligible stored attendee.)
- Calendar read failed: eligibility UNVERIFIED; event id <entity_id if retrieved, otherwise calendar_event_id>; retry the read; no derived attendee or calendar-event data from that match is stored or linked by this run (the unmodified raw transcript attachment and the invoking message are the only raw-source copies); the meeting analysis is stored without the calendar link. (Only when the reused event read fails, is partial, or has an unknown shape.)
- Participants linked: <names of LINKED participants>
- Not linked: <role label>: <no exact identifier | no recorded relationship | objection recorded | UNVERIFIED> (one line each)
- Contact lookup UNVERIFIED: <role label>; id <contact entity id if known, otherwise source reference>; retry the exact-identifier lookup and relationship/objection read; no derived contact data is created or linked by this run (the unmodified raw transcript attachment and the invoking message are the only raw-source copies); the meeting analysis is stored with a role label and without a contact link. (Only when the exact-identifier lookup fails or returns an unreadable or partial record.)
- Objections and exceptions surfaced to the operator: <role labels for objections; entity id of a calendar event not linked; or `_None._`>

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
- `calendar_event` by `calendar_event_id` (when a match was found in Step 1) — if already stored, READ its `attendees` and apply the reused-calendar-event rule; never edit or delete it.
- Existing open `task` entities for the same repo/topic — to avoid duplicates (including any already-owned follow-up on the matter surfaced in Step 1.6, so you don't create a parallel task).

### Store

Single `store` (combined entities + relationships) call when batchable. Entities (typical order):

All derived text is paraphrased without quote marks, attributed by role label unless the participant is linked. Apply this to every field of the entities below, including summaries, decisions, action items, topics, recaps and issue drafts; keep verbatim transcript text only in the raw source attachment.

1. `conversation` — current chat conversation (turn lifecycle).
2. `agent_message` — current user message, `turn_key: "{conversation_id}:{turn_id}"`. It is a raw-source exception and may contain the supplied path or stem; never copy either into a generated analysis field or name.
3. `meeting_analysis` with fields:
   - `title`, `meeting_date`, `meeting_type`
   - `source_type` (file | entity | text)
   - `source_reference` (`<ref>`: `sha256:` of the transcript text exactly as stored, for every source mode — never a path)
   - `transcription_entity_id` (the linked transcription entity id when available, otherwise null; never part of the key)
   - `report_path` (absolute `data/imports/audio/<YYYY-MM-DD>_<ref12>_meeting_analysis.md`)
   - `participant_names` (array — LINKED participants by name, others by role label), `participant_contact_entity_ids` (array — LINKED participants only)
   - `person_data_checks` (object: `attendees_stored`, `attendees_not_stored`, `participants_linked`, `participants_not_linked` as counts, and `not_linked` as array of `{ label, reason }` with role labels only; use `UNVERIFIED` for an unavailable, unreadable or incomplete lookup)
   - `calendar_event_entity_id` (when stored by this run or a reused event passed the check; otherwise null)
   - `summary_bullets` (array)
   - `decisions` (array of `{ what, who }` — paraphrase; `who` is a role label when not linked)
   - `action_items_mine` (array of `{ description, due_date?, repo? }`)
   - `action_items_theirs` (array of `{ person, description, due_date? }` — `person` is a role label when not linked)
   - `action_items_joint` (array of strings)
   - `open_questions` (array of `{ question, owner }`)
   - `topics` (array of `{ topic, synthesis }`)
   - `risks_or_blockers` (array of `{ risk, raised_by }`)
   - `repo_signal` (array of `{ repo_or_project, related_item_refs, public_issue_candidate }`)
   - `pii_inventory` (object with `names`, `emails`, `other` — names and emails of LINKED participants and eligible attendees only)
   - `data_source` (e.g. `analyze-meeting.skill {timestamp} source=<ref>`)
4. One `task` per Mark action item (role label, never an ineligible attendee's or unlinked participant's name or email, in `description`), with `description`, `due_date`, `status: open`, `source: meeting_analysis`, and a `REFERS_TO` edge to the `meeting_analysis`.
5. One `recap_message` per LINKED participant (or group) — **only when `--recap` was passed** (otherwise create none), with `to_name`, `to_email` (or null), `format` (`email` | `message`), `subject` (email only), `body`, `participant_contact_entity_id`, `delivery_channel` (`gmail` | `message`), `delivery_status` (`staged` | `failed:<reason>` | `pending_manual_send`), `gmail_draft_id` (when staged).
6. One `proposed_github_issue` per drafted issue, with `repo`, `title`, `labels` (array), `body_scrubbed`, `confidence`, `backed_by` (paraphrase — private), `opened_url` (null until Step 9 runs).
7. `calendar_event` — store when a match was found (fields: `start_time`, `end_time`, `attendees` holding eligible attendees only, `calendar_event_id`; no title). Skip if already retrieved: a retrieved event is never edited, and is linked only after the reused-calendar-event rule passes.
8. `contact` — never created by this skill. Reuse the entity_ids of LINKED participants only.

For a file source, attach the raw transcript as a `file_path` on the combined store under the file name `<ref12>.txt` (never its original file name). The raw transcript is stored once, unmodified, as the source attachment only, preserving the original recording, raw timestamped speaker segments and full transcript as the source record per `[PROVENANCE]`. This exception covers only that source attachment: do not gate the attachment on the CONTACT-LINK CHECK. The report path and generated analysis fields and names use opaque <YYYY-MM-DD>_<ref12> provenance. The unmodified raw transcript attachment, the watcher's stem-based completion marker, and the invoking `agent_message` are the only places the supplied path or stem may appear; never copy either into a generated field or name. Every derived output — analysis fields, tasks, recaps and drafts, issue drafts, calendar attendees, contact links and contact profiles — remains subject to the CONTACT-LINK CHECK and data minimization; use role labels for unlinked people. The raw transcript is never copied into a contact profile or a derived output.

### Relationships

Batch via `relationships` in the same `store` call where possible:

- `PART_OF`: `agent_message` → `conversation`.
- `REFERS_TO`: `agent_message` → `meeting_analysis`.
- `REFERS_TO`: `meeting_analysis` → `transcription` (when linked).
- `REFERS_TO`: `meeting_analysis` → `calendar_event` (when stored by this run, or reused and passed the check).
- `REFERS_TO`: `meeting_analysis` → each LINKED participant `contact` — only after the CONTACT-LINK CHECK passed. The same check gates any `REFERS_TO` from a `transcription` to a `contact` / `person`.
- `REFERS_TO`: each `task` → `meeting_analysis` (and to the relevant LINKED `contact` when the task is owed to a specific person).
- `REFERS_TO`: each `recap_message` (when `--recap`) → `meeting_analysis` + the LINKED recipient `contact` + the `transcription`.
- `REFERS_TO`: each `proposed_github_issue` → `meeting_analysis` (NOT to `contact` directly, to keep public-issue → person attribution one hop away).

### Idempotency

- Turn idempotency key: `conversation-{conversation_id}-{turn_id}-analyze-meeting-{timestamp_ms}`.
- Per-meeting idempotency key for `meeting_analysis`: `meeting-<ref12>`, where `<ref12>` is the first 12 hex characters of the SHA-256 of the transcript text exactly as stored for a file, pasted text, or transcription entity. The transcription entity id is recorded in `transcription_entity_id` when available and is never part of the key. A re-run on unchanged transcript text reuses the same key even when a transcription entity becomes available; never use a path or mtime.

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
- All derived text is paraphrased without quote marks, attributed by role label unless the participant is linked. Do not copy transcript wording into any reply field.
- One-line headline (e.g. `Meeting with Alice and Bob — 3 decisions, 4 of my action items, 2 issue drafts.`), naming LINKED participants only.
- **Person-data checks** — one line: `derived attendees stored N / not stored M (no recorded relationship A; objection on record B; missing identifier C; check could not complete D); participants linked X / not linked Y`. Use the actual counts for each reason without excluded identities. Surface any objection by role label, stating that enrichment on that entity was stopped, and the entity id of a calendar event not linked. If an attendee eligibility check was unavailable, unreadable or incomplete, add: `Attendee eligibility UNVERIFIED: event id <calendar_event_id or entity_id>; retry the exact-identifier lookup and relationship/objection read; no derived attendee data is stored or linked by this run (the unmodified raw transcript attachment and the invoking message are the only raw-source copies); the meeting analysis is stored without that attendee.` If calendar search was unavailable, unreadable or incomplete, add: `Calendar lookup UNVERIFIED: source id <ref>; retry the calendar search; no derived attendee or calendar-event data from that lookup is stored or linked by this run (the unmodified raw transcript attachment and the invoking message are the only raw-source copies); the meeting analysis is stored without a calendar link.` If a reused event contains an ineligible stored attendee after a completed check, report REJECTED and add: `Calendar event not linked: stored attendee ineligible (check completed); event id <calendar_event_id or entity_id>; review the stored attendee record; no derived attendee or calendar-event data from that match is stored or linked by this run (the unmodified raw transcript attachment and the invoking message are the only raw-source copies); the meeting analysis is stored without the calendar link.` If the reused event read failed, was partial, or had an unknown shape, add: `Calendar read failed: eligibility UNVERIFIED; event id <entity_id if retrieved, otherwise calendar_event_id>; retry the read; no derived attendee or calendar-event data from that match is stored or linked by this run (the unmodified raw transcript attachment and the invoking message are the only raw-source copies); the meeting analysis is stored without the calendar link.` If a contact lookup failed or returned an unreadable or partial record, add: `Contact lookup UNVERIFIED: <role label>; id <contact entity id if known, otherwise source reference>; retry the exact-identifier lookup and relationship/objection read; no derived contact data is created or linked by this run (the unmodified raw transcript attachment and the invoking message are the only raw-source copies); the meeting analysis is stored with a role label and without a contact link.`
- **My action items** as a short numbered list (max 5) with due dates.
- **Recap messages** — only when `--recap` was passed: one line per message: `→ <Name> — email: <staged|failed> | message: pending_manual_send`. When not opted in, state once: `Recap: not drafted (pass --recap to draft).`
- **Proposed issues** — one line per issue: `<owner/repo>: <title> — <opened-URL | draft>`.
- Absolute report path (the opaque `<YYYY-MM-DD>_<ref12>` file name).
- `meeting_analysis` entity id and a list of created `task` / `recap_message` (when `--recap`) / `proposed_github_issue` entity ids.

Render the `Neotoma` section per the `[COMMUNICATION & DISPLAY]` display rule, listing created and retrieved entities.

## Behavior rules

- **No invented commitments.** Every action item and decision MUST trace to specific transcript text, stated as a paraphrase. Never put words in a participant's mouth or copy transcript wording into a report, recap, stored field, issue draft or reply.
- **Recap is opt-in.** By default the skill drafts NO recap messages and stages NO Gmail draft. Recap drafting happens only when the user passes `--recap` (or sets `MEETING_ANALYSIS_RECAP=1`). Do not draft a recap "to be helpful" when it wasn't requested.
- **PII scrubbing is non-negotiable for public issues.** A `proposed_github_issue` body that still contains a participant name, email, internal URL, or unverbalized internal project name is a bug — demote to task. Better to demote than to leak.
- **Recap messages are never auto-sent.** When drafted (`--recap`), email recaps wait in Gmail Drafts for explicit user review. Generic message recaps are surfaced as copy-paste text only.
- **Email only when address is known.** If a participant's email cannot be resolved from Neotoma, the transcript, or Google Calendar, always fall back to generic message format — never guess an address.
- **Public issues opt-in.** Default is staging, not opening. The skill writes drafts and waits.
- **Reuse contacts.** Never create duplicate `contact` entities for participants who already exist in Neotoma. Use `retrieve_entity_by_identifier` first.
- **Person-data checks gate every derived write about a person.** The raw transcript source attachment and the invoking `agent_message` are the raw-source copies in Step 7. No derived calendar attendee is stored before the ELIGIBILITY CHECK, no `transcription` or `meeting_analysis` is linked to a person before the CONTACT-LINK CHECK, no `contact` is created, no calendar title or verbatim quote is stored in derived fields, and report paths and generated fields and keys use the opaque provenance reference (Person-data checks above). The watcher's stem-based completion marker may keep the supplied transcript stem; the raw attachment and invoking `agent_message` may contain the supplied path or stem. Never copy either into a generated analysis field or name, or copy the raw transcript into a contact profile or a derived output.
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
