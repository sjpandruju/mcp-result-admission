"""Independent expectations taken from the submitted article's table."""
import json
from pathlib import Path
import subprocess
import sys
import unittest

from result_admission import Policy, Reason
from result_admission.simulation import Counts, run_simulation, summarize

# Each row is (expected validity, accept-all, plan-version, dependency-check).
ARTICLE_TABLE = {
    "Arrival deadline changes": (False, True, False, False),
    "An unrelated requirement changes": (True, True, False, True),
    "An older attempt finishes after a newer one": (False, True, True, False),
    "A canceled task is marked as not wanted": (False, True, True, False),
    "The result is current and valid": (True, True, True, True),
    "The result breaks an unchanged constraint": (False, True, True, False),
}


class ArticleComparisonTests(unittest.TestCase):
    def test_every_cell_matches_article(self):
        rows = run_simulation()
        self.assertEqual(len(rows), 18)
        self.assertEqual(len({(r.scenario, r.policy) for r in rows}), 18)
        for row in rows:
            with self.subTest(scenario=row.scenario, policy=row.policy):
                expected_valid, *decisions = ARTICLE_TABLE[row.scenario]
                self.assertEqual(row.expected_valid, expected_valid)
                self.assertEqual(row.decision.accepted, decisions[list(Policy).index(row.policy)])

    def test_aggregate_counts_match_article(self):
        self.assertEqual(summarize(run_simulation()), {
            Policy.ACCEPT_ALL: Counts(4, 0, 2),
            Policy.PLAN_VERSION: Counts(3, 1, 2),
            Policy.DEPENDENCY_CHECK: Counts(0, 0, 6),
        })

    def test_dependency_rejection_reasons(self):
        expected = [
            Reason.DEPENDENCY_CHANGED, Reason.ACCEPTED, Reason.SUPERSEDED,
            Reason.NOT_WANTED, Reason.ACCEPTED, Reason.CONSTRAINT_VIOLATION,
        ]
        actual = [
            row.decision.reason for row in run_simulation()
            if row.policy is Policy.DEPENDENCY_CHECK
        ]
        self.assertEqual(actual, expected)

    def test_repeatability(self):
        self.assertEqual(run_simulation(), run_simulation())

    def test_command_line_json(self):
        root = Path(__file__).resolve().parents[1]
        process = subprocess.run(
            [sys.executable, "mcp_result_admission.py", "--json"],
            cwd=root, check=True, capture_output=True, text=True, timeout=10,
        )
        actual = json.loads(process.stdout)
        self.assertEqual(len(actual["scenarios"]), 18)
        for row in actual["scenarios"]:
            self.assertEqual(
                row["accepted"], ARTICLE_TABLE[row["scenario"]][
                    1 + list(Policy).index(Policy(row["policy"]))
                ]
            )
        self.assertEqual(actual["summary"]["Dependency check"], {
            "invalid_accepted": 0, "valid_rejected": 0, "correct": 6,
        })


if __name__ == "__main__":
    unittest.main()
