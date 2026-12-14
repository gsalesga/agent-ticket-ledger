"""Publishing a template retires the previously published version (all data is fictional)."""

from __future__ import annotations

from helpers import LedgerTestCase

from agent_ticket_ledger.chain import verify_all

ITEMS = [{"key": "review", "type": "task", "title": "Review", "required": True}]


class TemplatePublishRetiresTest(LedgerTestCase):
    def draft(self, name: str = "pr-review") -> int:
        return self.ok("template-writer", "template.create", {"name": name, "auditables": ITEMS})["version"]

    def statuses(self, name: str = "pr-review") -> dict:
        conn = self.raw()
        try:
            return {r["version"]: r["status"] for r in
                    conn.execute("SELECT version, status FROM templates WHERE name = ? ORDER BY version", (name,))}
        finally:
            conn.close()

    def test_first_publication_retires_nothing(self):
        self.draft()
        result = self.ok("template-writer", "template.publish", {"name": "pr-review", "version": 1})
        self.assertEqual(result, {"name": "pr-review", "version": 1, "status": "published", "retired": []})

    def test_publishing_retires_previous_published_version(self):
        self.draft()
        self.ok("template-writer", "template.publish", {"name": "pr-review", "version": 1})
        code = self.ok("ticket-writer", "ticket.create", {"template": {"name": "pr-review"}, "title": "Fictional"})["code"]
        self.assertEqual(self.draft(), 2)
        result = self.ok("template-writer", "template.publish", {"name": "pr-review", "version": 2})
        self.assertEqual(result["retired"], [1])
        self.assertEqual(self.statuses(), {1: "retired", 2: "published"})

        conn = self.raw()
        try:
            ops = [r[0] for r in conn.execute("SELECT operation FROM templates_log ORDER BY id")]
            kept = conn.execute("SELECT t.version FROM tickets k JOIN templates t ON t.id = k.template_id WHERE k.code = ?",
                                (code,)).fetchone()[0]
        finally:
            conn.close()
        self.assertIn("template.supersede", ops)
        self.assertEqual(kept, 1, "tickets created with the retired version keep it")
        new = self.ok("ticket-writer", "ticket.create", {"template": {"name": "pr-review"}, "title": "Fictional 2"})
        self.assertEqual(new["template"]["version"], 2)
        self.fails("CONFLICT", "ticket-writer", "ticket.create",
                   {"template": {"name": "pr-review", "version": 1}, "title": "Fictional 3"})
        conn = self.raw()
        try:
            self.assertTrue(verify_all(conn, self.tmp / "attachments")["ok"])
        finally:
            conn.close()

    def test_other_templates_are_not_touched(self):
        self.draft("pr-review")
        self.ok("template-writer", "template.publish", {"name": "pr-review", "version": 1})
        self.draft("release-check")
        self.ok("template-writer", "template.publish", {"name": "release-check", "version": 1})
        self.draft("pr-review")
        self.ok("template-writer", "template.publish", {"name": "pr-review", "version": 2})
        self.assertEqual(self.statuses("release-check"), {1: "published"})

    def test_dry_run_changes_nothing(self):
        self.draft()
        self.ok("template-writer", "template.publish", {"name": "pr-review", "version": 1})
        self.draft()
        self.ok("template-writer", "template.publish", {"name": "pr-review", "version": 2}, dry_run=True)
        self.assertEqual(self.statuses(), {1: "published", 2: "draft"})

    def test_failed_publish_retires_nothing(self):
        self.draft()
        self.ok("template-writer", "template.publish", {"name": "pr-review", "version": 1})
        self.fails("CONFLICT", "template-writer", "template.publish", {"name": "pr-review", "version": 1})
        self.assertEqual(self.statuses(), {1: "published"})

    def test_manual_retire_no_longer_exists(self):
        self.draft()
        self.ok("template-writer", "template.publish", {"name": "pr-review", "version": 1})
        response = self.run_op("template-writer", "template.retire", {"name": "pr-review", "version": 1})
        self.assertFalse(response["ok"], response)
        self.assertEqual(self.statuses(), {1: "published"})
