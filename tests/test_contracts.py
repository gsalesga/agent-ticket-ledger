"""Contracts: the stdlib JSON Schema validator and the contract catalogue."""

import unittest

from helpers import CONTRACTS, LedgerTestCase

from agent_ticket_ledger.contracts import validate_contracts
from agent_ticket_ledger.engine import OPERATIONS
from agent_ticket_ledger.paths import contracts_dir
from agent_ticket_ledger.schema_validator import check_schema, validate


class ValidatorTests(unittest.TestCase):
    SCHEMA = {
        "type": "object", "additionalProperties": False, "required": ["code", "items"],
        "$defs": {"code": {"type": "string", "pattern": "^TIX-[0-9]{6}$"}},
        "properties": {
            "code": {"$ref": "#/$defs/code"},
            "items": {"type": "array", "minItems": 1, "maxItems": 2, "items": {"type": "integer", "minimum": 0, "maximum": 9}},
            "kind": {"enum": ["a", "b"]},
            "either": {"oneOf": [{"type": "string"}, {"type": "integer"}]},
        },
    }

    def test_valid_instance(self):
        self.assertEqual(validate({"code": "TIX-000001", "items": [1, 2], "kind": "a", "either": 3}, self.SCHEMA), [])

    def test_errors_are_reported(self):
        errors = validate({"code": "BAD", "items": [], "kind": "z", "extra": 1, "either": 1.5}, self.SCHEMA)
        text = " | ".join(errors)
        for fragment in ("pattern", "fewer than 1", "one of", "unexpected property 'extra'", "exactly one"):
            self.assertIn(fragment, text)

    def test_type_checks_do_not_confuse_booleans_and_integers(self):
        self.assertTrue(validate({"code": "TIX-000001", "items": [True]}, self.SCHEMA))

    def test_missing_required(self):
        self.assertIn("$: missing required property 'items'", validate({"code": "TIX-000001"}, self.SCHEMA))

    def test_unsupported_keywords_are_detected(self):
        self.assertTrue(check_schema({"type": "object", "if": {}, "then": {}}))
        self.assertEqual(check_schema(self.SCHEMA), [])


class ContractCatalogueTests(LedgerTestCase):
    def test_validate_contracts_passes(self):
        report = validate_contracts(contracts_dir(), OPERATIONS.keys())
        self.assertTrue(report["ok"], report["problems"])
        self.assertGreaterEqual(report["examples_checked"], 4)

    def test_every_operation_has_a_contract_and_vice_versa(self):
        self.assertEqual(set(CONTRACTS.operations), set(OPERATIONS))
        self.assertEqual(set(CONTRACTS.envelope["properties"]["operation"]["enum"]), set(OPERATIONS))

    def test_invalid_envelope_is_rejected(self):
        from agent_ticket_ledger.engine import execute
        response = execute(self.db, "gateway", {"contract_version": "1.0", "id": "missing-requester", "operation": "ticket.list",
                                                "payload": {}}, contracts=CONTRACTS)
        self.assertEqual(response["error"]["code"], "INVALID_ENVELOPE")
        self.assertEqual(CONTRACTS.validate_response(response), [])

    def test_invalid_payload_is_rejected_before_touching_the_database(self):
        before = self.log_rows()
        self.fails("INVALID_PAYLOAD", "ticket-writer", "ticket.create", {"template": {"name": "x"}, "title": "", "rogue": 1})
        self.assertEqual(self.log_rows(), before)

    def test_responses_match_the_response_contract(self):
        self.make_template()
        ok = self.run_op("ticket-writer", "ticket.create", {"template": {"name": "bug-triage"}, "title": "Fictional"})
        bad = self.run_op("ticket-writer", "ticket.close", {"ticket": "TIX-000042", "reason": "does not exist"})
        self.assertEqual(CONTRACTS.validate_response(ok), [])
        self.assertEqual(CONTRACTS.validate_response(bad), [])
        self.assertEqual(bad["error"]["code"], "NOT_FOUND")

    def test_broken_catalogue_is_reported(self):
        import json
        import shutil
        broken = self.tmp / "contracts"
        shutil.copytree(contracts_dir(), broken)
        (broken / "operations" / "ticket.view.schema.json").unlink()
        env = json.loads((broken / "envelope.schema.json").read_text(encoding="utf-8"))
        env["properties"]["payload"]["patternProperties"] = {}
        (broken / "envelope.schema.json").write_text(json.dumps(env), encoding="utf-8")
        report = validate_contracts(broken, OPERATIONS.keys())
        self.assertFalse(report["ok"])
        self.assertTrue(any("patternProperties" in p for p in report["problems"]))


if __name__ == "__main__":
    unittest.main()
