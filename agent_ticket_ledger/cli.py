"""Command-line interface: python -m agent_ticket_ledger <command> [options]."""

from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path

from . import CONTRACT_VERSION, SCHEMA_VERSION, __version__
from .chain import verify_all
from .contracts import Contracts, validate_contracts
from .db import ADMIN, AUDITABLE_WRITER, GATEWAY, ROLES, init_db, open_db
from .engine import OPERATIONS, execute, seed_auditable_types
from .errors import LedgerError
from .paths import attachments_dir, contracts_dir, resolve_db, schema_path, seed_path
from .report import daily_report, render_text

EXIT_OK, EXIT_ERROR, EXIT_USAGE, EXIT_TAMPERED = 0, 1, 2, 3


def _print_json(obj) -> None:
    print(json.dumps(obj, indent=2, ensure_ascii=False))


def _read_envelope(args) -> dict:
    if args.json is not None:
        text = args.json
    elif args.file in (None, "-"):
        text = sys.stdin.read()
    else:
        text = Path(args.file).read_text(encoding="utf-8")
    try:
        return json.loads(text)
    except json.JSONDecodeError as exc:
        raise LedgerError("INVALID_ENVELOPE", f"input is not valid JSON: {exc}") from None


def cmd_init(args) -> int:
    db = resolve_db(args.db, args.dir)
    init_db(db, schema_path(args.schema))
    print(f"initialized {db} (schema v{SCHEMA_VERSION}, WAL, foreign keys on)")
    return EXIT_OK


def cmd_seed(args) -> int:
    db = resolve_db(args.db, args.dir)
    result = seed_auditable_types(db, seed_path(args.file), actor=args.actor,
                                  contracts=Contracts(contracts_dir(args.contracts)))
    if args.json:
        _print_json(result)
    elif result["ok"]:
        print(f"seed: created {result['created'] or 'nothing'}; already present {result['skipped'] or 'nothing'}")
    else:
        print(f"seed failed: {result['error']['code']}: {result['error']['message']}", file=sys.stderr)
    return EXIT_OK if result["ok"] else EXIT_ERROR


def cmd_exec(args, require_batch: bool = False) -> int:
    envelope = _read_envelope(args)
    if require_batch and (not isinstance(envelope, dict) or envelope.get("operation") != "batch"):
        raise LedgerError("INVALID_ENVELOPE", "the batch command expects an envelope whose operation is 'batch'")
    response = execute(resolve_db(args.db, args.dir), args.actor, envelope, dry_run=args.dry_run,
                       contracts=Contracts(contracts_dir(args.contracts)))
    _print_json(response)
    return EXIT_OK if response["ok"] else EXIT_ERROR


def cmd_verify(args) -> int:
    db = resolve_db(args.db, args.dir)
    conn = open_db(db, ADMIN)
    try:
        report = verify_all(conn, attachments_dir(db))
    finally:
        conn.close()
    if args.json:
        _print_json(report)
    else:
        for log in report["logs"]:
            print(f"{log['log']:<15} rows={log['rows']:<5} head={log['head'][:16]}...  {'OK' if log['ok'] else 'BROKEN'}")
        print(f"sqlite integrity_check: {', '.join(report['integrity_check'])}")
        print(f"foreign key violations: {len(report['foreign_key_violations'])}")
        print(f"signature problems:     {len(report['signature_problems'])}")
        print(f"attachment problems:    {len(report['attachment_problems'])}")
        for log in report["logs"]:
            for p in log["problems"]:
                print(f"  ! {p['log']} id={p['id']}: {p['problem']}")
        for p in report["signature_problems"] + report["attachment_problems"]:
            print(f"  ! {p}")
        print("RESULT: " + ("OK - no tampering detected" if report["ok"] else "TAMPERING OR CORRUPTION DETECTED"))
    return EXIT_OK if report["ok"] else EXIT_TAMPERED


def cmd_validate_contracts(args) -> int:
    report = validate_contracts(contracts_dir(args.contracts), OPERATIONS.keys(), args.file or ())
    if args.json:
        _print_json(report)
    else:
        print(f"schemas checked:  {report['schemas_checked']}")
        print(f"examples checked: {report['examples_checked']}")
        for p in report["problems"]:
            print(f"  ! {p}")
        print("RESULT: " + ("OK" if report["ok"] else "FAILED"))
    return EXIT_OK if report["ok"] else EXIT_ERROR


def cmd_daily_report(args) -> int:
    report = daily_report(resolve_db(args.db, args.dir), today=args.today, role=args.actor)
    if args.json:
        _print_json(report)
    else:
        print(render_text(report))
    return EXIT_OK


def cmd_operations(args) -> int:
    for op in OPERATIONS.values():
        owner = "any role (read)" if op.owner is None else ("per step" if op.owner == "*" else op.owner)
        print(f"{op.name:<28} {owner:<18} {op.summary}")
    return EXIT_OK


def build_parser() -> argparse.ArgumentParser:
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--db", help="database file (env ATL_DB)")
    common.add_argument("--dir", help="data directory: <dir>/ledger.db and <dir>/attachments (env ATL_DIR)")
    contracts = argparse.ArgumentParser(add_help=False)
    contracts.add_argument("--contracts", help="contracts directory (env ATL_CONTRACTS)")
    actor_default = os.environ.get("ATL_ACTOR")

    parser = argparse.ArgumentParser(prog="agent-ticket-ledger",
                                     description="Auditable single-writer ticket ledger for multi-agent systems.")
    parser.add_argument("--version", action="version",
                        version=f"%(prog)s {__version__} (schema v{SCHEMA_VERSION}, contract {CONTRACT_VERSION})")
    sub = parser.add_subparsers(dest="command", required=True, metavar="COMMAND")

    p = sub.add_parser("init", parents=[common], help="create a new ledger database")
    p.add_argument("--schema", help="schema file (env ATL_SCHEMA)")
    p.set_defaults(func=cmd_init)

    p = sub.add_parser("seed", parents=[common, contracts], help="load the generic auditable types")
    p.add_argument("--file", help="seed file (env ATL_SEED)")
    p.add_argument("--actor", default=AUDITABLE_WRITER, choices=ROLES)
    p.add_argument("--json", action="store_true")
    p.set_defaults(func=cmd_seed)

    for name, require_batch, text in (("exec", False, "execute one envelope (JSON)"),
                                      ("batch", True, "execute a batch envelope atomically (all or nothing)")):
        p = sub.add_parser(name, parents=[common, contracts], help=text)
        p.add_argument("--actor", default=actor_default, required=actor_default is None, choices=ROLES,
                       help="role that executes the request (env ATL_ACTOR)")
        src = p.add_mutually_exclusive_group()
        src.add_argument("--file", help="envelope file ('-' or omitted = stdin)")
        src.add_argument("--json", help="envelope as an inline JSON string")
        p.add_argument("--dry-run", action="store_true", help="run every check and roll back: nothing is written")
        p.set_defaults(func=lambda a, rb=require_batch: cmd_exec(a, rb))

    p = sub.add_parser("verify", parents=[common], help="verify hash chains, signatures, attachments and SQLite integrity")
    p.add_argument("--json", action="store_true")
    p.set_defaults(func=cmd_verify)

    p = sub.add_parser("validate-contracts", parents=[contracts], help="check schemas and validate example envelopes")
    p.add_argument("--file", action="append", help="extra envelope file to validate (repeatable)")
    p.add_argument("--json", action="store_true")
    p.set_defaults(func=cmd_validate_contracts)

    p = sub.add_parser("daily-report", parents=[common], help="read-only report of open tickets and due alarms")
    p.add_argument("--today", help="report date YYYY-MM-DD (default: today, UTC)")
    p.add_argument("--actor", default=GATEWAY, choices=ROLES)
    p.add_argument("--json", action="store_true")
    p.set_defaults(func=cmd_daily_report)

    p = sub.add_parser("operations", help="list operations and their owning role")
    p.set_defaults(func=cmd_operations)
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        return args.func(args)
    except LedgerError as exc:
        print(f"error: {exc.code}: {exc.message}", file=sys.stderr)
        if exc.details:
            print(json.dumps(exc.details, indent=2, ensure_ascii=False), file=sys.stderr)
        return EXIT_USAGE if exc.code in ("INVALID_ENVELOPE",) else EXIT_ERROR
