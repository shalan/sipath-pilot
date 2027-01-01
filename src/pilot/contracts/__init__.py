# SPDX-License-Identifier: Apache-2.0
"""Versioned contracts: schemas, semantic rules and digest definitions.

``check_record`` is the one entry point most callers need. It runs the schema
first and the cross-field rules only on a record that conforms.
"""

from __future__ import annotations

from typing import Any

from pilot.canonical import FormatError, strict_loads
from pilot.contracts import semantic
from pilot.contracts.registry import Issue, record_ids, validate

__all__ = ["Issue", "check_record", "check_text", "record_ids"]


def check_record(record: Any, expect: str | tuple[str, ...] | None = None) -> list[Issue]:
    """Validate a parsed record. An empty list means it is acceptable."""
    issues = validate(record, expect)
    return issues or semantic.check(record)


def check_text(data: bytes | str, expect: str | tuple[str, ...] | None = None) -> list[Issue]:
    """Parse and validate a record from its serialized form."""
    try:
        record = strict_loads(data)
    except FormatError as exc:
        return [Issue("parse", exc.code, "", exc.detail)]
    return check_record(record, expect)
