# SPDX-License-Identifier: Apache-2.0
from __future__ import annotations

import copy
import json
from pathlib import Path
from typing import Any

import pytest

ROOT = Path(__file__).resolve().parents[1]
EXAMPLES = ROOT / "schemas" / "examples"
VALID = EXAMPLES / "valid"
INVALID = EXAMPLES / "invalid"


def load_valid(name: str) -> dict[str, Any]:
    return json.loads((VALID / f"{name}.json").read_text(encoding="utf-8"))


@pytest.fixture
def example():
    """Return a fresh copy of a valid example record by name."""

    def get(name: str) -> dict[str, Any]:
        return copy.deepcopy(load_valid(name))

    return get
