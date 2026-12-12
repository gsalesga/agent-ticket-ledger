"""Loading and validating the JSON contracts (envelope, response and operation payloads)."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Iterable

from . import CONTRACT_VERSION
from .errors import LedgerError
from .schema_validator import check_schema, validate


def _load(path: Path) -> dict:
    return json.loads(path.read_text(encoding="utf-8"))


class Contracts:
    """In-memory view of a contracts/ directory."""

    def __init__(self, directory: Path) -> None:
        self.directory = Path(directory)
        if not (self.directory / "envelope.schema.json").is_file():
            raise LedgerError("INTERNAL", f"contracts directory not found or incomplete: {self.directory}")
        self.envelope = _load(self.directory / "envelope.schema.json")
        self.response = _load(self.directory / "response.schema.json")
        self.operations = {
            p.name[: -len(".schema.json")]: _load(p)
            for p in sorted((self.directory / "operations").glob("*.schema.json"))
        }

    def validate_envelope(self, envelope: object) -> None:
        errors = validate(envelope, self.envelope)
        if errors:
            raise LedgerError("INVALID_ENVELOPE", "envelope does not match envelope.schema.json", errors)
        self.validate_payload(envelope["operation"], envelope["payload"])

    def validate_payload(self, operation: str, payload: object) -> None:
        schema = self.operations.get(operation)
        if schema is None:
            raise LedgerError("UNKNOWN_OPERATION", f"no contract for operation {operation!r}")
        errors = validate(payload, schema)
        if errors:
            raise LedgerError("INVALID_PAYLOAD", f"payload does not match operations/{operation}.schema.json", errors)
        if operation == "batch":
            for i, step in enumerate(payload["steps"]):
                try:
                    self.validate_payload(step["operation"], step["payload"])
                except LedgerError as exc:
                    raise LedgerError(exc.code, f"batch step {i}: {exc.message}", exc.details) from None

    def validate_response(self, response: object) -> list[str]:
        return validate(response, self.response)


def validate_contracts(directory: Path, operation_names: Iterable[str], extra_files: Iterable[str] = ()) -> dict:
    """Check every schema, cross-check the operation catalogue and validate all examples."""
    directory = Path(directory)
    problems: list[str] = []
    checked: list[str] = []
    files = [directory / "envelope.schema.json", directory / "response.schema.json",
             *sorted((directory / "operations").glob("*.schema.json"))]
    for path in files:
        rel = path.relative_to(directory).as_posix()
        try:
            schema = _load(path)
        except (OSError, json.JSONDecodeError) as exc:
            problems.append(f"{rel}: cannot load ({exc})")
            continue
        problems += [f"{rel}: {p}" for p in check_schema(schema)]
        checked.append(rel)
    if problems:
        return {"ok": False, "schemas_checked": len(checked), "examples_checked": 0, "problems": problems}

    contracts = Contracts(directory)
    envelope_ops = set(contracts.envelope["properties"]["operation"]["enum"])
    files_ops = set(contracts.operations)
    engine_ops = set(operation_names)
    if contracts.envelope["properties"]["contract_version"].get("const") != CONTRACT_VERSION:
        problems.append(f"envelope.schema.json: contract_version must be {CONTRACT_VERSION}")
    for missing in sorted(envelope_ops - files_ops):
        problems.append(f"operation '{missing}' is in the envelope enum but has no schema file")
    for missing in sorted(files_ops - envelope_ops):
        problems.append(f"operations/{missing}.schema.json is not listed in the envelope enum")
    for missing in sorted(engine_ops ^ files_ops):
        problems.append(f"operation '{missing}' is not implemented by both the engine and the contracts")

    examples = sorted((directory / "examples").glob("*.json")) if (directory / "examples").is_dir() else []
    examples += [Path(p) for p in extra_files]
    for path in examples:
        label = path.name
        try:
            doc = _load(path)
        except (OSError, json.JSONDecodeError) as exc:
            problems.append(f"{label}: cannot load ({exc})")
            continue
        if path.name.endswith(".response.json"):
            problems += [f"{label}: {e}" for e in contracts.validate_response(doc)]
        else:
            try:
                contracts.validate_envelope(doc)
            except LedgerError as exc:
                details = exc.details if isinstance(exc.details, list) else []
                problems.append(f"{label}: {exc.message} {details}")
    return {"ok": not problems, "schemas_checked": len(checked), "examples_checked": len(examples),
            "operations": sorted(files_ops), "problems": problems}
