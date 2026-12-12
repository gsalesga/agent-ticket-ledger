"""End-to-end CLI checks (subprocess), configured through environment variables."""

import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from helpers import ROOT


def cli(*args, env=None, stdin=None):
    return subprocess.run([sys.executable, "-m", "agent_ticket_ledger", *args], cwd=ROOT, env=env,
                          input=stdin, capture_output=True, text=True)


class CliTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="atl-cli-"))
        self.env = {**os.environ, "ATL_DIR": str(self.tmp / "data")}
        self.env.pop("ATL_DB", None)

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def envelope(self, rid, op, payload, kind="agent", who="AgentA"):
        return json.dumps({"contract_version": "1.0", "id": rid, "operation": op,
                           "requester": {"kind": kind, "id": who}, "payload": payload})

    def test_full_cli_flow(self):
        self.assertEqual(cli("init", env=self.env).returncode, 0)
        self.assertTrue((self.tmp / "data" / "ledger.db").exists())
        self.assertNotEqual(cli("init", env=self.env).returncode, 0)  # never overwrites
        self.assertEqual(cli("seed", env=self.env).returncode, 0)
        steps = [
            ("template-writer", "template.create", {"name": "onboarding", "auditables": [
                {"key": "accounts", "type": "task", "required": True}, {"key": "first_day", "type": "date"}]}),
            ("template-writer", "template.publish", {"name": "onboarding", "version": 1}),
            ("ticket-writer", "ticket.create", {"template": {"name": "onboarding"}, "title": "Fictional new hire"}),
        ]
        for i, (actor, op, payload) in enumerate(steps):
            out = cli("exec", "--actor", actor, "--json", self.envelope(f"cli-step-{i:04d}", op, payload), env=self.env)
            self.assertEqual(out.returncode, 0, out.stdout + out.stderr)
        batch = self.envelope("cli-batch-0001", "batch", {"steps": [
            {"operation": "auditable.schedule_alarm", "payload": {"ticket": "TIX-000001", "key": "first_day", "due_date": "2030-03-02"}},
            {"operation": "auditable.comment", "payload": {"ticket": "TIX-000001", "text": "Welcome pack ready"}}]})
        out = cli("batch", "--actor", "auditable-writer", "--file", "-", env=self.env, stdin=batch)
        self.assertEqual(out.returncode, 0, out.stdout + out.stderr)
        denied = cli("exec", "--actor", "auditable-writer", "--json",
                     self.envelope("cli-denied-0001", "ticket.cancel", {"ticket": "TIX-000001", "reason": "not mine"}), env=self.env)
        self.assertEqual(denied.returncode, 1)
        self.assertEqual(json.loads(denied.stdout)["error"]["code"], "PERMISSION_DENIED")

        report = cli("daily-report", "--today", "2030-03-01", "--json", env=self.env)
        self.assertEqual(report.returncode, 0, report.stderr)
        data = json.loads(report.stdout)
        self.assertEqual(data["totals"]["in_progress"], 1)
        self.assertEqual([a["key"] for a in data["alarms_due"]], ["first_day"])
        self.assertTrue(data["integrity"]["ok"])
        text = cli("daily-report", "--today", "2030-03-01", env=self.env)
        self.assertIn("TIX-000001", text.stdout)

        verify = cli("verify", "--json", env=self.env)
        self.assertEqual(verify.returncode, 0)
        self.assertTrue(json.loads(verify.stdout)["ok"])

    def test_batch_command_requires_a_batch_envelope(self):
        cli("init", env=self.env)
        out = cli("batch", "--actor", "gateway", "--json", self.envelope("not-a-batch-01", "ticket.list", {}), env=self.env)
        self.assertEqual(out.returncode, 2)

    def test_db_flag_overrides_environment(self):
        db = self.tmp / "custom" / "other.db"
        self.assertEqual(cli("init", "--db", str(db), env=self.env).returncode, 0)
        self.assertTrue(db.exists())
        self.assertFalse((self.tmp / "data" / "ledger.db").exists())

    def test_validate_contracts_command(self):
        out = cli("validate-contracts", env=self.env)
        self.assertEqual(out.returncode, 0, out.stdout)
        self.assertIn("RESULT: OK", out.stdout)

    def test_uninitialised_database_is_reported(self):
        out = cli("verify", env=self.env)
        self.assertEqual(out.returncode, 1)
        self.assertIn("DB_NOT_INITIALIZED", out.stderr)


if __name__ == "__main__":
    unittest.main()
