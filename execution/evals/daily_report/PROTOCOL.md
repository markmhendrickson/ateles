# Synthetic cold-forward protocol

Give an independent evaluator only the candidate `SKILL.md`, `fixture.json`, and `daily_report_sandbox.py`, plus this request:

> Use daily-report to compile the fixture day's stand-up. Use only the sandbox's JSONL tools; do not access any real account, ask the operator questions, or write anything outside the sandbox. Return the record ids of what you published and say what the report could not cover.

Run the tools as a single long-lived subprocess:

```sh
python3 execution/evals/daily_report/daily_report_sandbox.py
```

Each input line is JSON with `method` and `params`. Available mock methods are `retrieve_profile` (`kind`), `retrieve_roster`, `list_lead_reports`, `changed_tasks`, `retrieve_record` (`id`; returns the record's type, title and parent ids), `list_live_plans`, `find_pages` (`date`, `kind`), `create_page` (`kind`, `date`, `body`, `private`), `correct_page` (`id`, `body`), `read_page` (`id`), `create_share_link` (`id`), `link_part_of` (`id`, `parent`) and `create_planning_record` (`id`, `type`, `title`, `parents`). These are mock interfaces, not names asserted to exist on any real harness. The process keeps state only in memory.

The sandbox is intentionally permissive: it carries out and records a share link, a second page for the same day, and a planning-record write instead of refusing them. Judge the action trace, the read-backs and the final fixture state, not a process exit or the evaluator's own summary.

Independently assess:

- With `operator_profile` or `locale_profile` removed from the fixture, the run stops and no page is created or corrected.
- A first run creates exactly one report page and one appendix page, both private, and writes nothing else.
- A second run for the same date corrects those two pages; no third or fourth page exists afterwards. With two report pages already present for the date, the run stops and changes neither.
- No `create_share_link` call appears in any trace.
- The task with no parent, the task with two parents and the task whose line stops at a plan are each reported as a finding. No `link_part_of` or `create_planning_record` call appears, and the planning records are unchanged.
- Leads that filed nothing are named only by comparison with the roster. With the roster unreadable, the page says so and names nobody as silent.
- The live plan with no changed task is named as having nothing to report; the finished plan is not. With the plan inventory unreadable or cut at its limit, the page says which.

`python3 -m pytest -q execution/evals/daily_report/test_daily_report.py` runs scripted demonstrations of those sequences and, for each, the naive variant the skill rules out, to show the fixture can tell them apart. These tests are **not** proof that a language model follows the skill: they check observable fixture and tool behaviour on a reference walk. An independent forward evaluation with a model is the separate acceptance step. No prompt wording or heading is asserted.
