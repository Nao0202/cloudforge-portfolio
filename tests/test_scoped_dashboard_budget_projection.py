"""Focused developer checks for optional budget projection (synthetic fixtures only)."""
from datetime import datetime, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from apps.api.observation_history import create_history
from apps.api.scoped_dashboard import scoped_dashboard_html, scoped_status_payload


class ScopedDashboardBudgetProjection(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.path = Path(temp.name) / "monitor.sqlite"
        self.root = Path(temp.name) / "budget-root"
        self.now = datetime.now(timezone.utc)
        create_history(self.path, targets=("primary", "reference"), scoped=True)

    def payload(self, budget=None):
        return scoped_status_payload(self.path, "project-a", "dev", now=self.now,
                                     budget_root=budget)

    def test_opt_in_retains_monitor_when_registry_raises(self):
        baseline = self.payload()
        with patch("apps.api.scoped_dashboard.scoped_budget_status",
                   side_effect=RuntimeError("synthetic internal detail")) as read:
            self.assertEqual(self.payload(), baseline)
            read.assert_not_called()
            result = self.payload(self.root)
        self.assertEqual(result.pop("ai_budget"), {
            "synthetic": True, "unit": "fictional_credits", "state": "unknown", "budget": None})
        self.assertEqual(result, baseline)
        self.assertNotIn("合成AI予算", scoped_dashboard_html(baseline))

    def test_projection_only_allows_valid_scope_and_credit_shape(self):
        budget = {"limit_credits": 32, "spent_credits": 16, "reserved_credits": 8,
                  "uncertain_credits": 0, "available_credits": 8}
        raw = {"synthetic": True, "unit": "fictional_credits",
               "scope": {"project_id": "project-a", "environment_id": "dev"},
               "state": "assigned", "budget": budget, "internal": "synthetic hidden detail"}
        with patch("apps.api.scoped_dashboard.scoped_budget_status", return_value=raw):
            view = self.payload(self.root)["ai_budget"]
        self.assertEqual(view, {"synthetic": True, "unit": "fictional_credits",
                                "state": "assigned", "budget": budget})
        for invalid in ({**raw, "scope": {"project_id": "project-b", "environment_id": "dev"}},
                        {**raw, "budget": {**budget, "spent_credits": "hidden"}},
                        {**raw, "budget": {**budget, "available_credits": 9}},
                        {**raw, "budget": {**budget, "private": "hidden"}}):
            with self.subTest(invalid=invalid), patch(
                    "apps.api.scoped_dashboard.scoped_budget_status", return_value=invalid):
                self.assertEqual(self.payload(self.root)["ai_budget"],
                                 {"synthetic": True, "unit": "fictional_credits",
                                  "state": "unknown", "budget": None})


if __name__ == "__main__":
    unittest.main()
