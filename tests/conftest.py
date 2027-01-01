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


DOCKER = '''#!{python}
"""A stand-in for the Docker CLI. It lists and stops what its scenario file says."""
import json
import pathlib
import sys

here = pathlib.Path(__file__).parent
path = here / "docker.json"
scenario = json.loads(path.read_text())
with open(here / "docker.log", "a") as log:
    log.write(" ".join(sys.argv[1:3]) + "\\n")
if sys.argv[1] == "ps":
    sys.stdout.write("".join(line + "\\n" for line in scenario.get("ps", [])))
    raise SystemExit(scenario.get("ps_status", 0))
if sys.argv[1] == "kill":
    if scenario.get("kill_works", True):
        left = [line for line in scenario.get("ps", []) if not line.startswith(sys.argv[2])]
        fresh = path.with_name("docker.json.new")
        fresh.write_text(json.dumps({{**scenario, "ps": left}}))
        fresh.replace(path)
    raise SystemExit(scenario.get("kill_status", 0))
raise SystemExit(2)
'''


class Docker:
    """The scenario of the stand-in Docker CLI that is first on PATH during a test."""

    def __init__(self, folder: Path) -> None:
        self.path = folder / "docker.json"
        self.log = folder / "docker.log"
        self.set()

    def set(self, **scenario: Any) -> None:
        fresh = self.path.with_name("docker.json.tmp")
        fresh.write_text(json.dumps(scenario), encoding="utf-8")
        fresh.replace(self.path)

    def calls(self, command: str) -> int:
        if not self.log.exists():
            return 0
        return sum(1 for line in self.log.read_text().splitlines() if line.startswith(command))


@pytest.fixture(autouse=True)
def docker(request, tmp_path_factory, monkeypatch):
    """Keep every test but the live ones away from this machine's Docker.

    The SiPath worker lists and stops tool containers through the Docker
    CLI. The stand-in server starts none, so a test must neither depend on a
    Docker daemon nor be able to stop a real container. The stand-in CLI
    lists nothing unless a test says otherwise.
    """
    if request.module.__name__ == "test_sipath_live":
        yield None
        return
    import os
    import sys

    folder = tmp_path_factory.mktemp("docker")
    program = folder / "docker"
    program.write_text(DOCKER.format(python=sys.executable), encoding="utf-8")
    program.chmod(0o755)
    stand_in = Docker(folder)
    monkeypatch.setenv("PATH", str(folder) + os.pathsep + os.environ.get("PATH", ""))
    yield stand_in
