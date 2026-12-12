"""batch: one transaction, all or nothing."""

import json
import unittest

from helpers import LedgerTestCase


class BatchTests(LedgerTestCase):
    def setUp(self):
        super().setUp()
        self.make_template()
        self.code = self.make_ticket()

    def test_failing_step_rolls_back_every_previous_step(self):
        tables = ("ticket_auditables", "alarms", "auditables_log")
        before = {t: self.count(t) for t in tables}
        error = self.fails("NOT_FOUND", "auditable-writer", "batch", {"steps": [
            {"operation": "auditable.comment", "payload": {"ticket": self.code, "text": "will be rolled back"}},
            {"operation": "auditable.schedule_alarm", "payload": {"ticket": self.code, "key": "fix", "due_date": "2030-02-01"}},
            {"operation": "auditable.set_state", "payload": {"ticket": self.code, "key": "missing", "state": "resolved"}},
        ]})
        self.assertEqual(error["details"]["step"], 2)
        self.assertIn("nothing was written", error["message"])
        self.assertEqual({t: self.count(t) for t in tables}, before)

    def test_integrity_failure_in_a_step_rolls_back(self):
        before = self.log_rows()
        self.fails("INTEGRITY_ERROR", "auditable-writer", "batch", {"steps": [
            {"operation": "auditable.set_state", "payload": {"ticket": self.code, "key": "fix", "state": "resolved"}},
            {"operation": "auditable.delete", "payload": {"ticket": self.code, "key": "reproduce", "reason": "required one"}},
        ]})
        self.assertEqual(self.log_rows(), before)
        view = self.ok("gateway", "ticket.view", {"ticket": self.code})
        self.assertEqual({a["key"]: a["state"] for a in view["auditables"]}["fix"], "open")

    def test_successful_batch_is_tagged_in_the_log(self):
        result = self.ok("auditable-writer", "batch", {"steps": [
            {"operation": "auditable.set_state", "payload": {"ticket": self.code, "key": "reproduce", "state": "resolved"}},
            {"operation": "auditable.comment", "payload": {"ticket": self.code, "text": "done"}},
        ]}, request_id="batch-ok-000001")
        self.assertEqual(len(result["steps"]), 2)
        conn = self.raw()
        try:
            metas = [json.loads(r[0])["_meta"] for r in conn.execute(
                "SELECT after_json FROM auditables_log WHERE request_id = 'batch-ok-000001' ORDER BY id")]
        finally:
            conn.close()
        self.assertEqual([m["step"] for m in metas], [0, 1])
        self.assertTrue(all(m["batch"] == "batch-ok-000001" for m in metas))

    def test_batch_steps_respect_single_writer(self):
        before = self.log_rows()
        self.fails("PERMISSION_DENIED", "auditable-writer", "batch", {"steps": [
            {"operation": "auditable.comment", "payload": {"ticket": self.code, "text": "ok"}},
            {"operation": "ticket.close", "payload": {"ticket": self.code, "reason": "not my table", "force": True}},
        ]})
        self.assertEqual(self.log_rows(), before)

    def test_gateway_batch_spans_several_owners_atomically(self):
        self.ok("gateway", "batch", {"steps": [
            {"operation": "auditable.set_state", "payload": {"ticket": self.code, "key": "reproduce", "state": "resolved"}},
            {"operation": "ticket.close", "payload": {"ticket": self.code, "reason": "closing with a pending signature", "force": True}},
        ]})
        self.assertEqual(self.status(self.code), "closed")

    def test_reads_and_nested_batches_are_rejected(self):
        self.fails("INVALID_PAYLOAD", "gateway", "batch", {"steps": [{"operation": "ticket.list", "payload": {}}]})
        self.fails("INVALID_PAYLOAD", "gateway", "batch", {"steps": [{"operation": "batch", "payload": {"steps": []}}]})

    def test_duplicate_request_id_is_not_executed_twice(self):
        payload = {"ticket": self.code, "text": "once"}
        self.ok("auditable-writer", "auditable.comment", payload, request_id="dup-req-000001")
        before = self.log_rows()
        self.fails("DUPLICATE_REQUEST", "auditable-writer", "auditable.comment", payload, request_id="dup-req-000001")
        self.assertEqual(self.log_rows(), before)


if __name__ == "__main__":
    unittest.main()
