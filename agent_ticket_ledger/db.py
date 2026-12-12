"""SQLite connections with single-writer isolation enforced by sqlite3's authorizer.

Every connection is opened *as a role*. The authorizer callback is consulted by
SQLite while each statement is prepared, so a write against a table owned by
another role fails with "not authorized" before a single row is touched, no
matter which code path issued it.
"""

from __future__ import annotations

import re
import sqlite3
from pathlib import Path

from . import SCHEMA_VERSION
from .errors import LedgerError

AUDITABLE_WRITER = "auditable-writer"
TEMPLATE_WRITER = "template-writer"
TICKET_WRITER = "ticket-writer"
GATEWAY = "gateway"
ADMIN = "admin"

ROLES = (AUDITABLE_WRITER, TEMPLATE_WRITER, TICKET_WRITER, GATEWAY, ADMIN)
WRITER_ROLES = (AUDITABLE_WRITER, TEMPLATE_WRITER, TICKET_WRITER)

# One table, one writer.
TABLE_OWNER = {
    "auditable_types": AUDITABLE_WRITER,
    "ticket_auditables": AUDITABLE_WRITER,
    "attachments": AUDITABLE_WRITER,
    "signatures": AUDITABLE_WRITER,
    "alarms": AUDITABLE_WRITER,
    "auditables_log": AUDITABLE_WRITER,
    "templates": TEMPLATE_WRITER,
    "categories": TEMPLATE_WRITER,
    "templates_log": TEMPLATE_WRITER,
    "tickets": TICKET_WRITER,
    "ticket_categories": TICKET_WRITER,
    "tickets_log": TICKET_WRITER,
}

# Each writer appends only to its own hash-chained log.
LOG_OF_ROLE = {
    AUDITABLE_WRITER: "auditables_log",
    TEMPLATE_WRITER: "templates_log",
    TICKET_WRITER: "tickets_log",
}
LOG_TABLES = ("tickets_log", "auditables_log", "templates_log")

_WRITE_ACTIONS = {sqlite3.SQLITE_INSERT, sqlite3.SQLITE_UPDATE, sqlite3.SQLITE_DELETE}
_DDL_ACTIONS = {
    getattr(sqlite3, name) for name in dir(sqlite3) if re.match(r"SQLITE_(CREATE|DROP)_", name)
} | {sqlite3.SQLITE_ALTER_TABLE}
_BLOCKED_ACTIONS = {sqlite3.SQLITE_ATTACH, sqlite3.SQLITE_DETACH}
_FREE_PRAGMAS = {"busy_timeout", "foreign_keys", "integrity_check", "foreign_key_check", "query_only"}
_READ_ONLY_PRAGMAS = {"user_version", "journal_mode", "table_info", "index_list"}


def make_authorizer(role: str, schema_mode: bool = False):
    """Build the authorizer callback for *role*.

    schema_mode=True is used only by "init" (admin) to create the schema.
    """
    if role not in ROLES:
        raise LedgerError("PERMISSION_DENIED", f"unknown role: {role!r}", {"roles": list(ROLES)})

    def authorize(action, arg1, arg2, db_name, source):  # noqa: ARG001 - sqlite3 signature
        if schema_mode:
            return sqlite3.SQLITE_OK
        if action in _WRITE_ACTIONS:
            if arg1 and arg1.startswith("sqlite_"):
                return sqlite3.SQLITE_OK
            return sqlite3.SQLITE_OK if TABLE_OWNER.get(arg1) == role else sqlite3.SQLITE_DENY
        if action in _DDL_ACTIONS or action in _BLOCKED_ACTIONS:
            return sqlite3.SQLITE_DENY
        if action == sqlite3.SQLITE_PRAGMA:
            if arg1 in _FREE_PRAGMAS or (arg1 in _READ_ONLY_PRAGMAS and arg2 is None):
                return sqlite3.SQLITE_OK
            return sqlite3.SQLITE_DENY
        return sqlite3.SQLITE_OK

    return authorize


def connect(path: str | Path, role: str, schema_mode: bool = False) -> sqlite3.Connection:
    """Open a connection bound to *role* (autocommit mode; transactions are explicit)."""
    conn = sqlite3.connect(str(path), timeout=10, isolation_level=None, cached_statements=0)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA busy_timeout = 10000")
    conn.execute("PRAGMA foreign_keys = ON")
    conn.set_authorizer(make_authorizer(role, schema_mode))
    return conn


def set_role(conn: sqlite3.Connection, role: str) -> None:
    """Switch the identity of an open connection (SQLite re-prepares statements)."""
    conn.set_authorizer(make_authorizer(role))


def open_db(path: str | Path, role: str) -> sqlite3.Connection:
    """Open an initialised ledger, checking the schema version."""
    p = Path(path)
    if not p.exists():
        raise LedgerError("DB_NOT_INITIALIZED", f"database not found: {p} (run 'init' first)")
    conn = connect(p, role)
    version = conn.execute("PRAGMA user_version").fetchone()[0]
    if version != SCHEMA_VERSION:
        conn.close()
        raise LedgerError("DB_NOT_INITIALIZED", f"unexpected schema version {version}; expected {SCHEMA_VERSION}")
    return conn


def init_db(path: str | Path, schema_path: str | Path) -> None:
    """Create a new ledger from schema.sql. Refuses to touch an existing file."""
    p = Path(path)
    if p.exists():
        raise LedgerError("ALREADY_INITIALIZED", f"database already exists: {p}")
    p.parent.mkdir(parents=True, exist_ok=True)
    sql = Path(schema_path).read_text(encoding="utf-8")
    conn = connect(p, ADMIN, schema_mode=True)
    try:
        conn.executescript(sql)
        mode = conn.execute("PRAGMA journal_mode").fetchone()[0]
        if mode.lower() != "wal":
            raise LedgerError("INTERNAL", f"could not enable WAL mode (got {mode!r})")
    except Exception:
        conn.close()
        for suffix in ("", "-wal", "-shm"):
            Path(str(p) + suffix).unlink(missing_ok=True)
        raise
    conn.close()


def sqlite_error(exc: sqlite3.Error, role: str) -> LedgerError:
    """Translate a sqlite3 exception into a LedgerError."""
    msg = str(exc)
    if "not authorized" in msg:
        return LedgerError("PERMISSION_DENIED", f"role {role!r} tried to write a table it does not own; SQLite refused", {"sqlite": msg})
    if isinstance(exc, sqlite3.IntegrityError):
        return LedgerError("INTEGRITY_ERROR", f"the database rejected the change: {msg}")
    if "locked" in msg or "busy" in msg:
        return LedgerError("DB_BUSY", "database is busy; retry with the same request id")
    return LedgerError("INTERNAL", f"database error: {msg}")
