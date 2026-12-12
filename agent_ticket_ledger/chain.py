"""SHA-256 hash chains for the append-only logs, and integrity verification.

Each log row stores hash_prev (the hash of the previous row in the same log, or
64 zeros for the first row) and hash = SHA-256(hash_prev + "|" + canonical JSON
of the row's content fields). Editing, inserting or deleting any row in the
middle of a log breaks the chain, and "verify" reports exactly where.
"""

from __future__ import annotations

import hashlib
import json
import sqlite3
from pathlib import Path
from typing import Any

from .db import LOG_TABLES

GENESIS = "0" * 64
CONTENT_COLUMNS = (
    "ts", "request_id", "actor", "requester_kind", "requester_id", "operation",
    "table_name", "entity_id", "ticket_id", "before_json", "after_json",
)


def canonical(obj: Any) -> str:
    """Deterministic JSON used for hashing and for the before/after snapshots."""
    return json.dumps(obj, sort_keys=True, ensure_ascii=False, separators=(",", ":"))


def sha256_hex(data: bytes | str) -> str:
    return hashlib.sha256(data if isinstance(data, bytes) else data.encode("utf-8")).hexdigest()


def row_hash(hash_prev: str, values: list) -> str:
    return sha256_hex(hash_prev + "|" + canonical(values))


def append(conn: sqlite3.Connection, table: str, fields: dict) -> str:
    """Append one row to *table*, chained to the current head. Returns the new hash."""
    if table not in LOG_TABLES:
        raise ValueError(f"not a log table: {table}")
    head = conn.execute(f"SELECT hash FROM {table} ORDER BY id DESC LIMIT 1").fetchone()
    prev = head[0] if head else GENESIS
    values = [fields.get(col) for col in CONTENT_COLUMNS]
    digest = row_hash(prev, values)
    cols = ", ".join(CONTENT_COLUMNS + ("hash_prev", "hash"))
    marks = ", ".join("?" * (len(CONTENT_COLUMNS) + 2))
    conn.execute(f"INSERT INTO {table} ({cols}) VALUES ({marks})", (*values, prev, digest))
    return digest


def verify_log(conn: sqlite3.Connection, table: str) -> dict:
    """Recompute the chain of one log. Returns rows, head hash and problems found."""
    problems = []
    expected_prev = GENESIS
    count = 0
    head = GENESIS
    cols = ", ".join(("id",) + CONTENT_COLUMNS + ("hash_prev", "hash"))
    for row in conn.execute(f"SELECT {cols} FROM {table} ORDER BY id"):
        count += 1
        values = [row[c] for c in CONTENT_COLUMNS]
        if row["hash_prev"] != expected_prev:
            problems.append({"log": table, "id": row["id"], "problem": "broken link: hash_prev does not match previous row"})
        if row_hash(row["hash_prev"], values) != row["hash"]:
            problems.append({"log": table, "id": row["id"], "problem": "content hash mismatch: row was modified"})
        expected_prev = row["hash"]
        head = row["hash"]
    return {"log": table, "rows": count, "head": head, "ok": not problems, "problems": problems}


def verify_attachments(conn: sqlite3.Connection, attachments_dir: Path) -> list:
    problems = []
    for row in conn.execute("SELECT id, path, sha256, size FROM attachments ORDER BY id"):
        f = attachments_dir / row["path"]
        if not f.is_file():
            problems.append({"attachment": row["id"], "problem": f"missing file: {row['path']}"})
            continue
        data = f.read_bytes()
        if len(data) != row["size"] or sha256_hex(data) != row["sha256"]:
            problems.append({"attachment": row["id"], "problem": f"file content does not match its recorded SHA-256: {row['path']}"})
    return problems


def verify_signatures(conn: sqlite3.Connection) -> list:
    problems = []
    query = (
        "SELECT s.id, s.signer, s.signer_kind, s.note, s.signed_at, s.fingerprint, t.code, a.key "
        "FROM signatures s JOIN tickets t ON t.id = s.ticket_id JOIN ticket_auditables a ON a.id = s.ticket_auditable_id ORDER BY s.id"
    )
    for row in conn.execute(query):
        if signature_fingerprint(row["code"], row["key"], row["signer"], row["signer_kind"], row["note"], row["signed_at"]) != row["fingerprint"]:
            problems.append({"signature": row["id"], "problem": "fingerprint mismatch"})
    return problems


def signature_fingerprint(ticket_code: str, key: str, signer: str, signer_kind: str, note: str, signed_at: str) -> str:
    return sha256_hex(canonical({"ticket": ticket_code, "auditable": key, "signer": signer,
                                 "signer_kind": signer_kind, "note": note, "signed_at": signed_at}))


def verify_all(conn: sqlite3.Connection, attachments_dir: Path | None = None) -> dict:
    """Full integrity report: hash chains, SQLite integrity, foreign keys, signatures, attachments."""
    logs = [verify_log(conn, t) for t in LOG_TABLES]
    integrity = [r[0] for r in conn.execute("PRAGMA integrity_check")]
    fk = [dict(zip(("table", "rowid", "parent", "fkid"), tuple(r))) for r in conn.execute("PRAGMA foreign_key_check")]
    signatures = verify_signatures(conn)
    attachments = verify_attachments(conn, attachments_dir) if attachments_dir is not None else []
    ok = all(l["ok"] for l in logs) and integrity == ["ok"] and not fk and not signatures and not attachments
    return {"ok": ok, "logs": logs, "integrity_check": integrity, "foreign_key_violations": fk,
            "signature_problems": signatures, "attachment_problems": attachments}
