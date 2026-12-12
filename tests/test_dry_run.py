"""--dry-run executes every check and leaves no trace."""

import json
import os
import subprocess
import sys
import unittest

from helpers import ROOT, LedgerTestCase


class DryRunTests(LedgerTestCase):
    def setUp(self):
        super().setUp()
        self.make_template()

    def snapshot(self):
        tables = ("tickets", "ticket_auditables", "ticket_categories", "attachments", "tickets_log", "auditables_log")
        return {t: self.count(t) for t in tables}

    def test_dry_run_returns_the_result_but_writes_nothing(self):
        before = self.snapshot()
        result = self.ok("ticket-writer", "ticket.create", {"template": {"name": "bug-triage"}, "title": "Dry"}, dry_run=True)
        self.assertEqual(result["code"], "TIX-000001")
        self.assertEqual(result["auditables"], ["reproduce", "fix", "qa_signoff"])
        self.assertEqual(self.snapshot(), before)

    def test_dry_run_still_reports_errors(self):
        code = self.make_ticket()
        self.fails("REQUIRED_PENDING", "ticket-writer", "ticket.close", {"ticket": code, "reason": "too early"}, dry_run=True)

    def test_dry_run_attach_leaves_no_file(self):
        code = self.make_ticket()
        f = self.tmp / "draft.txt"
        f.write_text("fictional draft\n", encoding="utf-8")
        self.ok("auditable-writer", "auditable.attach", {"ticket": code, "path": str(f)}, dry_run=True)
        attachments = self.tmp / "attachments"
        self.assertFalse(any(p.is_file() for p in attachments.rglob("*")) if attachments.exists() else False)
        self.assertEqual(self.count("attachments"), 0)

    def test_dry_run_request_id_can_be_reused_for_the_real_run(self):
        code = self.make_ticket()
        payload = {"ticket": code, "text": "rehearsal"}
        self.ok("auditable-writer", "auditable.comment", payload, dry_run=True, request_id="rehearsal-000001")
        self.ok("auditable-writer", "auditable.comment", payload, request_id="rehearsal-000001")

    def test_cli_exec_dry_run(self):
        env = {**os.environ, "ATL_DB": str(self.db)}
        envelope = {"contract_version": "1.0", "id": "cli-dry-run-0001", "operation": "ticket.create",
                    "requester": {"kind": "human", "id": "demo-user"},
                    "payload": {"template": {"name": "bug-triage"}, "title": "CLI dry run"}}
        before = self.snapshot()
        out = subprocess.run([sys.executable, "-m", "agent_ticket_ledger", "exec", "--actor", "ticket-writer", "--dry-run",
                              "--json", json.dumps(envelope)], cwd=ROOT, env=env, capture_output=True, text=True)
        self.assertEqual(out.returncode, 0, out.stderr)
        response = json.loads(out.stdout)
        self.assertTrue(response["ok"] and response["dry_run"])
        self.assertEqual(self.snapshot(), before)


if __name__ == "__main__":
    unittest.main()
