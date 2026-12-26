"""Keep the proposed pilot's operator flow explicit during design revisions."""

from pathlib import Path
import re
import unittest


DESIGN = (
    Path(__file__).resolve().parents[2]
    / "docs/design/reasoning_execution_prompt_injection.md"
)


class OperatorFlowContract(unittest.TestCase):
    def flow(self):
        proposal = DESIGN.read_text(encoding="utf-8")
        section = proposal.split("## Operator flow", 1)[1].split("\n## ", 1)[0]
        return re.sub(r"\s+", " ", section)

    def test_pilot_specifies_operator_selection_and_rollback(self):
        flow = self.flow()
        self.assertIn(".use-process-meeting", flow)
        self.assertIn("`split\\n`", flow)
        self.assertIn("empty regular marker", flow)
        self.assertIn("existing", flow)
        self.assertIn("split", flow)
        self.assertIn("next run", flow)
        self.assertIn("no automatic fallback", flow)

    def test_pilot_specifies_visible_effect_outcomes(self):
        flow = self.flow()
        for outcome in ("verified complete", "refused", "unknown", "reconciled"):
            self.assertIn(outcome, flow)
        self.assertIn("which path actually ran", flow)
        self.assertIn("record ID", flow)
        self.assertIn("readback", flow)

    def test_acceptance_covers_selection_and_recovery(self):
        proposal = DESIGN.read_text(encoding="utf-8")
        cases = proposal.split("## Synthetic acceptance tests", 1)[1]
        self.assertIn("Operator selects existing, split", cases)
        self.assertIn("malformed selector content refuses", cases)
        self.assertIn("unknown does not claim existence", cases)
        self.assertIn("reconciled gives the verified record ID", cases)
