"""SHA-256 hash chains and tamper detection."""

import subprocess
import sys
import unittest

from helpers import ROOT, LedgerTestCase

from agent_ticket_ledger.chain import GENESIS, verify_all
from agent_ticket_ledger.db import open_db


class HashChainTests(LedgerTestCase):
    def setUp(self):
        super().setUp()
        self.make_template()
        self.code = self.make_ticket()
        self.ok("auditable-writer", "auditable.set_state", {"ticket": self.code, "key": "reproduce", "state": "resolved"})
        self.ok("auditable-writer", "auditable.comment", {"ticket": self.code, "text": "Fictional note"})

    def verify(self):
        conn = open_db(self.db, "admin")
        try:
            return verify_all(conn, self.tmp / "attachments")
        finally:
            conn.close()

    def test_clean_ledger_verifies(self):
        report = self.verify()
        self.assertTrue(report["ok"], report)
        self.assertTrue(all(log["rows"] > 0 for log in report["logs"]))

    def test_chain_links_every_row_to_the_previous_one(self):
        conn = self.raw()
        try:
            for log in ("tickets_log", "auditables_log", "templates_log"):
                rows = conn.execute(f"SELECT hash_prev, hash FROM {log} ORDER BY id").fetchall()
                self.assertEqual(rows[0]["hash_prev"], GENESIS)
                for prev, row in zip(rows, rows[1:]):
                    self.assertEqual(row["hash_prev"], prev["hash"])
        finally:
            conn.close()

    def tamper(self, *statements):
        """Simulate an attacker with raw file access: drop the trigger, then edit."""
        conn = self.raw()
        try:
            conn.execute("DROP TRIGGER auditables_log_no_update")
            conn.execute("DROP TRIGGER auditables_log_no_delete")
            for sql in statements:
                conn.execute(sql)
        finally:
            conn.close()

    def test_modified_row_is_detected(self):
        self.tamper("UPDATE auditables_log SET requester_id = 'someone-else' WHERE id = 7")
        report = self.verify()
        self.assertFalse(report["ok"])
        problems = [p for log in report["logs"] for p in log["problems"]]
        self.assertEqual([(p["id"], p["problem"].split(":")[0]) for p in problems], [(7, "content hash mismatch")])

    def test_deleted_row_is_detected(self):
        self.tamper("DELETE FROM auditables_log WHERE id = 3")
        report = self.verify()
        self.assertFalse(report["ok"])
        problems = [p for log in report["logs"] for p in log["problems"]]
        self.assertEqual(problems[0]["id"], 4)
        self.assertIn("broken link", problems[0]["problem"])

    def test_rehashing_one_row_still_breaks_the_next_link(self):
        conn = self.raw()
        try:
            row = conn.execute("SELECT * FROM auditables_log WHERE id = 6").fetchone()
        finally:
            conn.close()
        from agent_ticket_ledger.chain import CONTENT_COLUMNS, row_hash
        values = [row[c] for c in CONTENT_COLUMNS]
        values[CONTENT_COLUMNS.index("requester_id")] = "forger"
        forged = row_hash(row["hash_prev"], values)
        self.tamper(f"UPDATE auditables_log SET requester_id = 'forger', hash = '{forged}' WHERE id = 6")
        report = self.verify()
        problems = [p for log in report["logs"] for p in log["problems"]]
        self.assertEqual([p["id"] for p in problems], [7])
        self.assertIn("broken link", problems[0]["problem"])

    def test_tampered_attachment_is_detected(self):
        f = self.tmp / "report.txt"
        f.write_text("fictional report v1\n", encoding="utf-8")
        result = self.ok("auditable-writer", "auditable.attach", {"ticket": self.code, "key": "fix", "path": str(f)})
        self.assertTrue(self.verify()["ok"])
        (self.tmp / "attachments" / result["path"]).write_text("edited afterwards\n", encoding="utf-8")
        report = self.verify()
        self.assertFalse(report["ok"])
        self.assertEqual(len(report["attachment_problems"]), 1)

    def test_cli_verify_exit_codes(self):
        cmd = [sys.executable, "-m", "agent_ticket_ledger", "verify", "--db", str(self.db)]
        clean = subprocess.run(cmd, cwd=ROOT, capture_output=True, text=True)
        self.assertEqual(clean.returncode, 0, clean.stderr)
        self.assertIn("no tampering detected", clean.stdout)
        self.tamper("UPDATE auditables_log SET operation = 'auditable.forged' WHERE id = 2")
        broken = subprocess.run(cmd, cwd=ROOT, capture_output=True, text=True)
        self.assertEqual(broken.returncode, 3)
        self.assertIn("TAMPERING", broken.stdout)


if __name__ == "__main__":
    unittest.main()
