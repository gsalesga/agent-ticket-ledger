"""Shared fixtures for the test suite (all data is fictional)."""

from __future__ import annotations

import itertools
import shutil
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from agent_ticket_ledger import CONTRACT_VERSION  # noqa: E402
from agent_ticket_ledger.contracts import Contracts  # noqa: E402
from agent_ticket_ledger.db import connect, init_db  # noqa: E402
from agent_ticket_ledger.engine import execute, seed_auditable_types  # noqa: E402
from agent_ticket_ledger.paths import contracts_dir, schema_path, seed_path  # noqa: E402

CONTRACTS = Contracts(contracts_dir())
_ids = itertools.count(1)


class LedgerTestCase(unittest.TestCase):
    """A fresh, seeded ledger in a temporary directory for every test."""

    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="atl-test-"))
        self.db = self.tmp / "ledger.db"
        init_db(self.db, schema_path())
        seeded = seed_auditable_types(self.db, seed_path(), contracts=CONTRACTS)
        self.assertTrue(seeded["ok"], seeded)

    def tearDown(self) -> None:
        shutil.rmtree(self.tmp, ignore_errors=True)

    # -- helpers ---------------------------------------------------------
    def run_op(self, actor: str, operation: str, payload: dict, *, dry_run: bool = False,
               requester: str = "AgentA", request_id: str | None = None) -> dict:
        envelope = {"contract_version": CONTRACT_VERSION, "id": request_id or f"test-{next(_ids):06d}",
                    "operation": operation, "requester": {"kind": "agent", "id": requester}, "payload": payload}
        return execute(self.db, actor, envelope, dry_run=dry_run, contracts=CONTRACTS)

    def ok(self, actor: str, operation: str, payload: dict, **kw) -> dict:
        response = self.run_op(actor, operation, payload, **kw)
        self.assertTrue(response["ok"], response)
        return response["result"]

    def fails(self, code: str, actor: str, operation: str, payload: dict, **kw) -> dict:
        response = self.run_op(actor, operation, payload, **kw)
        self.assertFalse(response["ok"], response)
        self.assertEqual(response["error"]["code"], code, response)
        return response["error"]

    def raw(self) -> sqlite3.Connection:
        """A connection WITHOUT the authorizer: simulates someone bypassing the engine."""
        conn = sqlite3.connect(str(self.db), isolation_level=None)
        conn.row_factory = sqlite3.Row
        return conn

    def as_role(self, role: str) -> sqlite3.Connection:
        return connect(self.db, role)

    def count(self, table: str) -> int:
        conn = self.raw()
        try:
            return conn.execute(f"SELECT count(*) FROM {table}").fetchone()[0]
        finally:
            conn.close()

    def log_rows(self) -> int:
        return sum(self.count(t) for t in ("tickets_log", "auditables_log", "templates_log"))

    def status(self, code: str) -> str:
        return self.ok("gateway", "ticket.view", {"ticket": code})["status"]

    def make_template(self, name: str = "bug-triage") -> None:
        self.ok("template-writer", "category.create", {"name": "engineering"}, requester="ReviewerBot")
        self.ok("template-writer", "template.create", {
            "name": name, "default_categories": ["engineering"],
            "auditables": [
                {"key": "reproduce", "type": "task", "title": "Reproduce", "required": True},
                {"key": "fix", "type": "task", "title": "Fix"},
                {"key": "qa_signoff", "type": "signature", "title": "QA sign-off"},
            ]}, requester="ReviewerBot")
        self.ok("template-writer", "template.publish", {"name": name, "version": 1}, requester="ReviewerBot")

    def make_ticket(self, title: str = "Fictional bug") -> str:
        return self.ok("ticket-writer", "ticket.create", {"template": {"name": "bug-triage"}, "title": title})["code"]
