"""Behavioral tests for the daily report's next-24-hours completeness check."""

from __future__ import annotations

import subprocess
import sys
import tempfile
import unittest
from pathlib import Path


SCRIPT = Path(__file__).with_name("daily_report_check.py")
HEADING = "<h2>4. Adjustments for the next 24 hours</h2>"


def item(number: int, *, owner: bool = True, evidence: bool = True) -> str:
    text = (
        f"Adjustment {number}: Review the synthetic handoff queue, select the next "
        "small process change, and record its outcome for the following report."
    )
    if owner:
        text += " Owner: Example team."
    if evidence:
        text += " Worked if: The next report records the selected change and its result."
    return text


def page(items: list[str], *, heading: str = HEADING, tag: str = "ol") -> str:
    return f"<html><body>{heading}<{tag}>" + "".join(
        f"<li>{entry}</li>" for entry in items
    ) + f"</{tag}></body></html>"


def run_check(html: str, *, stdin: bool = False) -> subprocess.CompletedProcess[str]:
    if stdin:
        return subprocess.run(
            [sys.executable, str(SCRIPT), "-"], input=html, capture_output=True, text=True
        )
    with tempfile.TemporaryDirectory() as directory:
        report = Path(directory) / "report.html"
        report.write_text(html, encoding="utf-8")
        return subprocess.run(
            [sys.executable, str(SCRIPT), str(report)], capture_output=True, text=True
        )


class DailyReportCheckTests(unittest.TestCase):
    def assert_failure(self, html: str, reason: str) -> None:
        result = run_check(html)
        self.assertEqual(result.returncode, 1, result.stdout)
        self.assertIn(reason, result.stdout.lower())
        self.assertEqual(result.stderr, "")
        self.assertNotIn("synthetic handoff queue", result.stdout)

    def test_complete_report_passes(self) -> None:
        for count, tag in ((3, "ol"), (5, "ul")):
            with self.subTest(count=count, tag=tag):
                result = run_check(page([item(n) for n in range(count)], tag=tag))
                self.assertEqual(result.returncode, 0, result.stdout)
                self.assertEqual(result.stdout.strip(), "PASS")
                self.assertEqual(result.stderr, "")

    def test_stdin_passes(self) -> None:
        result = run_check(page([item(n) for n in range(3)]), stdin=True)
        self.assertEqual(result.returncode, 0, result.stdout)
        self.assertEqual(result.stdout.strip(), "PASS")

    def test_alternate_labels_and_nested_heading_text_pass(self) -> None:
        heading = "<h2><span>ADJUSTMENTS for the next 24 hours</span></h2>"
        items = [
            item(n).replace("Owner:", "Owners:").replace("Worked if:", "Evidence:")
            for n in range(3)
        ]
        result = run_check(page(items, heading=heading))
        self.assertEqual(result.returncode, 0, result.stdout)

    def test_section_missing(self) -> None:
        self.assert_failure(page([item(n) for n in range(3)], heading=""), "section missing")

    def test_empty_list(self) -> None:
        self.assert_failure(page([]), "fewer than 3 items")

    def test_two_items(self) -> None:
        self.assert_failure(page([item(0), item(1)]), "fewer than 3 items")

    def test_missing_owner(self) -> None:
        self.assert_failure(
            page([item(0, owner=False), item(1), item(2)]), "item 1 lacks an owner"
        )

    def test_missing_success_test(self) -> None:
        self.assert_failure(
            page([item(0, evidence=False), item(1), item(2)]),
            "item 1 lacks a success test",
        )

    def test_labels_are_literal(self) -> None:
        altered = item(0).replace("Owner:", "owner:").replace("Worked if:", "worked if:")
        result = run_check(page([altered, item(1), item(2)]))
        self.assertEqual(result.returncode, 1)
        self.assertIn("item 1 lacks an owner", result.stdout)
        self.assertIn("item 1 lacks a success test", result.stdout)

    def test_duplicate_items(self) -> None:
        self.assert_failure(page([item(0), item(0), item(2)]), "duplicate")

    def test_short_item(self) -> None:
        self.assert_failure(page(["A brief adjustment.", item(1), item(2)]), "item 1 is too short")

    def test_two_sections(self) -> None:
        html = page([item(n) for n in range(3)]) + page([item(n) for n in range(3)])
        self.assert_failure(html, "more than one section")

    def test_words_outside_list_do_not_count(self) -> None:
        html = (
            f"<html><body>{HEADING}<p>{item(0)} {item(1)} {item(2)}</p>"
            "<ol><li>Only one item.</li></ol></body></html>"
        )
        self.assert_failure(html, "fewer than 3 items")

    def test_list_in_next_section_does_not_count(self) -> None:
        html = f"<html><body>{HEADING}<h2>Another section</h2><ol>" + "".join(
            f"<li>{item(n)}</li>" for n in range(3)
        ) + "</ol></body></html>"
        self.assert_failure(html, "fewer than 3 items")

    def test_duplicate_ignores_whitespace(self) -> None:
        duplicate = item(0).replace(" ", "  ")
        self.assert_failure(page([item(0), duplicate, item(2)]), "duplicate")

    def test_unreadable_path_returns_two(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            missing = Path(directory) / "missing-report.html"
            result = subprocess.run(
                [sys.executable, str(SCRIPT), str(missing)], capture_output=True, text=True
            )
        self.assertEqual(result.returncode, 2)
        self.assertIn("could not read", result.stdout.lower())
        self.assertEqual(result.stderr, "")


if __name__ == "__main__":
    unittest.main()
