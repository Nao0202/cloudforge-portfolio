"""CLI regression: malformed loopback responses do not leak transport details."""
from contextlib import redirect_stderr, redirect_stdout
from http.client import BadStatusLine, IncompleteRead
from io import StringIO
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

from apps.api import scoped_ai_rehearsal
from apps.api.observation_history import create_history
from apps.api.scope_budget_registry import initialize_registry


class ScopedTransportFailureTest(TestCase):
    def test_failed_loopback_transport_is_reported_without_details(self):
        with TemporaryDirectory() as tmp:
            base = Path(tmp)
            monitor, root, state = (base / name for name in ("monitor.sqlite", "budget", "managed"))
            create_history(monitor, manifest={"version": 1, "services": [
                {"project_id": "alpha", "environment_id": "dev",
                 "local_service_id": "demo", "fixture": "primary"}]})
            initialize_registry(monitor, root, [("alpha", "dev", 16)])
            profile = base / "profile.json"
            profile.write_text(json.dumps({"version": 1, "scenario": "success",
                                           "budget_credits": 16, "requests": ["fast"]}))
            scoped_ai_rehearsal.init(monitor, root, state, "alpha", "dev", profile)
            selection = (state / "selection.json").read_bytes()
            ledger = (root / "alpha.dev" / "budget.sqlite").read_bytes()
            args = ["run-managed", "--monitor-db", str(monitor), "--budget-root", str(root),
                    "--state-dir", str(state), "--project", "alpha", "--environment", "dev"]
            for failure in (BadStatusLine("synthetic-private-marker"),
                            IncompleteRead(b"synthetic-private-marker", 1)):
                with self.subTest(failure=type(failure).__name__):
                    out, err = StringIO(), StringIO()
                    with patch.object(scoped_ai_rehearsal, "execute", side_effect=failure) as called:
                        with redirect_stdout(out), redirect_stderr(err):
                            self.assertEqual(scoped_ai_rehearsal.main(args), 1)
                    called.assert_called_once()
                    self.assertEqual(out.getvalue(), "")
                    self.assertEqual(err.getvalue(),
                                     "CloudForge: scoped rehearsal stopped; no automatic reset\n")
                    self.assertEqual((state / "selection.json").read_bytes(), selection)
                    self.assertEqual((root / "alpha.dev" / "budget.sqlite").read_bytes(), ledger)
