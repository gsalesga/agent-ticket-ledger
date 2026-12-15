"""The operation engine: envelopes in, responses out, one atomic transaction per request.

Flow of a request:
  1. validate the envelope and its payload against contracts/ (stdlib JSON Schema);
  2. resolve which writer role owns each operation (single-writer rule);
  3. open ONE transaction, run each operation with the connection's authorizer
     switched to the owning role, and append every change to that role's
     hash-chained log in the same transaction;
  4. COMMIT, or ROLLBACK on any error or when dry_run=True.
"""

from __future__ import annotations

import json
import re
import sqlite3
import uuid
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable

from . import CONTRACT_VERSION
from .chain import append, canonical, sha256_hex, signature_fingerprint
from .contracts import Contracts
from .db import (AUDITABLE_WRITER, GATEWAY, LOG_OF_ROLE, LOG_TABLES, ROLES, TEMPLATE_WRITER,
                 TICKET_WRITER, open_db, set_role, sqlite_error)
from .errors import LedgerError
from .paths import attachments_dir, contracts_dir
from .schema_validator import check_schema, validate

MAX_ATTACHMENT_BYTES = 25 * 1024 * 1024
STATEFUL_STATES = ("open", "paused", "resolved", "not_applicable")
PENDING_STATES = ("open", "paused")
CLOSED_STATUSES = ("closed", "cancelled")


def utc_now() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def new_request_id() -> str:
    return "req-" + uuid.uuid4().hex


def _json(value: str | None) -> Any:
    return None if value is None else json.loads(value)


# --------------------------------------------------------------------------- context
class Context:
    """State of one request: connection, current role, requester, clock and log metadata."""

    def __init__(self, conn: sqlite3.Connection, role: str, envelope: dict, attachments: Path) -> None:
        self.conn = conn
        self.role = role
        self.request_id = envelope["id"]
        self.requester = envelope["requester"]
        self.now = utc_now()
        self.today = self.now[:10]
        self.meta: dict = {}
        self.attachments = attachments
        self.created_files: list[Path] = []

    def log(self, operation: str, table: str | None, entity_id: int | None,
            before: Any, after: Any, ticket_id: int | None = None) -> None:
        """Append to the log of the CURRENT role (each role writes only its own log)."""
        if self.meta:
            after = {**(after or {}), "_meta": dict(self.meta)}
        append(self.conn, LOG_OF_ROLE[self.role], {
            "ts": self.now, "request_id": self.request_id, "actor": self.role,
            "requester_kind": self.requester["kind"], "requester_id": self.requester["id"],
            "operation": operation, "table_name": table, "entity_id": entity_id, "ticket_id": ticket_id,
            "before_json": None if before is None else canonical(before),
            "after_json": None if after is None else canonical(after),
        })

    @contextmanager
    def acting_as(self, role: str, **meta: Any):
        """Temporarily switch the connection's authorizer to *role*."""
        prev_role, prev_meta = self.role, self.meta
        set_role(self.conn, role)
        self.role, self.meta = role, {**prev_meta, **meta}
        try:
            yield
        finally:
            set_role(self.conn, prev_role)
            self.role, self.meta = prev_role, prev_meta

    def cleanup_files(self) -> None:
        for path in self.created_files:
            path.unlink(missing_ok=True)
            try:
                path.parent.rmdir()
            except OSError:
                pass
        self.created_files = []


# --------------------------------------------------------------------------- registry
@dataclass(frozen=True)
class Operation:
    name: str
    owner: str | None          # writer role that owns the operation; None = read-only
    handler: Callable[[Context, dict], Any]
    summary: str

    @property
    def writes(self) -> bool:
        return self.owner is not None


OPERATIONS: dict[str, Operation] = {}


def operation(name: str, owner: str | None, summary: str):
    def register(fn):
        OPERATIONS[name] = Operation(name, owner, fn, summary)
        return fn
    return register


def resolve_role(actor: str, op_name: str) -> str:
    """Single-writer rule: who executes *op_name* when *actor* asks for it."""
    spec = OPERATIONS.get(op_name)
    if spec is None:
        raise LedgerError("UNKNOWN_OPERATION", f"unknown operation {op_name!r}")
    if not spec.writes or actor == spec.owner:
        return actor
    if actor == GATEWAY:
        return spec.owner  # the gateway owns no table: it delegates to the owning writer
    raise LedgerError("PERMISSION_DENIED", f"{op_name} is written only by {spec.owner!r}, not by {actor!r}",
                      {"operation": op_name, "owner": spec.owner, "actor": actor})


# --------------------------------------------------------------------------- helpers
def _invalid(message: str, details: Any = None) -> LedgerError:
    return LedgerError("INVALID_PAYLOAD", message, details)


def load_ticket(ctx: Context, code: str) -> sqlite3.Row:
    row = ctx.conn.execute("SELECT * FROM v_tickets WHERE code = ?", (code,)).fetchone()
    if row is None:
        raise LedgerError("NOT_FOUND", f"ticket {code} not found")
    return row


def ensure_editable(ticket: sqlite3.Row) -> None:
    if ticket["status"] in CLOSED_STATUSES:
        raise LedgerError("TICKET_LOCKED", f"ticket {ticket['code']} is {ticket['status']}: reopen it first")


def load_auditable(ctx: Context, ticket: sqlite3.Row, key: str, include_deleted: bool = False) -> sqlite3.Row:
    row = ctx.conn.execute(
        "SELECT a.*, ty.code AS type_code FROM ticket_auditables a JOIN auditable_types ty ON ty.id = a.auditable_type_id "
        "WHERE a.ticket_id = ? AND a.key = ?", (ticket["id"], key)).fetchone()
    if row is None or (row["deleted"] and not include_deleted):
        raise LedgerError("NOT_FOUND", f"auditable '{key}' not found in {ticket['code']}")
    return row


def active_type(ctx: Context, code: str) -> sqlite3.Row:
    row = ctx.conn.execute("SELECT * FROM auditable_types WHERE code = ? AND status = 'active' "
                           "ORDER BY version DESC LIMIT 1", (code,)).fetchone()
    if row is None:
        raise _invalid(f"auditable type '{code}' does not exist or is not active")
    return row


def check_selection_values(options: list, multiple: bool, values: Any) -> list:
    """Values of a selection auditable: strings taken from the options, at most one unless 'multiple'."""
    if not isinstance(values, list) or any(not isinstance(v, str) for v in values):
        raise _invalid("selection values must be a list of strings")
    if len(set(values)) != len(values):
        raise _invalid("selection values contain duplicates")
    unknown = [v for v in values if v not in options]
    if unknown:
        raise _invalid(f"selection values are not among the options: {unknown}", options)
    if not multiple and len(values) > 1:
        raise _invalid("this selection accepts one value at most (multiple is false)")
    return values


def selection_data(spec: dict) -> dict:
    """Build the data of a selection auditable from its spec: options (fixed), multiple (fixed) and values."""
    options = spec.get("options")
    if not isinstance(options, list) or not 1 <= len(options) <= 40:
        raise _invalid("a selection auditable needs 'options': a list of 1 to 40 texts")
    for text in options:
        if not isinstance(text, str) or not 1 <= len(text) <= 80 or "|" in text or text != text.strip():
            raise _invalid("each option must be a trimmed text of 1 to 80 characters without '|'", text)
    if len({o.casefold() for o in options}) != len(options):
        raise _invalid("options must be unique (ignoring case)")
    multiple = spec.get("multiple", False)
    if not isinstance(multiple, bool):
        raise _invalid("'multiple' must be true or false")
    extra = set(spec.get("data") or {}) - {"values"}
    if extra:
        raise _invalid(f"a selection auditable only accepts data.values, not {sorted(extra)}")
    values = check_selection_values(options, multiple, (spec.get("data") or {}).get("values", []))
    return {"options": list(options), "multiple": multiple, "values": values}


def next_version(ctx: Context, table: str, column: str, value: str) -> int:
    return ctx.conn.execute(f"SELECT COALESCE(max(version), 0) + 1 FROM {table} WHERE {column} = ?", (value,)).fetchone()[0]


def normalize_path(path: str) -> str:
    return "/".join(part.strip() for part in path.strip().strip("/").split("/") if part.strip())


def resolve_category(ctx: Context, path: str) -> sqlite3.Row:
    row = ctx.conn.execute("SELECT * FROM categories WHERE path = ?", (normalize_path(path),)).fetchone()
    if row is None or not row["active"]:
        raise _invalid(f"category '{path}' does not exist or is inactive")
    return row


def ticket_snapshot(row: sqlite3.Row) -> dict:
    keys = ("code", "title", "description", "assignee", "data", "closed_at", "closed_by", "close_reason",
            "cancelled_at", "cancelled_by", "cancel_reason")
    out = {k: row[k] for k in keys}
    out["data"] = _json(out["data"])
    return out


def auditable_snapshot(row: sqlite3.Row) -> dict:
    return {"key": row["key"], "title": row["title"], "state": row["state"], "required": bool(row["required"]),
            "has_state": bool(row["has_state"]), "data": _json(row["data"]), "deleted": bool(row["deleted"])}


def auditable_view(row: sqlite3.Row) -> dict:
    out = auditable_snapshot(row)
    out.update({"type": row["type_code"], "position": row["position"], "origin": row["origin"]})
    if not row["has_state"]:
        out["state"] = None
    return out


def insert_auditable(ctx: Context, ticket_id: int, spec: dict, position: int, origin: str, op_name: str) -> sqlite3.Row:
    ty = active_type(ctx, spec["type"])
    allowed = json.loads(ty["allowed_states"])
    has_state = bool(ty["has_state"])
    state = spec.get("initial_state") or ("open" if has_state else "active")
    if state not in allowed:
        raise _invalid(f"initial state '{state}' is not allowed for type '{ty['code']}'", allowed)
    if ty["code"] == "signature" and state == "resolved":
        raise _invalid("a signature auditable is resolved only by signing it")
    if ty["code"] == "selection":
        data = selection_data(spec)
    elif "options" in spec or "multiple" in spec:
        raise _invalid("'options' and 'multiple' only apply to the 'selection' type")
    else:
        data = spec.get("data") or {}
    errors = validate(data, json.loads(ty["data_schema"]))
    if errors:
        raise _invalid(f"data does not match the schema of type '{ty['code']}'", errors)
    required = 1 if spec.get("required") and has_state else 0
    if required and state == "not_applicable":
        raise _invalid("a required auditable cannot start as not_applicable")
    cur = ctx.conn.execute(
        "INSERT INTO ticket_auditables (ticket_id, auditable_type_id, key, title, position, required, has_state, state, "
        "allowed_states, data, origin, created_at, updated_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (ticket_id, ty["id"], spec["key"], spec.get("title") or ty["name"], position, required, int(has_state), state,
         ty["allowed_states"], canonical(data), origin, ctx.now, ctx.now))
    row = ctx.conn.execute("SELECT * FROM ticket_auditables WHERE id = ?", (cur.lastrowid,)).fetchone()
    ctx.log(op_name, "ticket_auditables", row["id"], None, {**auditable_snapshot(row), "type": ty["code"]}, ticket_id)
    return row


def _update_auditable(ctx: Context, aud: sqlite3.Row, op_name: str, **changes: Any) -> sqlite3.Row:
    sets = ", ".join(f"{k} = ?" for k in changes) + ", updated_at = ?"
    ctx.conn.execute(f"UPDATE ticket_auditables SET {sets} WHERE id = ?", (*changes.values(), ctx.now, aud["id"]))
    new = ctx.conn.execute("SELECT * FROM ticket_auditables WHERE id = ?", (aud["id"],)).fetchone()
    ctx.log(op_name, "ticket_auditables", aud["id"], auditable_snapshot(aud), auditable_snapshot(new), aud["ticket_id"])
    return new


def _update_ticket(ctx: Context, ticket: sqlite3.Row, op_name: str, **changes: Any) -> sqlite3.Row:
    sets = ", ".join(f"{k} = ?" for k in changes)
    ctx.conn.execute(f"UPDATE tickets SET {sets} WHERE id = ?", (*changes.values(), ticket["id"]))
    new = ctx.conn.execute("SELECT * FROM tickets WHERE id = ?", (ticket["id"],)).fetchone()
    ctx.log(op_name, "tickets", ticket["id"], ticket_snapshot(ticket), ticket_snapshot(new), ticket["id"])
    return new


def _status(ctx: Context, ticket_id: int) -> str:
    return ctx.conn.execute("SELECT status FROM v_tickets WHERE id = ?", (ticket_id,)).fetchone()[0]


# --------------------------------------------------------------------------- auditable-writer: catalogue
@operation("auditable_type.create", AUDITABLE_WRITER, "Create (or version) an auditable type.")
def op_auditable_type_create(ctx: Context, p: dict) -> dict:
    has_state = p.get("has_state", True)
    allowed = p["allowed_states"]
    if len(set(allowed)) != len(allowed):
        raise _invalid("allowed_states contains duplicates")
    if has_state:
        if not {"open", "resolved"} <= set(allowed) or not set(allowed) <= set(STATEFUL_STATES):
            raise _invalid(f"stateful types use a subset of {list(STATEFUL_STATES)} that includes 'open' and 'resolved'")
    elif allowed != ["active"]:
        raise _invalid("stateless types (comments) must use allowed_states = ['active']")
    data_schema = p.get("data_schema", {"type": "object"})
    problems = check_schema(data_schema)
    if problems:
        raise _invalid("data_schema uses unsupported JSON Schema features", problems)
    version = next_version(ctx, "auditable_types", "code", p["code"])
    cur = ctx.conn.execute(
        "INSERT INTO auditable_types (code, version, name, description, data_schema, allowed_states, has_state, status, "
        "created_at, updated_at) VALUES (?,?,?,?,?,?,?, 'active', ?, ?)",
        (p["code"], version, p["name"], p.get("description", ""), canonical(data_schema), canonical(allowed),
         int(has_state), ctx.now, ctx.now))
    after = {"code": p["code"], "version": version, "name": p["name"], "has_state": has_state, "allowed_states": allowed}
    ctx.log("auditable_type.create", "auditable_types", cur.lastrowid, None, after)
    return after


# --------------------------------------------------------------------------- template-writer
@operation("category.create", TEMPLATE_WRITER, "Create a category, optionally under a parent path.")
def op_category_create(ctx: Context, p: dict) -> dict:
    parent = resolve_category(ctx, p["parent"]) if p.get("parent") else None
    name = p["name"].strip()
    path = f"{parent['path']}/{name}" if parent else name
    if ctx.conn.execute("SELECT 1 FROM categories WHERE path = ?", (path,)).fetchone():
        raise LedgerError("CONFLICT", f"category '{path}' already exists")
    cur = ctx.conn.execute("INSERT INTO categories (parent_id, name, path, created_at, updated_at) VALUES (?,?,?,?,?)",
                           (parent["id"] if parent else None, name, path, ctx.now, ctx.now))
    ctx.log("category.create", "categories", cur.lastrowid, None, {"path": path})
    return {"path": path}


@operation("template.create", TEMPLATE_WRITER, "Create a new draft version of a template.")
def op_template_create(ctx: Context, p: dict) -> dict:
    items = []
    seen = set()
    for i, spec in enumerate(p["auditables"]):
        if spec["key"] in seen:
            raise _invalid(f"duplicate auditable key '{spec['key']}'")
        seen.add(spec["key"])
        ty = active_type(ctx, spec["type"])
        allowed = json.loads(ty["allowed_states"])
        state = spec.get("initial_state")
        if state is not None and state not in allowed:
            raise _invalid(f"auditables[{i}]: initial state '{state}' not allowed for type '{ty['code']}'", allowed)
        if ty["code"] == "selection":
            selection_data(spec)  # validate options, multiple and the default values now
        elif "options" in spec or "multiple" in spec:
            raise _invalid(f"auditables[{i}]: 'options' and 'multiple' only apply to the 'selection' type")
        items.append({k: spec[k] for k in ("key", "type", "title", "required", "initial_state", "data", "options", "multiple")
                      if k in spec})
    defaults = [resolve_category(ctx, c)["path"] for c in p.get("default_categories", [])]
    definition = {"auditables": items, "default_categories": defaults}
    if "daily_report" in p:  # always (default) | with_alarm | never
        definition["daily_report"] = p["daily_report"]
    version = next_version(ctx, "templates", "name", p["name"])
    cur = ctx.conn.execute(
        "INSERT INTO templates (name, version, title, description, definition, status, created_by, created_at, updated_at) "
        "VALUES (?,?,?,?,?, 'draft', ?, ?, ?)",
        (p["name"], version, p.get("title", ""), p.get("description", ""), canonical(definition),
         ctx.requester["id"], ctx.now, ctx.now))
    after = {"name": p["name"], "version": version, "status": "draft", "definition": definition}
    ctx.log("template.create", "templates", cur.lastrowid, None, after)
    return {"name": p["name"], "version": version, "status": "draft"}


def _template(ctx: Context, name: str, version: int) -> sqlite3.Row:
    row = ctx.conn.execute("SELECT * FROM templates WHERE name = ? AND version = ?", (name, version)).fetchone()
    if row is None:
        raise LedgerError("NOT_FOUND", f"template {name} v{version} not found")
    return row


@operation("template.publish", TEMPLATE_WRITER,
           "Publish a draft template (it becomes immutable); the previously published version is retired automatically.")
def op_template_publish(ctx: Context, p: dict) -> dict:
    tpl = _template(ctx, p["name"], p["version"])
    if tpl["status"] != "draft":
        raise LedgerError("CONFLICT", f"template {p['name']} v{p['version']} is {tpl['status']}, expected draft")
    # At most one published version per template: retire the one that was published, in the same transaction.
    previous = ctx.conn.execute(
        "SELECT * FROM templates WHERE name = ? AND status = 'published' AND id <> ? ORDER BY version",
        (p["name"], tpl["id"])).fetchall()
    retired = []
    for old in previous:
        ctx.conn.execute("UPDATE templates SET status = 'retired', updated_at = ? WHERE id = ?", (ctx.now, old["id"]))
        ctx.log("template.supersede", "templates", old["id"], {"status": "published", "version": old["version"]},
                {"status": "retired", "superseded_by": p["version"]})
        retired.append(old["version"])
    ctx.conn.execute("UPDATE templates SET status = 'published', updated_at = ? WHERE id = ?", (ctx.now, tpl["id"]))
    ctx.log("template.publish", "templates", tpl["id"], {"status": "draft"}, {"status": "published", "retires": retired})
    return {"name": p["name"], "version": p["version"], "status": "published", "retired": retired}


# --------------------------------------------------------------------------- ticket-writer
def _next_ticket_code(ctx: Context) -> str:
    last = ctx.conn.execute("SELECT code FROM tickets ORDER BY id DESC LIMIT 1").fetchone()
    number = int(last[0].split("-")[1]) + 1 if last else 1
    return f"TIX-{number:06d}"


@operation("ticket.create", TICKET_WRITER, "Create a ticket and instantiate its template auditables atomically.")
def op_ticket_create(ctx: Context, p: dict) -> dict:
    ref = p["template"]
    if "version" in ref:
        tpl = _template(ctx, ref["name"], ref["version"])
    else:
        tpl = ctx.conn.execute("SELECT * FROM templates WHERE name = ? AND status = 'published' ORDER BY version DESC LIMIT 1",
                               (ref["name"],)).fetchone()
        if tpl is None:
            raise LedgerError("NOT_FOUND", f"no published template named {ref['name']}")
    if tpl["status"] != "published":
        raise LedgerError("CONFLICT", f"template {tpl['name']} v{tpl['version']} is {tpl['status']}, not published")
    definition = json.loads(tpl["definition"])
    code = _next_ticket_code(ctx)
    cur = ctx.conn.execute(
        "INSERT INTO tickets (code, template_id, title, description, assignee, data, requester_kind, requester_id, "
        "created_by, created_at) VALUES (?,?,?,?,?,?,?,?,?,?)",
        (code, tpl["id"], p["title"], p.get("description", ""), p.get("assignee"), canonical(p.get("data", {})),
         ctx.requester["kind"], ctx.requester["id"], ctx.role, ctx.now))
    ticket_id = cur.lastrowid
    row = ctx.conn.execute("SELECT * FROM tickets WHERE id = ?", (ticket_id,)).fetchone()
    ctx.log("ticket.create", "tickets", ticket_id, None,
            {**ticket_snapshot(row), "template": {"name": tpl["name"], "version": tpl["version"]}}, ticket_id)

    paths = p.get("categories") or definition.get("default_categories", [])
    categories = []
    for path in dict.fromkeys(paths):
        cat = resolve_category(ctx, path)
        ctx.conn.execute("INSERT INTO ticket_categories (ticket_id, category_id, created_at) VALUES (?,?,?)",
                         (ticket_id, cat["id"], ctx.now))
        categories.append(cat["path"])
    if categories:
        ctx.log("ticket.categorize", "ticket_categories", ticket_id, None, {"categories": categories}, ticket_id)

    # Template auditables belong to the auditable-writer: switch identity inside the SAME transaction.
    keys = []
    with ctx.acting_as(AUDITABLE_WRITER, origin_operation="ticket.create"):
        for position, spec in enumerate(definition.get("auditables", []), start=1):
            keys.append(insert_auditable(ctx, ticket_id, spec, position, "template", "auditable.instantiate")["key"])
    return {"code": code, "template": {"name": tpl["name"], "version": tpl["version"]},
            "categories": categories, "auditables": keys, "status": _status(ctx, ticket_id)}


@operation("ticket.update", TICKET_WRITER, "Change the common data of an open ticket.")
def op_ticket_update(ctx: Context, p: dict) -> dict:
    ticket = load_ticket(ctx, p["ticket"])
    ensure_editable(ticket)
    changes = {k: p[k] for k in ("title", "description", "assignee") if k in p}
    if "mode" in p and "data" not in p:
        raise _invalid("'mode' only applies together with 'data'")
    if "data" in p:
        if p.get("mode", "replace") == "merge":  # only the given keys change; null removes a key
            merged = dict(_json(ticket["data"]) or {})
            for key, value in p["data"].items():
                if value is None:
                    merged.pop(key, None)
                else:
                    merged[key] = value
            changes["data"] = canonical(merged)
        else:
            changes["data"] = canonical(p["data"])
    if not changes:
        raise _invalid("nothing to update")
    _update_ticket(ctx, ticket, "ticket.update", **changes)
    return {"code": ticket["code"], "updated": sorted(changes)}


@operation("ticket.close", TICKET_WRITER, "Close a ticket manually (with a reason).")
def op_ticket_close(ctx: Context, p: dict) -> dict:
    ticket = load_ticket(ctx, p["ticket"])
    if ticket["status"] in CLOSED_STATUSES:
        raise LedgerError("CONFLICT", f"ticket {ticket['code']} is already {ticket['status']}")
    pending = [r["key"] for r in ctx.conn.execute(
        "SELECT key FROM ticket_auditables WHERE ticket_id = ? AND deleted = 0 AND required = 1 AND has_state = 1 "
        "AND state IN ('open', 'paused') ORDER BY position", (ticket["id"],))]
    if pending and not p.get("force", False):
        raise LedgerError("REQUIRED_PENDING", f"required auditables are still pending in {ticket['code']}", pending)
    _update_ticket(ctx, ticket, "ticket.close", closed_at=ctx.now, closed_by=ctx.requester["id"], close_reason=p["reason"])
    return {"code": ticket["code"], "status": "closed", "forced_over": pending}


@operation("ticket.reopen", TICKET_WRITER, "Reopen a closed or cancelled ticket.")
def op_ticket_reopen(ctx: Context, p: dict) -> dict:
    ticket = load_ticket(ctx, p["ticket"])
    if ticket["status"] not in CLOSED_STATUSES:
        raise LedgerError("CONFLICT", f"ticket {ticket['code']} is not closed or cancelled")
    new = _update_ticket(ctx, ticket, "ticket.reopen", closed_at=None, closed_by=None, close_reason=None,
                         cancelled_at=None, cancelled_by=None, cancel_reason=None)
    ctx.log("ticket.reopen.reason", None, None, None, {"reason": p["reason"]}, new["id"])
    return {"code": ticket["code"], "status": _status(ctx, ticket["id"])}


@operation("ticket.cancel", TICKET_WRITER, "Cancel a ticket that is no longer needed (never deleted).")
def op_ticket_cancel(ctx: Context, p: dict) -> dict:
    ticket = load_ticket(ctx, p["ticket"])
    if ticket["status"] in CLOSED_STATUSES:
        raise LedgerError("CONFLICT", f"ticket {ticket['code']} is already {ticket['status']}")
    _update_ticket(ctx, ticket, "ticket.cancel", cancelled_at=ctx.now, cancelled_by=ctx.requester["id"],
                   cancel_reason=p["reason"])
    return {"code": ticket["code"], "status": "cancelled"}


@operation("ticket.categorize", TICKET_WRITER, "Add or remove categories of a ticket.")
def op_ticket_categorize(ctx: Context, p: dict) -> dict:
    ticket = load_ticket(ctx, p["ticket"])
    ensure_editable(ticket)
    current = {r["path"]: r["id"] for r in ctx.conn.execute(
        "SELECT c.id, c.path FROM ticket_categories tc JOIN categories c ON c.id = tc.category_id WHERE tc.ticket_id = ?",
        (ticket["id"],))}
    add = [resolve_category(ctx, c) for c in p.get("add", [])]
    remove = [normalize_path(c) for c in p.get("remove", [])]
    for path in remove:
        if path not in current:
            raise _invalid(f"ticket {ticket['code']} does not have category '{path}'")
    final = (set(current) | {c["path"] for c in add}) - set(remove)
    if current and not final:
        raise _invalid("a categorized ticket must keep at least one category")
    for cat in add:
        if cat["path"] not in current:
            ctx.conn.execute("INSERT INTO ticket_categories (ticket_id, category_id, created_at) VALUES (?,?,?)",
                             (ticket["id"], cat["id"], ctx.now))
    for path in remove:
        ctx.conn.execute("DELETE FROM ticket_categories WHERE ticket_id = ? AND category_id = ?", (ticket["id"], current[path]))
    ctx.log("ticket.categorize", "ticket_categories", ticket["id"], {"categories": sorted(current)},
            {"categories": sorted(final)}, ticket["id"])
    return {"code": ticket["code"], "categories": sorted(final)}


# --------------------------------------------------------------------------- auditable-writer: ticket auditables
@operation("auditable.add", AUDITABLE_WRITER, "Add an extra auditable to an open ticket.")
def op_auditable_add(ctx: Context, p: dict) -> dict:
    ticket = load_ticket(ctx, p["ticket"])
    ensure_editable(ticket)
    if ctx.conn.execute("SELECT 1 FROM ticket_auditables WHERE ticket_id = ? AND key = ?", (ticket["id"], p["key"])).fetchone():
        raise LedgerError("CONFLICT", f"auditable '{p['key']}' already exists in {ticket['code']}")
    position = ctx.conn.execute("SELECT COALESCE(max(position), 0) + 1 FROM ticket_auditables WHERE ticket_id = ?",
                                (ticket["id"],)).fetchone()[0]
    row = insert_auditable(ctx, ticket["id"], p, position, "extra", "auditable.add")
    return {"code": ticket["code"], "key": row["key"], "state": row["state"]}


@operation("auditable.set_state", AUDITABLE_WRITER, "Change the state of an auditable (optimistic concurrency).")
def op_auditable_set_state(ctx: Context, p: dict) -> dict:
    ticket = load_ticket(ctx, p["ticket"])
    ensure_editable(ticket)
    aud = load_auditable(ctx, ticket, p["key"])
    if not aud["has_state"]:
        raise _invalid(f"auditable '{aud['key']}' is a {aud['type_code']} and has no state")
    if "expected_state" in p and p["expected_state"] != aud["state"]:
        raise LedgerError("CONFLICT", f"auditable '{aud['key']}' is '{aud['state']}', not '{p['expected_state']}'",
                          {"current_state": aud["state"]})
    state = p["state"]
    if aud["type_code"] == "signature" and state == "resolved":
        raise _invalid("a signature is resolved only with auditable.sign")
    if aud["required"] and state == "not_applicable":
        raise _invalid(f"auditable '{aud['key']}' is required and cannot be not_applicable")
    if state == aud["state"]:
        return {"code": ticket["code"], "key": aud["key"], "state": state, "changed": False}
    _update_auditable(ctx, aud, "auditable.set_state", state=state)
    return {"code": ticket["code"], "key": aud["key"], "state": state, "changed": True,
            "ticket_status": _status(ctx, ticket["id"])}


@operation("auditable.comment", AUDITABLE_WRITER, "Add a comment (a stateless auditable) to a ticket.")
def op_auditable_comment(ctx: Context, p: dict) -> dict:
    ticket = load_ticket(ctx, p["ticket"])
    ensure_editable(ticket)
    n = ctx.conn.execute("SELECT count(*) FROM ticket_auditables WHERE ticket_id = ?", (ticket["id"],)).fetchone()[0] + 1
    key = f"comment_{n}"
    while ctx.conn.execute("SELECT 1 FROM ticket_auditables WHERE ticket_id = ? AND key = ?", (ticket["id"], key)).fetchone():
        n += 1
        key = f"comment_{n}"
    text = p["text"]
    title = text if len(text) <= 60 else text[:57] + "..."
    insert_auditable(ctx, ticket["id"], {"key": key, "type": "comment", "title": title, "data": {"text": text}},
                     n, "extra", "auditable.comment")
    return {"code": ticket["code"], "key": key}


@operation("auditable.select", AUDITABLE_WRITER, "Choose the value(s) of a selection auditable (an empty list clears it).")
def op_auditable_select(ctx: Context, p: dict) -> dict:
    ticket = load_ticket(ctx, p["ticket"])
    ensure_editable(ticket)
    aud = load_auditable(ctx, ticket, p["key"])
    if aud["type_code"] != "selection":
        raise _invalid(f"auditable '{p['key']}' is of type '{aud['type_code']}', not 'selection'")
    data = _json(aud["data"])
    values = check_selection_values(data["options"], data["multiple"], p["values"])
    _update_auditable(ctx, aud, "auditable.select", data=canonical({**data, "values": values}))
    return {"code": ticket["code"], "key": aud["key"], "values": values}


@operation("auditable.sign", AUDITABLE_WRITER, "Sign a signature auditable (resolves it).")
def op_auditable_sign(ctx: Context, p: dict) -> dict:
    ticket = load_ticket(ctx, p["ticket"])
    ensure_editable(ticket)
    aud = load_auditable(ctx, ticket, p["key"])
    if aud["type_code"] != "signature":
        raise _invalid(f"auditable '{aud['key']}' is a {aud['type_code']}, not a signature")
    if aud["state"] == "not_applicable":
        raise LedgerError("CONFLICT", f"auditable '{aud['key']}' is not_applicable")
    if ctx.conn.execute("SELECT 1 FROM signatures WHERE ticket_auditable_id = ? AND revoked_at IS NULL", (aud["id"],)).fetchone():
        raise LedgerError("CONFLICT", f"auditable '{aud['key']}' is already signed")
    note = p.get("note", "")
    fingerprint = signature_fingerprint(ticket["code"], aud["key"], p["signer"], p["signer_kind"], note, ctx.now)
    cur = ctx.conn.execute(
        "INSERT INTO signatures (ticket_id, ticket_auditable_id, signer, signer_kind, note, signed_at, recorded_by, fingerprint) "
        "VALUES (?,?,?,?,?,?,?,?)", (ticket["id"], aud["id"], p["signer"], p["signer_kind"], note, ctx.now, ctx.role, fingerprint))
    ctx.log("auditable.sign", "signatures", cur.lastrowid, None,
            {"key": aud["key"], "signer": p["signer"], "signer_kind": p["signer_kind"], "fingerprint": fingerprint}, ticket["id"])
    _update_auditable(ctx, aud, "auditable.set_state", state="resolved")
    return {"code": ticket["code"], "key": aud["key"], "fingerprint": fingerprint, "ticket_status": _status(ctx, ticket["id"])}


@operation("auditable.revoke_signature", AUDITABLE_WRITER, "Revoke the active signature of an auditable (once).")
def op_auditable_revoke_signature(ctx: Context, p: dict) -> dict:
    ticket = load_ticket(ctx, p["ticket"])
    ensure_editable(ticket)
    aud = load_auditable(ctx, ticket, p["key"])
    sig = ctx.conn.execute("SELECT * FROM signatures WHERE ticket_auditable_id = ? AND revoked_at IS NULL", (aud["id"],)).fetchone()
    if sig is None:
        raise LedgerError("CONFLICT", f"auditable '{aud['key']}' has no active signature")
    ctx.conn.execute("UPDATE signatures SET revoked_at = ?, revoked_by = ?, revoke_reason = ? WHERE id = ?",
                     (ctx.now, ctx.requester["id"], p["reason"], sig["id"]))
    ctx.log("auditable.revoke_signature", "signatures", sig["id"], {"revoked_at": None},
            {"revoked_at": ctx.now, "revoked_by": ctx.requester["id"], "reason": p["reason"]}, ticket["id"])
    _update_auditable(ctx, aud, "auditable.set_state", state="open")
    return {"code": ticket["code"], "key": aud["key"], "state": "open"}


@operation("auditable.schedule_alarm", AUDITABLE_WRITER, "Schedule a due-date alarm for an auditable.")
def op_auditable_schedule_alarm(ctx: Context, p: dict) -> dict:
    ticket = load_ticket(ctx, p["ticket"])
    ensure_editable(ticket)
    aud = load_auditable(ctx, ticket, p["key"])
    if not aud["has_state"]:
        raise _invalid("alarms need a stateful auditable")
    try:
        due = date.fromisoformat(p["due_date"])
    except ValueError:
        raise _invalid(f"invalid due_date {p['due_date']!r}") from None
    lead = p.get("lead_days", 1)
    fire_from = (due - timedelta(days=lead)).isoformat()
    cur = ctx.conn.execute("INSERT INTO alarms (ticket_auditable_id, due_date, lead_days, fire_from, created_by, created_at) "
                           "VALUES (?,?,?,?,?,?)", (aud["id"], due.isoformat(), lead, fire_from, ctx.role, ctx.now))
    ctx.log("auditable.schedule_alarm", "alarms", cur.lastrowid, None,
            {"key": aud["key"], "due_date": due.isoformat(), "lead_days": lead, "fire_from": fire_from}, ticket["id"])
    return {"code": ticket["code"], "key": aud["key"], "due_date": due.isoformat(), "fire_from": fire_from}


_SAFE_NAME = re.compile(r"[^A-Za-z0-9._-]+")


@operation("auditable.attach", AUDITABLE_WRITER, "Attach a local file (content-addressed by SHA-256).")
def op_auditable_attach(ctx: Context, p: dict) -> dict:
    ticket = load_ticket(ctx, p["ticket"])
    ensure_editable(ticket)
    aud = load_auditable(ctx, ticket, p["key"]) if p.get("key") else None
    source = Path(p["path"])
    if not source.is_file():
        raise _invalid(f"file not found: {source}")
    data = source.read_bytes()
    if len(data) > MAX_ATTACHMENT_BYTES:
        raise _invalid(f"file larger than {MAX_ATTACHMENT_BYTES} bytes")
    digest = sha256_hex(data)
    name = _SAFE_NAME.sub("_", p.get("name") or source.name).strip("._") or "file"
    rel = f"{ticket['code']}/{digest[:12]}_{name}"
    if ctx.conn.execute("SELECT 1 FROM attachments WHERE path = ?", (rel,)).fetchone():
        raise LedgerError("CONFLICT", f"the same file is already attached as {rel}")
    dest = ctx.attachments / rel
    dest.parent.mkdir(parents=True, exist_ok=True)
    if not dest.exists():
        dest.write_bytes(data)
        ctx.created_files.append(dest)
    cur = ctx.conn.execute(
        "INSERT INTO attachments (ticket_id, ticket_auditable_id, name, path, sha256, size, uploaded_by, created_at) "
        "VALUES (?,?,?,?,?,?,?,?)", (ticket["id"], aud["id"] if aud else None, name, rel, digest, len(data), ctx.role, ctx.now))
    ctx.log("auditable.attach", "attachments", cur.lastrowid, None,
            {"key": aud["key"] if aud else None, "name": name, "path": rel, "sha256": digest, "size": len(data)}, ticket["id"])
    return {"code": ticket["code"], "path": rel, "sha256": digest, "size": len(data)}


@operation("auditable.delete", AUDITABLE_WRITER, "Soft-delete an optional auditable (rows are never removed).")
def op_auditable_delete(ctx: Context, p: dict) -> dict:
    ticket = load_ticket(ctx, p["ticket"])
    ensure_editable(ticket)
    aud = load_auditable(ctx, ticket, p["key"])
    _update_auditable(ctx, aud, "auditable.delete", deleted=1, deleted_at=ctx.now, deleted_by=ctx.requester["id"])
    ctx.log("auditable.delete.reason", None, None, None, {"key": aud["key"], "reason": p["reason"]}, ticket["id"])
    return {"code": ticket["code"], "key": aud["key"], "deleted": True}


# --------------------------------------------------------------------------- reads (any role)
@operation("ticket.view", None, "Full view of one ticket with computed status.")
def op_ticket_view(ctx: Context, p: dict) -> dict:
    t = load_ticket(ctx, p["ticket"])
    tpl = ctx.conn.execute("SELECT name, version FROM templates WHERE id = ?", (t["template_id"],)).fetchone()
    auditables = [auditable_view(r) for r in ctx.conn.execute(
        "SELECT a.*, ty.code AS type_code FROM ticket_auditables a JOIN auditable_types ty ON ty.id = a.auditable_type_id "
        "WHERE a.ticket_id = ? ORDER BY a.position, a.id", (t["id"],))]
    categories = [r[0] for r in ctx.conn.execute(
        "SELECT c.path FROM ticket_categories tc JOIN categories c ON c.id = tc.category_id WHERE tc.ticket_id = ? ORDER BY c.path",
        (t["id"],))]
    signatures = [dict(r) for r in ctx.conn.execute(
        "SELECT a.key, s.signer, s.signer_kind, s.signed_at, s.fingerprint, s.revoked_at, s.revoke_reason "
        "FROM signatures s JOIN ticket_auditables a ON a.id = s.ticket_auditable_id WHERE s.ticket_id = ? ORDER BY s.id", (t["id"],))]
    attachments = [dict(r) for r in ctx.conn.execute(
        "SELECT name, path, sha256, size, created_at FROM attachments WHERE ticket_id = ? ORDER BY id", (t["id"],))]
    alarms = [dict(r) for r in ctx.conn.execute(
        "SELECT a.key, al.due_date, al.fire_from, al.status FROM alarms al JOIN ticket_auditables a ON a.id = al.ticket_auditable_id "
        "WHERE a.ticket_id = ? ORDER BY al.due_date", (t["id"],))]
    return {"code": t["code"], "title": t["title"], "description": t["description"], "assignee": t["assignee"],
            "data": _json(t["data"]), "status": t["status"], "pending_auditables": t["pending_auditables"],
            "requester": {"kind": t["requester_kind"], "id": t["requester_id"]}, "created_at": t["created_at"],
            "last_activity": t["last_activity"], "template": {"name": tpl["name"], "version": tpl["version"]},
            "categories": categories, "auditables": auditables, "signatures": signatures,
            "attachments": attachments, "alarms": alarms}


@operation("ticket.export", None, "Bulk read: many tickets (full view + categories) from ONE consistent snapshot.")
def op_ticket_export(ctx: Context, p: dict) -> dict:
    where, args = [], []
    if "template" in p:
        where.append("t.template_id IN (SELECT id FROM templates WHERE name = ?)")
        args.append(p["template"])
    if "category" in p:
        path = resolve_category(ctx, p["category"])["path"]
        where.append("EXISTS (SELECT 1 FROM ticket_categories tc JOIN categories c ON c.id = tc.category_id "
                     "WHERE tc.ticket_id = t.id AND (c.path = ? OR substr(c.path, 1, ?) = ?))")
        args += [path, len(path) + 1, path + "/"]
    if "status" in p:
        where.append("t.status = ?")
        args.append(p["status"])
    elif not p.get("include_cancelled", False):
        where.append("t.status <> 'cancelled'")
    clause = (" WHERE " + " AND ".join(where)) if where else ""
    total = ctx.conn.execute(f"SELECT count(*) FROM v_tickets t{clause}", args).fetchone()[0]
    codes = [r[0] for r in ctx.conn.execute(f"SELECT t.code FROM v_tickets t{clause} ORDER BY t.id DESC LIMIT ?",
                                            (*args, p.get("limit", 200)))]
    tickets = [op_ticket_view(ctx, {"ticket": code}) for code in codes]
    return {"total": total, "returned": len(tickets), "snapshot": ctx.now, "tickets": tickets}


@operation("ticket.list", None, "List tickets filtered by computed status and assignee.")
def op_ticket_list(ctx: Context, p: dict) -> dict:
    where, args = [], []
    if "status" in p:
        where.append("status = ?")
        args.append(p["status"])
    elif not p.get("include_cancelled", False):
        where.append("status <> 'cancelled'")
    if "assignee" in p:
        where.append("assignee = ?")
        args.append(p["assignee"])
    sql = "SELECT code, title, assignee, status, pending_auditables, last_activity FROM v_tickets"
    if where:
        sql += " WHERE " + " AND ".join(where)
    sql += " ORDER BY id LIMIT ?"
    rows = [dict(r) for r in ctx.conn.execute(sql, (*args, p.get("limit", 100)))]
    return {"count": len(rows), "tickets": rows}


@operation("batch", "*", "Several writes in ONE transaction: all or nothing.")
def op_batch(ctx: Context, p: dict) -> dict:  # pragma: no cover - dispatched by execute()
    raise LedgerError("INTERNAL", "batch is dispatched by the engine")


# --------------------------------------------------------------------------- execution
def _response(envelope: Any, ok: bool, body: Any, dry_run: bool) -> dict:
    env = envelope if isinstance(envelope, dict) else {}
    out = {"contract_version": CONTRACT_VERSION, "in_reply_to": env.get("id") if isinstance(env.get("id"), str) else None,
           "operation": env.get("operation") if isinstance(env.get("operation"), str) else None, "ok": ok, "dry_run": dry_run}
    out["result" if ok else "error"] = body
    return out


def execute(db_path: str | Path, actor: str, envelope: Any, *, dry_run: bool = False,
            contracts: Contracts | None = None) -> dict:
    """Execute one envelope as *actor*. Never raises for domain errors: returns a response dict."""
    if isinstance(envelope, dict) and "id" not in envelope:
        envelope = {**envelope, "id": new_request_id()}
    try:
        if actor not in ROLES:
            raise LedgerError("PERMISSION_DENIED", f"unknown role {actor!r}", {"roles": list(ROLES)})
        contracts = contracts or Contracts(contracts_dir())
        contracts.validate_envelope(envelope)
        op_name = envelope["operation"]
        is_batch = op_name == "batch"
        steps = envelope["payload"]["steps"] if is_batch else [{"operation": op_name, "payload": envelope["payload"]}]
        plan = []
        for i, step in enumerate(steps):
            if is_batch and (step["operation"] == "batch" or not OPERATIONS[step["operation"]].writes):
                raise _invalid(f"batch step {i}: only write operations are allowed in a batch")
            plan.append((step, resolve_role(actor, step["operation"])))
        writes = is_batch or OPERATIONS[op_name].writes
        result = _run(Path(db_path), actor, envelope, plan, writes, dry_run, is_batch)
        return _response(envelope, True, result, dry_run)
    except LedgerError as exc:
        return _response(envelope, False, exc.as_dict(), dry_run)


def _run(db_path: Path, actor: str, envelope: dict, plan: list, writes: bool, dry_run: bool, is_batch: bool) -> Any:
    conn = open_db(db_path, actor)
    ctx = Context(conn, actor, envelope, attachments_dir(db_path))
    committed = False
    try:
        conn.execute("BEGIN IMMEDIATE" if writes else "BEGIN")
        if writes:
            for table in LOG_TABLES:
                if conn.execute(f"SELECT 1 FROM {table} WHERE request_id = ? LIMIT 1", (ctx.request_id,)).fetchone():
                    raise LedgerError("DUPLICATE_REQUEST", f"request {ctx.request_id} was already executed")
        results = []
        for i, (step, role) in enumerate(plan):
            meta = {}
            if role != actor:
                meta["via"] = actor
            if is_batch:
                meta.update(batch=ctx.request_id, step=i)
            op = OPERATIONS[step["operation"]]
            try:
                with ctx.acting_as(role, **meta):
                    try:
                        results.append(op.handler(ctx, step["payload"]))
                    except sqlite3.Error as exc:
                        raise sqlite_error(exc, role) from None
            except LedgerError as exc:
                if is_batch:
                    details = {"step": i, "operation": op.name, "details": exc.details}
                    raise LedgerError(exc.code, f"batch step {i} ({op.name}) failed, nothing was written: {exc.message}",
                                      details) from None
                raise
        if writes and not dry_run:
            conn.execute("COMMIT")
            committed = True
        else:
            conn.execute("ROLLBACK")
        if is_batch:
            return {"steps": [{"operation": s["operation"], "result": r} for (s, _), r in zip(plan, results)]}
        return results[0]
    except sqlite3.Error as exc:
        raise sqlite_error(exc, ctx.role) from None
    finally:
        if not committed:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            ctx.cleanup_files()
        conn.close()


def seed_auditable_types(db_path: str | Path, seed_file: str | Path, actor: str = AUDITABLE_WRITER,
                         contracts: Contracts | None = None) -> dict:
    """Load the generic auditable types that are not yet in the catalogue (idempotent, one batch)."""
    doc = json.loads(Path(seed_file).read_text(encoding="utf-8"))
    conn = open_db(db_path, actor)
    try:
        existing = {r[0] for r in conn.execute("SELECT code FROM auditable_types")}
    finally:
        conn.close()
    todo = [t for t in doc["auditable_types"] if t["code"] not in existing]
    skipped = [t["code"] for t in doc["auditable_types"] if t["code"] in existing]
    if not todo:
        return {"ok": True, "created": [], "skipped": skipped}
    envelope = {"contract_version": CONTRACT_VERSION, "id": new_request_id(), "operation": "batch",
                "requester": {"kind": "agent", "id": "ledger-seed"},
                "payload": {"steps": [{"operation": "auditable_type.create", "payload": t} for t in todo]}}
    response = execute(db_path, actor, envelope, contracts=contracts)
    if not response["ok"]:
        return {"ok": False, "error": response["error"], "created": [], "skipped": skipped}
    return {"ok": True, "created": [t["code"] for t in todo], "skipped": skipped}
