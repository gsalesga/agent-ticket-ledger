"""Daily report: open tickets, due alarms and chain health. Strictly read-only."""

from __future__ import annotations

import json
from datetime import date, datetime, timezone
from pathlib import Path

from .chain import verify_log
from .db import GATEWAY, LOG_TABLES, open_db

STATUS_ORDER = ("in_progress", "paused", "ready_to_close", "closed", "cancelled")


def daily_report(db_path: str | Path, today: str | None = None, role: str = GATEWAY) -> dict:
    today = today or datetime.now(timezone.utc).date().isoformat()
    day = date.fromisoformat(today)
    conn = open_db(db_path, role)
    try:
        conn.execute("BEGIN")
        totals = {s: 0 for s in STATUS_ORDER}
        for row in conn.execute("SELECT status, count(*) AS n FROM v_tickets GROUP BY status"):
            totals[row["status"]] = row["n"]
        open_tickets = []
        for r in conn.execute(
                "SELECT v.id, v.code, v.title, v.assignee, v.status, v.pending_auditables, v.last_activity, tp.definition "
                "FROM v_tickets v JOIN templates tp ON tp.id = v.template_id "
                "WHERE v.status NOT IN ('closed', 'cancelled') ORDER BY v.last_activity, v.id"):
            # The template decides: always (default), with_alarm (only with a pending alarm on a live auditable) or never.
            mode = json.loads(r["definition"]).get("daily_report", "always")
            if mode == "never":
                continue
            if mode == "with_alarm" and not conn.execute(
                    "SELECT 1 FROM alarms al JOIN ticket_auditables a ON a.id = al.ticket_auditable_id "
                    "WHERE a.ticket_id = ? AND al.status = 'pending' AND a.deleted = 0 AND a.state IN ('open', 'paused') LIMIT 1",
                    (r["id"],)).fetchone():
                continue
            open_tickets.append({k: r[k] for k in ("code", "title", "assignee", "status", "pending_auditables", "last_activity")})
        alarms = []
        for r in conn.execute(
                "SELECT t.code, t.title AS ticket_title, a.key, a.title AS auditable_title, a.state, al.due_date, al.fire_from "
                "FROM alarms al JOIN ticket_auditables a ON a.id = al.ticket_auditable_id JOIN v_tickets t ON t.id = a.ticket_id "
                "WHERE al.status = 'pending' AND al.fire_from <= ? AND a.deleted = 0 AND a.state IN ('open', 'paused') "
                "AND t.status NOT IN ('closed', 'cancelled') ORDER BY al.due_date, t.id", (today,)):
            item = dict(r)
            item["days_left"] = (date.fromisoformat(item["due_date"]) - day).days
            item["overdue"] = item["days_left"] < 0
            alarms.append(item)
        chains = [verify_log(conn, t) for t in LOG_TABLES]
        conn.execute("ROLLBACK")
    finally:
        conn.close()
    return {
        "date": today,
        "totals": totals,
        "open_tickets": open_tickets,
        "alarms_due": alarms,
        "integrity": {"ok": all(c["ok"] for c in chains), "logs": {c["log"]: {"rows": c["rows"], "ok": c["ok"]} for c in chains}},
    }


def render_text(report: dict) -> str:
    lines = [f"Daily ticket report - {report['date']}", ""]
    totals = report["totals"]
    lines.append("Totals: " + ", ".join(f"{k.replace('_', ' ')} {v}" for k, v in totals.items()))
    lines.append("")
    lines.append(f"Open tickets ({len(report['open_tickets'])}):")
    if not report["open_tickets"]:
        lines.append("  (none)")
    for t in report["open_tickets"]:
        who = f" @{t['assignee']}" if t["assignee"] else ""
        lines.append(f"  {t['code']}  [{t['status']}] {t['title']}{who} - {t['pending_auditables']} pending")
    lines.append("")
    lines.append(f"Alarms due ({len(report['alarms_due'])}):")
    if not report["alarms_due"]:
        lines.append("  (none)")
    for a in report["alarms_due"]:
        when = f"OVERDUE by {-a['days_left']} day(s)" if a["overdue"] else f"due in {a['days_left']} day(s)"
        lines.append(f"  {a['code']} / {a['key']}: {a['auditable_title']} - {a['due_date']} ({when})")
    lines.append("")
    integrity = report["integrity"]
    status = "OK" if integrity["ok"] else "BROKEN - run 'verify' for details"
    rows = ", ".join(f"{k} {v['rows']}" for k, v in integrity["logs"].items())
    lines.append(f"Hash chains: {status} ({rows})")
    return "\n".join(lines)
