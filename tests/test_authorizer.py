"""Single-writer isolation: SQLite itself refuses writes to tables a role does not own."""

import json
import sqlite3
import unittest

from helpers import CONTRACTS, LedgerTestCase  # noqa: F401

from agent_ticket_ledger.db import ROLES, TABLE_OWNER, make_authorizer
from agent_ticket_ledger.engine import Context, OPERATIONS
from agent_ticket_ledger.errors import LedgerError


class AuthorizerTests(LedgerTestCase):
    def test_every_role_can_write_only_its_own_tables(self):
        for role in ROLES:
            conn = self.as_role(role)
            try:
                for table, owner in TABLE_OWNER.items():
                    sql = f"UPDATE {table} SET rowid = rowid WHERE 0"
                    if owner == role:
                        conn.execute(sql)  # prepared and executed: allowed
                    else:
                        with self.assertRaises(sqlite3.DatabaseError, msg=f"{role} -> {table}") as cm:
                            conn.execute(sql)
                        self.assertIn("not authorized", str(cm.exception))
            finally:
                conn.close()

    def test_real_insert_into_foreign_table_is_rejected(self):
        self.make_template()
        conn = self.as_role("auditable-writer")
        try:
            with self.assertRaises(sqlite3.DatabaseError) as cm:
                conn.execute("INSERT INTO tickets (code, template_id, title, requester_kind, requester_id, created_by, created_at) "
                             "VALUES ('TIX-000099', 1, 'forged', 'agent', 'x', 'x', '2030-01-01T00:00:00Z')")
            self.assertIn("not authorized", str(cm.exception))
        finally:
            conn.close()
        self.assertEqual(self.count("tickets"), 0)

    def test_gateway_and_admin_own_no_table(self):
        for role in ("gateway", "admin"):
            conn = self.as_role(role)
            try:
                for table in TABLE_OWNER:
                    with self.assertRaises(sqlite3.DatabaseError):
                        conn.execute(f"DELETE FROM {table} WHERE 0")
            finally:
                conn.close()

    def test_ddl_attach_and_dangerous_pragmas_are_denied(self):
        conn = self.as_role("ticket-writer")
        try:
            for sql in ("CREATE TABLE evil (x)", "DROP TRIGGER tickets_log_no_update", "DROP VIEW v_tickets",
                        "ALTER TABLE tickets ADD COLUMN status TEXT", "ATTACH DATABASE ':memory:' AS other",
                        "PRAGMA writable_schema = 1", "PRAGMA user_version = 99"):
                with self.assertRaises(sqlite3.DatabaseError, msg=sql):
                    conn.execute(sql)
            self.assertEqual(conn.execute("PRAGMA user_version").fetchone()[0], 1)
        finally:
            conn.close()

    def test_unknown_role_is_rejected(self):
        with self.assertRaises(LedgerError):
            make_authorizer("root")
        error = self.fails("PERMISSION_DENIED", "root", "ticket.list", {})
        self.assertIn("unknown role", error["message"])

    def test_engine_rejects_operation_of_another_writer_without_side_effects(self):
        self.make_template()
        code = self.make_ticket()
        before = self.log_rows()
        error = self.fails("PERMISSION_DENIED", "auditable-writer", "ticket.close", {"ticket": code, "reason": "not mine"})
        self.assertEqual(error["details"]["owner"], "ticket-writer")
        self.assertEqual(self.log_rows(), before)
        self.assertEqual(self.status(code), "in_progress")

    def test_authorizer_is_defence_in_depth_against_engine_bugs(self):
        """Even if the engine dispatched a handler under the wrong role, SQLite refuses the write."""
        self.make_template()
        code = self.make_ticket()
        conn = self.as_role("auditable-writer")
        try:
            envelope = {"id": "bug-simulation-0001", "requester": {"kind": "agent", "id": "AgentB"}}
            ctx = Context(conn, "auditable-writer", envelope, self.tmp / "attachments")
            conn.execute("BEGIN IMMEDIATE")
            with self.assertRaises(sqlite3.DatabaseError) as cm:
                OPERATIONS["ticket.close"].handler(ctx, {"ticket": code, "reason": "simulated engine bug", "force": True})
            self.assertIn("not authorized", str(cm.exception))
            conn.execute("ROLLBACK")
        finally:
            conn.close()
        self.assertEqual(self.status(code), "in_progress")

    def test_gateway_delegates_to_owner_and_is_recorded(self):
        self.make_template()
        code = self.make_ticket()
        self.ok("gateway", "auditable.set_state", {"ticket": code, "key": "reproduce", "state": "paused"}, requester="human-1")
        conn = self.raw()
        try:
            row = conn.execute("SELECT actor, after_json FROM auditables_log ORDER BY id DESC LIMIT 1").fetchone()
        finally:
            conn.close()
        self.assertEqual(row["actor"], "auditable-writer")
        self.assertEqual(json.loads(row["after_json"])["_meta"]["via"], "gateway")

    def test_ticket_create_writes_each_table_under_its_owner(self):
        self.make_template()
        self.make_ticket()
        conn = self.raw()
        try:
            t_ops = {r[0] for r in conn.execute("SELECT DISTINCT actor FROM tickets_log")}
            a_rows = conn.execute("SELECT actor, after_json FROM auditables_log WHERE operation = 'auditable.instantiate'").fetchall()
        finally:
            conn.close()
        self.assertEqual(t_ops, {"ticket-writer"})
        self.assertEqual(len(a_rows), 3)
        for row in a_rows:
            self.assertEqual(row["actor"], "auditable-writer")
            self.assertEqual(json.loads(row["after_json"])["_meta"]["origin_operation"], "ticket.create")


if __name__ == "__main__":
    unittest.main()
