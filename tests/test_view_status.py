"""v_tickets computes status on read; nothing is stored."""

import unittest

from helpers import LedgerTestCase


class ComputedStatusTests(LedgerTestCase):
    def setUp(self):
        super().setUp()
        self.make_template()
        self.code = self.make_ticket()

    def set_state(self, key, state):
        self.ok("auditable-writer", "auditable.set_state", {"ticket": self.code, "key": key, "state": state})

    def test_tickets_table_has_no_status_column(self):
        conn = self.raw()
        try:
            columns = {r["name"] for r in conn.execute("PRAGMA table_info(tickets)")}
            view_columns = {r["name"] for r in conn.execute("PRAGMA table_info(v_tickets)")}
        finally:
            conn.close()
        self.assertNotIn("status", columns)
        self.assertNotIn("last_activity", columns)
        self.assertTrue({"status", "pending_auditables", "last_activity"} <= view_columns)

    def test_status_lifecycle(self):
        self.assertEqual(self.status(self.code), "in_progress")
        self.set_state("reproduce", "paused")
        self.set_state("fix", "paused")
        self.set_state("qa_signoff", "paused")
        self.assertEqual(self.status(self.code), "paused")
        self.set_state("reproduce", "resolved")
        self.set_state("fix", "not_applicable")
        self.assertEqual(self.status(self.code), "paused")
        self.set_state("qa_signoff", "open")
        self.assertEqual(self.status(self.code), "in_progress")
        self.ok("auditable-writer", "auditable.sign", {"ticket": self.code, "key": "qa_signoff", "signer": "ReviewerBot",
                                                       "signer_kind": "agent"})
        self.assertEqual(self.status(self.code), "ready_to_close")
        self.ok("ticket-writer", "ticket.close", {"ticket": self.code, "reason": "done"})
        self.assertEqual(self.status(self.code), "closed")
        self.ok("ticket-writer", "ticket.reopen", {"ticket": self.code, "reason": "regression found"})
        self.assertEqual(self.status(self.code), "ready_to_close")
        self.ok("ticket-writer", "ticket.cancel", {"ticket": self.code, "reason": "duplicate of another ticket"})
        self.assertEqual(self.status(self.code), "cancelled")

    def test_comments_and_deleted_auditables_do_not_count(self):
        self.ok("auditable-writer", "auditable.add", {"ticket": self.code, "key": "docs", "type": "task"})
        self.ok("auditable-writer", "auditable.comment", {"ticket": self.code, "text": "just a note"})
        self.set_state("reproduce", "resolved")
        self.set_state("fix", "resolved")
        self.ok("auditable-writer", "auditable.sign", {"ticket": self.code, "key": "qa_signoff", "signer": "ReviewerBot",
                                                       "signer_kind": "agent"})
        self.assertEqual(self.status(self.code), "in_progress")  # 'docs' is still open
        self.ok("auditable-writer", "auditable.delete", {"ticket": self.code, "key": "docs", "reason": "not needed"})
        view = self.ok("gateway", "ticket.view", {"ticket": self.code})
        self.assertEqual(view["status"], "ready_to_close")
        self.assertEqual(view["pending_auditables"], 0)
        comment = [a for a in view["auditables"] if a["type"] == "comment"][0]
        self.assertIsNone(comment["state"])

    def test_closed_ticket_locks_its_auditables(self):
        self.ok("ticket-writer", "ticket.close", {"ticket": self.code, "reason": "forced", "force": True})
        self.fails("TICKET_LOCKED", "auditable-writer", "auditable.comment", {"ticket": self.code, "text": "late"})

    def test_required_pending_blocks_close(self):
        error = self.fails("REQUIRED_PENDING", "ticket-writer", "ticket.close", {"ticket": self.code, "reason": "early"})
        self.assertEqual(error["details"], ["reproduce"])

    def test_optimistic_concurrency(self):
        self.set_state("fix", "paused")
        error = self.fails("CONFLICT", "auditable-writer", "auditable.set_state",
                           {"ticket": self.code, "key": "fix", "state": "resolved", "expected_state": "open"})
        self.assertEqual(error["details"]["current_state"], "paused")

    def test_signature_only_resolves_by_signing(self):
        self.fails("INVALID_PAYLOAD", "auditable-writer", "auditable.set_state",
                   {"ticket": self.code, "key": "qa_signoff", "state": "resolved"})

    def test_list_filters_by_computed_status(self):
        other = self.make_ticket("Second fictional bug")
        self.ok("ticket-writer", "ticket.cancel", {"ticket": other, "reason": "duplicate"})
        listed = self.ok("gateway", "ticket.list", {})
        self.assertEqual([t["code"] for t in listed["tickets"]], [self.code])
        cancelled = self.ok("gateway", "ticket.list", {"status": "cancelled"})
        self.assertEqual([t["code"] for t in cancelled["tickets"]], [other])


if __name__ == "__main__":
    unittest.main()
