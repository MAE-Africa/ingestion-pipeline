"""Validates constructed BookDocument dicts against the one canonical schema
(schema/book-document.schema.json) before output.py writes anything. No generated
Python types — ingestion code builds and validates plain dicts. See README.md.
"""

import json
from pathlib import Path
from typing import Any

import jsonschema

_SCHEMA_PATH = Path(__file__).resolve().parents[2] / "schema" / "book-document.schema.json"
_schema_cache: dict[str, Any] | None = None


def _load_schema() -> dict[str, Any]:
    global _schema_cache
    if _schema_cache is None:
        _schema_cache = json.loads(_SCHEMA_PATH.read_text())
    return _schema_cache


class SchemaValidationError(Exception):
    def __init__(self, errors: list[jsonschema.exceptions.ValidationError]):
        self.errors = errors
        summary = "\n".join(
            f"  {'.'.join(str(p) for p in e.path) or '<root>'}: {e.message}" for e in errors
        )
        super().__init__(f"BookDocument failed schema validation:\n{summary}")


def validate_book_document(data: dict[str, Any]) -> None:
    """Raises SchemaValidationError if `data` doesn't conform to the canonical schema."""
    validator = jsonschema.Draft202012Validator(_load_schema())
    errors = sorted(validator.iter_errors(data), key=lambda e: list(map(str, e.path)))
    if errors:
        raise SchemaValidationError(errors)
