#!/usr/bin/env python3
"""End-to-end walkthrough of the four agents around agent-ticket-ledger, through the CLI.

    python3 examples/multi_agent_walkthrough.py            # fresh temporary ledger, removed at the end
    python3 examples/multi_agent_walkthrough.py --dir demo --keep

Each step runs the same CLI command that the corresponding agent would run, with
that agent's database role:

    auditable-type catalogue  -> auditable-writer
    template manager          -> template-writer
    ticket creator            -> ticket-writer
    ticket desk               -> gateway (delegated to the owning role)

It follows docs/quickstart-grok-bot.md. All agents, names and data are FICTIONAL.
The script never touches an existing ledger: it refuses a --dir that already exists.
It exits with status 0 only if every step behaves as expected (including the
steps that must be rejected) and `verify` is clean.
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
OWNER = {"kind": "human", "id": "owner"}


class Walkthrough:
    def __init__(self, data_dir: Path) -> None:
        self.data_dir = data_dir
        self.ok = True
        self.env = {k: v for k, v in os.environ.items() if not k.startswith("ATL_")}
        self.env["ATL_DIR"] = str(data_dir)

    def cli(self, *args: str, stdin: str | None = None) -> tuple[int, str, str]:
        proc = subprocess.run(
            [sys.executable, "-m", "agent_ticket_ledger", *args],
            cwd=ROOT, env=self.env, input=stdin, capture_output=True, text=True,
        )
        return proc.returncode, proc.stdout, proc.stderr

    def check(self, label: str, condition: bool, detail: str = "") -> None:
        print(f"  [{'ok' if condition else 'FAIL'}] {label}" + (f" -- {detail}" if detail and not condition else ""))
        if not condition:
            self.ok = False

    def request(self, label: str, command: str, role: str, operation: str, payload: dict,
                requester: dict | None = None, expect_ok: bool = True,
                expect_error: str | None = None) -> dict:
        envelope = {
            "contract_version": "1.0",
            "operation": operation,
            "requester": requester or OWNER,
            "payload": payload,
        }
        code, out, err = self.cli(command, "--actor", role, "--file", "-", stdin=json.dumps(envelope))
        try:
            response = json.loads(out)
        except ValueError:
            self.check(label, False, f"no JSON response (exit {code}): {err.strip()}")
            return {}
        if expect_ok:
            self.check(f"{label} [{role}: {operation}]", code == 0 and response.get("ok") is True,
                       json.dumps(response.get("error")))
        else:
            got = (response.get("error") or {}).get("code")
            self.check(f"{label} [{role}: {operation}] -> rejected with {expect_error}",
                       code != 0 and response.get("ok") is False and got == expect_error, f"got {got}")
        return response


def run(data_dir: Path) -> bool:
    w = Walkthrough(data_dir)

    print("[setup] fresh ledger")
    code, out, err = w.cli("init")
    w.check("init", code == 0, err)
    code, out, err = w.cli("seed")
    w.check("seed generic auditable types", code == 0, err)

    print("[auditable-type catalogue] create a type after the owner's approval")
    w.request("create type measurement", "exec", "auditable-writer", "auditable_type.create", {
        "code": "measurement",
        "name": "Measurement",
        "description": "Fictional example: a numeric measurement with its unit.",
        "has_state": True,
        "allowed_states": ["open", "resolved", "not_applicable"],
        "data_schema": {
            "type": "object",
            "additionalProperties": False,
            "properties": {"value": {"type": "number"}, "unit": {"type": "string", "maxLength": 16}},
        },
    })
    w.request("catalogue agent cannot publish templates", "exec", "auditable-writer", "template.publish",
              {"name": "equipment-check", "version": 1}, expect_ok=False, expect_error="PERMISSION_DENIED")

    print("[template manager] category, draft template, publish after the owner's approval")
    w.request("create category Engineering", "exec", "template-writer", "category.create", {"name": "Engineering"})
    template = {
        "name": "equipment-check",
        "title": "Equipment check",
        "description": "Fictional example: check a piece of equipment and record a measurement.",
        "auditables": [
            {"key": "inspect", "type": "task", "title": "Inspect the equipment", "required": True},
            {"key": "reading", "type": "measurement", "title": "Record the measurement", "required": True},
            {"key": "notes", "type": "comment", "title": "Notes"},
            {"key": "approval", "type": "signature", "title": "Owner approval", "required": True},
        ],
        "default_categories": ["Engineering"],
    }
    w.request("create draft equipment-check", "exec", "template-writer", "template.create", template)
    w.request("publish equipment-check v1", "exec", "template-writer", "template.publish",
              {"name": "equipment-check", "version": 1})

    print("[ticket creator] create a ticket from the published template")
    created = w.request("create ticket", "exec", "ticket-writer", "ticket.create", {
        "template": {"name": "equipment-check"},
        "title": "Fictional example: monthly check of unit A",
    })
    ticket = (created.get("result") or {}).get("code", "TIX-000001")
    w.request("ticket creator cannot sign", "exec", "ticket-writer", "auditable.sign",
              {"ticket": ticket, "key": "approval", "signer": "Example Owner", "signer_kind": "human"},
              expect_ok=False, expect_error="PERMISSION_DENIED")

    print("[ticket desk] query, work, sign and close on the owner's behalf")
    view = w.request("view ticket", "exec", "gateway", "ticket.view", {"ticket": ticket})
    w.request("resolve inspect", "exec", "gateway", "auditable.set_state",
              {"ticket": ticket, "key": "inspect", "state": "resolved", "expected_state": "open"})
    w.request("close too early", "exec", "gateway", "ticket.close",
              {"ticket": ticket, "reason": "Fictional: closed too early"},
              expect_ok=False, expect_error="REQUIRED_PENDING")
    w.request("resolve reading, add a comment", "batch", "gateway", "batch", {"steps": [
        {"operation": "auditable.set_state",
         "payload": {"ticket": ticket, "key": "reading", "state": "resolved", "expected_state": "open"}},
        {"operation": "auditable.comment",
         "payload": {"ticket": ticket, "text": "Fictional example: reading within range."}},
    ]})
    w.request("owner signs approval", "exec", "gateway", "auditable.sign",
              {"ticket": ticket, "key": "approval", "signer": "Example Owner", "signer_kind": "human"})
    w.request("close ticket", "exec", "gateway", "ticket.close",
              {"ticket": ticket, "reason": "Fictional: check finished"})
    closed = w.request("view closed ticket", "exec", "gateway", "ticket.view", {"ticket": ticket})
    result = closed.get("result") or {}
    status = (result.get("ticket") or {}).get("status") if isinstance(result.get("ticket"), dict) else result.get("status")
    w.check("ticket is closed", status == "closed", json.dumps(result)[:300])
    if view:
        w.check("view returned the ticket", view.get("ok") is True)

    print("[ticket creator] review")
    code, out, err = w.cli("verify")
    w.check("verify OK", code == 0 and "RESULT: OK" in out, out + err)
    code, out, err = w.cli("daily-report")
    w.check("daily-report", code == 0, err)

    print("WALKTHROUGH PASSED" if w.ok else "WALKTHROUGH FAILED")
    return w.ok


def main() -> int:
    parser = argparse.ArgumentParser(description="Simulate the four agents' steps through the CLI.")
    parser.add_argument("--dir", help="create the ledger in this NEW directory (default: a temporary one)")
    parser.add_argument("--keep", action="store_true", help="keep the temporary directory")
    args = parser.parse_args()

    if args.dir:
        data_dir = Path(args.dir)
        if data_dir.exists():
            print(f"refusing to use existing directory {data_dir}; choose a new one", file=sys.stderr)
            return 2
        data_dir.mkdir(parents=True)
        cleanup = False
    else:
        data_dir = Path(tempfile.mkdtemp(prefix="atl-walkthrough-"))
        cleanup = not args.keep
    try:
        return 0 if run(data_dir) else 1
    finally:
        if cleanup:
            shutil.rmtree(data_dir, ignore_errors=True)
        else:
            print(f"ledger kept in {data_dir}")


if __name__ == "__main__":
    sys.exit(main())
