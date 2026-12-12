"""A small, dependency-free JSON Schema validator.

It implements the subset of JSON Schema (draft 2020-12 keywords) used by the
contracts in contracts/: type, enum, const, required, properties,
additionalProperties, items, minItems, maxItems, minLength, maxLength, pattern,
minimum, maximum, oneOf, $ref (local "#/..." only), plus annotations
($schema, $id, $defs, title, description, default, examples).
"""

from __future__ import annotations

import re
from typing import Any

ANNOTATIONS = {"$schema", "$id", "$defs", "title", "description", "default", "examples", "$comment"}
ASSERTIONS = {
    "type", "enum", "const", "required", "properties", "additionalProperties", "items",
    "minItems", "maxItems", "minLength", "maxLength", "pattern", "minimum", "maximum", "oneOf", "$ref",
}
SUPPORTED = ANNOTATIONS | ASSERTIONS

_TYPES = {
    "object": lambda v: isinstance(v, dict),
    "array": lambda v: isinstance(v, list),
    "string": lambda v: isinstance(v, str),
    "integer": lambda v: isinstance(v, int) and not isinstance(v, bool),
    "number": lambda v: isinstance(v, (int, float)) and not isinstance(v, bool),
    "boolean": lambda v: isinstance(v, bool),
    "null": lambda v: v is None,
}


def check_schema(schema: Any, path: str = "#") -> list[str]:
    """Return problems if *schema* uses keywords or shapes this validator does not support."""
    if not isinstance(schema, dict):
        return [f"{path}: schema must be an object"]
    problems = [f"{path}: unsupported keyword '{k}'" for k in sorted(set(schema) - SUPPORTED)]
    types = schema.get("type")
    for t in (types if isinstance(types, list) else [types] if types else []):
        if t not in _TYPES:
            problems.append(f"{path}: unknown type '{t}'")
    if "pattern" in schema:
        try:
            re.compile(schema["pattern"])
        except re.error as exc:
            problems.append(f"{path}: invalid pattern ({exc})")
    for key, sub in schema.get("properties", {}).items():
        problems += check_schema(sub, f"{path}/properties/{key}")
    for key, sub in schema.get("$defs", {}).items():
        problems += check_schema(sub, f"{path}/$defs/{key}")
    if isinstance(schema.get("items"), dict):
        problems += check_schema(schema["items"], f"{path}/items")
    if isinstance(schema.get("additionalProperties"), dict):
        problems += check_schema(schema["additionalProperties"], f"{path}/additionalProperties")
    for i, sub in enumerate(schema.get("oneOf", [])):
        problems += check_schema(sub, f"{path}/oneOf/{i}")
    ref = schema.get("$ref")
    if ref is not None and not (isinstance(ref, str) and ref.startswith("#/")):
        problems.append(f"{path}: only local '#/...' $ref values are supported")
    return problems


def _resolve(root: dict, ref: str) -> dict:
    node: Any = root
    for part in ref[2:].split("/"):
        node = node[part]
    return node


def validate(instance: Any, schema: dict, root: dict | None = None, path: str = "$") -> list[str]:
    """Validate *instance* against *schema*; return a list of human-readable errors (empty = valid)."""
    root = schema if root is None else root
    if "$ref" in schema:
        return validate(instance, _resolve(root, schema["$ref"]), root, path)
    errors: list[str] = []
    if "type" in schema:
        types = schema["type"] if isinstance(schema["type"], list) else [schema["type"]]
        if not any(_TYPES[t](instance) for t in types):
            return [f"{path}: expected type {'/'.join(types)}"]
    if "const" in schema and instance != schema["const"]:
        errors.append(f"{path}: must equal {schema['const']!r}")
    if "enum" in schema and instance not in schema["enum"]:
        errors.append(f"{path}: must be one of {schema['enum']}")
    if isinstance(instance, str):
        if "minLength" in schema and len(instance) < schema["minLength"]:
            errors.append(f"{path}: shorter than {schema['minLength']} characters")
        if "maxLength" in schema and len(instance) > schema["maxLength"]:
            errors.append(f"{path}: longer than {schema['maxLength']} characters")
        if "pattern" in schema and not re.search(schema["pattern"], instance):
            errors.append(f"{path}: does not match pattern {schema['pattern']!r}")
    if isinstance(instance, (int, float)) and not isinstance(instance, bool):
        if "minimum" in schema and instance < schema["minimum"]:
            errors.append(f"{path}: less than {schema['minimum']}")
        if "maximum" in schema and instance > schema["maximum"]:
            errors.append(f"{path}: greater than {schema['maximum']}")
    if isinstance(instance, list):
        if "minItems" in schema and len(instance) < schema["minItems"]:
            errors.append(f"{path}: fewer than {schema['minItems']} items")
        if "maxItems" in schema and len(instance) > schema["maxItems"]:
            errors.append(f"{path}: more than {schema['maxItems']} items")
        if isinstance(schema.get("items"), dict):
            for i, item in enumerate(instance):
                errors += validate(item, schema["items"], root, f"{path}[{i}]")
    if isinstance(instance, dict):
        for name in schema.get("required", []):
            if name not in instance:
                errors.append(f"{path}: missing required property '{name}'")
        props = schema.get("properties", {})
        extra = schema.get("additionalProperties", True)
        for key, value in instance.items():
            if key in props:
                errors += validate(value, props[key], root, f"{path}.{key}")
            elif extra is False:
                errors.append(f"{path}: unexpected property '{key}'")
            elif isinstance(extra, dict):
                errors += validate(value, extra, root, f"{path}.{key}")
    if "oneOf" in schema:
        matches = sum(1 for sub in schema["oneOf"] if not validate(instance, sub, root, path))
        if matches != 1:
            errors.append(f"{path}: must match exactly one alternative (matched {matches})")
    return errors
