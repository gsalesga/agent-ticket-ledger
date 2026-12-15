"""Selection auditables, ticket.update merge mode, ticket.export and the template daily_report flag (fictional data)."""

from __future__ import annotations

from helpers import LedgerTestCase

from agent_ticket_ledger.report import daily_report

TASK = {"key": "work", "type": "task", "title": "Work", "required": True}
PRIORITY = {"key": "priority", "type": "selection", "title": "Priority", "options": ["Low", "Medium", "High"],
            "data": {"values": ["Medium"]}}
LABELS = {"key": "labels", "type": "selection", "title": "Labels", "options": ["bug", "docs", "infra"], "multiple": True}


class Base(LedgerTestCase):
    def publish(self, name: str, auditables: list, **extra) -> None:
        self.ok("template-writer", "template.create", {"name": name, "auditables": auditables, **extra})
        self.ok("template-writer", "template.publish", {"name": name, "version": 1})

    def ticket(self, name: str, title: str = "Fictional") -> str:
        return self.ok("ticket-writer", "ticket.create", {"template": {"name": name}, "title": title})["code"]

    def view(self, code: str) -> dict:
        return self.ok("gateway", "ticket.view", {"ticket": code})


class SelectionTest(Base):

    def test_default_value_options_and_choice(self):
        self.publish("sel", [TASK, PRIORITY, LABELS])
        code = self.ticket("sel")
        auds = {a["key"]: a for a in self.view(code)["auditables"]}
        self.assertEqual(auds["priority"]["data"], {"options": ["Low", "Medium", "High"], "multiple": False, "values": ["Medium"]})
        self.assertIsNone(auds["priority"]["state"], "selections have no state")
        self.assertEqual(auds["labels"]["data"]["values"], [])
        self.ok("gateway", "auditable.select", {"ticket": code, "key": "priority", "values": ["High"]})
        self.ok("gateway", "auditable.select", {"ticket": code, "key": "labels", "values": ["bug", "infra"]})
        auds = {a["key"]: a for a in self.view(code)["auditables"]}
        self.assertEqual(auds["priority"]["data"]["values"], ["High"])
        self.assertEqual(auds["labels"]["data"]["values"], ["bug", "infra"])
        self.ok("gateway", "auditable.select", {"ticket": code, "key": "labels", "values": []})
        self.assertEqual({a["key"]: a for a in self.view(code)["auditables"]}["labels"]["data"]["values"], [])

    def test_invalid_choices_are_rejected(self):
        self.publish("sel", [TASK, PRIORITY, LABELS])
        code = self.ticket("sel")
        self.fails("INVALID_PAYLOAD", "gateway", "auditable.select", {"ticket": code, "key": "priority", "values": ["Urgent"]})
        self.fails("INVALID_PAYLOAD", "gateway", "auditable.select", {"ticket": code, "key": "priority", "values": ["Low", "High"]})
        self.fails("INVALID_PAYLOAD", "gateway", "auditable.select", {"ticket": code, "key": "labels", "values": ["bug", "bug"]})
        self.fails("INVALID_PAYLOAD", "gateway", "auditable.select", {"ticket": code, "key": "work", "values": ["x"]})
        self.assertEqual({a["key"]: a for a in self.view(code)["auditables"]}["priority"]["data"]["values"], ["Medium"])

    def test_bad_template_definitions_are_rejected(self):
        def bad(spec):
            self.fails("INVALID_PAYLOAD", "template-writer", "template.create", {"name": "bad", "auditables": [spec]})
        bad({"key": "s", "type": "selection"})                                            # options are required
        bad({"key": "s", "type": "selection", "options": ["A", "a"]})                     # duplicates ignoring case
        bad({"key": "s", "type": "selection", "options": ["A|B"]})                        # '|' is reserved
        bad({"key": "s", "type": "selection", "options": ["A"], "data": {"values": ["B"]}})
        bad({"key": "s", "type": "selection", "options": ["A", "B"], "data": {"values": ["A", "B"]}})  # not multiple
        bad({"key": "t", "type": "task", "options": ["A"]})                               # options only for selections

    def test_auditable_add_selection_and_locked_ticket(self):
        self.publish("sel", [TASK])
        code = self.ticket("sel")
        self.ok("gateway", "auditable.add", {"ticket": code, "key": "size", "type": "selection", "options": ["S", "M", "L"]})
        self.ok("gateway", "auditable.select", {"ticket": code, "key": "size", "values": ["M"]})
        self.ok("ticket-writer", "ticket.cancel", {"ticket": code, "reason": "Fictional"})
        self.fails("TICKET_LOCKED", "gateway", "auditable.select", {"ticket": code, "key": "size", "values": ["L"]})


class UpdateExportReportTest(Base):
    def test_update_merge_and_replace(self):
        self.publish("plain", [TASK])
        code = self.ticket("plain")
        self.ok("ticket-writer", "ticket.update", {"ticket": code, "data": {"a": 1, "b": 2}})
        self.ok("ticket-writer", "ticket.update", {"ticket": code, "data": {"b": None, "c": 3}, "mode": "merge"})
        self.assertEqual(self.view(code)["data"], {"a": 1, "c": 3})
        self.ok("ticket-writer", "ticket.update", {"ticket": code, "data": {"z": 9}})   # replace is the default
        self.assertEqual(self.view(code)["data"], {"z": 9})
        self.fails("INVALID_PAYLOAD", "ticket-writer", "ticket.update", {"ticket": code, "mode": "merge", "title": "x"})

    def test_export_filters_and_snapshot(self):
        self.ok("template-writer", "category.create", {"name": "Eng"})
        self.ok("template-writer", "category.create", {"name": "Reviews", "parent": "Eng"})
        self.publish("tagged", [TASK], default_categories=["Eng/Reviews"])
        self.publish("untagged", [TASK])
        first, second = self.ticket("tagged", "One"), self.ticket("untagged", "Two")
        third = self.ticket("tagged", "Three")
        self.ok("ticket-writer", "ticket.cancel", {"ticket": third, "reason": "Fictional"})
        everything = self.ok("gateway", "ticket.export", {})
        self.assertEqual((everything["total"], everything["returned"]), (2, 2))
        self.assertEqual([t["code"] for t in everything["tickets"]], [second, first], "most recent first")
        self.assertIn("auditables", everything["tickets"][0])
        self.assertEqual(self.ok("gateway", "ticket.export", {"template": "tagged"})["returned"], 1)
        self.assertEqual(self.ok("gateway", "ticket.export", {"category": "Eng"})["returned"], 1, "subtree included")
        self.assertEqual(self.ok("gateway", "ticket.export", {"include_cancelled": True})["returned"], 3)
        self.assertEqual(self.ok("gateway", "ticket.export", {"limit": 1})["returned"], 1)
        self.assertEqual(self.ok("gateway", "ticket.export", {"limit": 1})["total"], 2)
        self.fails("INVALID_PAYLOAD", "gateway", "ticket.export", {"category": "Missing"})
        self.fails("INVALID_PAYLOAD", "gateway", "ticket.export", {"limit": 501})

    def test_daily_report_flag(self):
        self.publish("always", [TASK])
        self.publish("never", [TASK], daily_report="never")
        self.publish("alarm", [TASK], daily_report="with_alarm")
        codes = {n: self.ticket(n, n) for n in ("always", "never", "alarm")}
        today = "2030-03-01"
        listed = lambda: sorted(t["title"] for t in daily_report(self.db, today)["open_tickets"])
        self.assertEqual(listed(), ["always"])
        self.ok("auditable-writer", "auditable.schedule_alarm",
                {"ticket": codes["alarm"], "key": "work", "due_date": "2030-06-01", "lead_days": 2})
        self.assertEqual(listed(), ["alarm", "always"])
        self.assertEqual(daily_report(self.db, today)["totals"]["in_progress"], 3, "totals still count every ticket")
        self.fails("INVALID_PAYLOAD", "template-writer", "template.create",
                   {"name": "x", "auditables": [TASK], "daily_report": "sometimes"})
