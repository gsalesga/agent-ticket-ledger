#!/usr/bin/env python3
"""Runnable demo of agent-ticket-ledger with FICTIONAL agents and FICTIONAL cases.

    python3 examples/fictional_workflow.py            # temporary directory, removed at the end
    python3 examples/fictional_workflow.py --dir demo --keep

AgentA, AgentB and ReviewerBot are made-up agents; "bug-triage" and "onboarding"
are made-up cases. Nothing here describes real people, companies or systems.
The script exits with status 0 only if every step behaves as expected
(including the steps that are EXPECTED to be rejected) and "verify" is clean.
"""

from __future__ import annotations

import argparse
import json
import shutil
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from agent_ticket_ledger import CONTRACT_VERSION  # noqa: E402
from agent_ticket_ledger.chain import verify_all  # noqa: E402
from agent_ticket_ledger.contracts import Contracts  # noqa: E402
from agent_ticket_ledger.db import ADMIN, init_db, open_db  # noqa: E402
from agent_ticket_ledger.engine import execute, seed_auditable_types  # noqa: E402
from agent_ticket_ledger.paths import attachments_dir, contracts_dir, schema_path, seed_path  # noqa: E402
from agent_ticket_ledger.report import daily_report, render_text  # noqa: E402


def run(data_dir: Path, scenario: dict) -> bool:
    db = data_dir / "ledger.db"
    contracts = Contracts(contracts_dir())
    init_db(db, schema_path())
    seeded = seed_auditable_types(db, seed_path(), contracts=contracts)
    print(f"[setup] ledger initialised; seeded auditable types: {', '.join(seeded['created'])}")
    all_good = True
    for i, step in enumerate(scenario["steps"], start=1):
        envelope = {"contract_version": CONTRACT_VERSION, "id": f"demo-{i:04d}-{step['operation']}",
                    "operation": step["operation"], "requester": {"kind": "agent", "id": step["agent"]},
                    "payload": step["payload"]}
        response = execute(db, step["role"], envelope, dry_run=step.get("dry_run", False), contracts=contracts)
        expected = step.get("expect", "ok")
        outcome = "ok" if response["ok"] else response["error"]["code"]
        good = outcome == expected
        result = response.get("result") or {}
        for k, v in step.get("expect_result", {}).items():
            if result.get(k) != v:
                good = False
                print(f"        expected result[{k!r}] == {v!r}, got {result.get(k)!r}")
        all_good &= good
        mark = "PASS" if good else "FAIL"
        tag = " (dry run)" if step.get("dry_run") else ""
        print(f"[{mark}] {i:02d}. {step['say']}{tag} -> {outcome}")
        if step["operation"] == "ticket.list" and response["ok"]:
            for t in result["tickets"]:
                print(f"         {t['code']}  {t['status']:<14} pending={t['pending_auditables']}  {t['title']}")
    print()
    print(render_text(daily_report(db, today=scenario.get("report_date"))))
    conn = open_db(db, ADMIN)
    try:
        integrity = verify_all(conn, attachments_dir(db))
    finally:
        conn.close()
    rows = sum(log["rows"] for log in integrity["logs"])
    print()
    print(f"[verify] {rows} hash-chained log rows; integrity {'OK' if integrity['ok'] else 'BROKEN'}")
    return all_good and integrity["ok"]


def main() -> int:
    parser = argparse.ArgumentParser(description="Fictional end-to-end demo of agent-ticket-ledger.")
    parser.add_argument("--dir", help="data directory (default: a temporary directory)")
    parser.add_argument("--keep", action="store_true", help="keep the data directory afterwards")
    parser.add_argument("--scenario", default=str(Path(__file__).with_name("fictional_workflow.json")))
    args = parser.parse_args()
    scenario = json.loads(Path(args.scenario).read_text(encoding="utf-8"))
    print("agent-ticket-ledger demo - FICTIONAL DATA ONLY\n")
    data_dir = Path(args.dir) if args.dir else Path(tempfile.mkdtemp(prefix="atl-demo-"))
    if (data_dir / "ledger.db").exists():
        print(f"error: {data_dir}/ledger.db already exists; choose an empty --dir", file=sys.stderr)
        return 2
    try:
        ok = run(data_dir, scenario)
    finally:
        if not args.keep:
            shutil.rmtree(data_dir, ignore_errors=True)
    print("\nDEMO " + ("PASSED" if ok else "FAILED"))
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
