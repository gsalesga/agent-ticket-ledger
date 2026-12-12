"""Append-only and immutability triggers hold even for the owning role."""

import sqlite3
import unittest

from helpers import LedgerTestCase


class AppendOnlyTests(LedgerTestCase):
    def setUp(self):
        super().setUp()
        self.make_template()
        self.code = self.make_ticket()

    def assertBlocked(self, role, sql, fragment):
        conn = self.as_role(role)
        try:
            with self.assertRaises(sqlite3.IntegrityError) as cm:
                conn.execute(sql)
            self.assertIn(fragment, str(cm.exception))
        finally:
            conn.close()

    def test_logs_cannot_be_updated_or_deleted_even_by_their_owner(self):
        for role, log in (("ticket-writer", "tickets_log"), ("auditable-writer", "auditables_log"),
                          ("template-writer", "templates_log")):
            self.assertBlocked(role, f"UPDATE {log} SET operation = 'x'", "append-only")
            self.assertBlocked(role, f"DELETE FROM {log}", "append-only")

    def test_logs_are_protected_without_the_engine_too(self):
        conn = self.raw()
        try:
            with self.assertRaises(sqlite3.IntegrityError):
                conn.execute("UPDATE tickets_log SET actor = 'someone-else'")
            with self.assertRaises(sqlite3.IntegrityError):
                conn.execute("DELETE FROM auditables_log")
        finally:
            conn.close()

    def test_tickets_auditables_templates_are_never_deleted(self):
        self.assertBlocked("ticket-writer", "DELETE FROM tickets", "cannot be deleted")
        self.assertBlocked("auditable-writer", "DELETE FROM ticket_auditables", "cannot be deleted")
        self.assertBlocked("template-writer", "DELETE FROM templates", "cannot be deleted")
        self.assertBlocked("template-writer", "DELETE FROM categories", "cannot be deleted")
        self.assertBlocked("auditable-writer", "DELETE FROM auditable_types", "cannot be deleted")

    def test_published_template_is_immutable(self):
        self.assertBlocked("template-writer", "UPDATE templates SET definition = '{}' WHERE name = 'bug-triage'", "immutable")
        self.assertBlocked("template-writer", "UPDATE templates SET status = 'draft' WHERE name = 'bug-triage'", "forward")

    def test_active_auditable_type_is_immutable(self):
        self.assertBlocked("auditable-writer", "UPDATE auditable_types SET allowed_states = '[\"open\"]' WHERE code = 'task'",
                           "immutable")

    def test_ticket_origin_is_immutable(self):
        self.assertBlocked("ticket-writer", "UPDATE tickets SET requester_id = 'forged'", "immutable")
        self.assertBlocked("ticket-writer", "UPDATE tickets SET code = 'TIX-999999'", "immutable")

    def test_signatures_are_append_only_and_revoked_once(self):
        self.ok("auditable-writer", "auditable.sign", {"ticket": self.code, "key": "qa_signoff", "signer": "ReviewerBot",
                                                       "signer_kind": "agent"})
        self.assertBlocked("auditable-writer", "UPDATE signatures SET signer = 'forged'", "immutable")
        self.assertBlocked("auditable-writer", "DELETE FROM signatures", "cannot be deleted")
        self.ok("auditable-writer", "auditable.revoke_signature", {"ticket": self.code, "key": "qa_signoff", "reason": "signed too early"})
        self.assertBlocked("auditable-writer", "UPDATE signatures SET revoked_at = '2030-01-01T00:00:00Z', revoked_by = 'x', "
                                               "revoke_reason = 'again'", "exactly once")
        self.assertEqual(self.count("signatures"), 1)

    def test_attachments_are_immutable(self):
        f = self.tmp / "evidence.txt"
        f.write_text("fictional evidence\n", encoding="utf-8")
        self.ok("auditable-writer", "auditable.attach", {"ticket": self.code, "key": "fix", "path": str(f)})
        self.assertBlocked("auditable-writer", "UPDATE attachments SET sha256 = substr(sha256, 2) || '0'", "immutable")
        self.assertBlocked("auditable-writer", "DELETE FROM attachments", "cannot be deleted")

    def test_required_auditable_cannot_be_deleted(self):
        error = self.fails("INTEGRITY_ERROR", "auditable-writer", "auditable.delete",
                           {"ticket": self.code, "key": "reproduce", "reason": "try to drop it"})
        self.assertIn("required", error["message"])

    def test_invalid_state_is_rejected_by_trigger(self):
        self.assertBlocked("auditable-writer", "UPDATE ticket_auditables SET state = 'done' WHERE key = 'fix'", "state not allowed")


if __name__ == "__main__":
    unittest.main()
