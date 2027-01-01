# SPDX-License-Identifier: Apache-2.0
"""The offline ``pilot`` commands."""

from __future__ import annotations

import json
import subprocess
import sys

import pytest

from conftest import INVALID, VALID
from pilot import __version__
from pilot.cli.main import EXIT_INVALID, EXIT_OK, EXIT_USAGE, main
from pilot.contracts import record_ids


def test_validate_accepts_the_valid_examples(capsys):
    assert main(["validate", str(VALID)]) == EXIT_OK
    out = capsys.readouterr().out.splitlines()
    assert len(out) == len(list(VALID.glob("*.json")))
    assert all(": ok (pilot." in line for line in out)


def test_validate_refuses_the_invalid_examples(capsys):
    files = sorted(p for p in INVALID.glob("*.json") if p.name != "expected.json")
    assert main(["validate", *map(str, files), "--format", "json"]) == EXIT_INVALID
    report = json.loads(capsys.readouterr().out)
    assert len(report) == len(files)
    assert not any(entry["valid"] for entry in report)
    assert all(entry["issues"] for entry in report)


def test_validate_reports_stage_code_and_pointer(capsys):
    path = INVALID / "campaign-knob-not-in-platform.json"
    assert main(["validate", str(path)]) == EXIT_INVALID
    out = capsys.readouterr().out
    assert "semantic.knob_not_in_platform" in out
    assert "/task/allowed_edits/knobs/1" in out


def test_validate_mixed_paths_fail_as_a_whole(capsys):
    good = VALID / "close.json"
    bad = INVALID / "proposal-extra-member.json"
    assert main(["validate", str(good), str(bad)]) == EXIT_INVALID
    out = capsys.readouterr().out
    assert f"{good}: ok (pilot.close/v1)" in out
    assert f"{bad}: invalid" in out


def test_validate_expect_restricts_the_contract(capsys):
    path = str(VALID / "proposal-variant.json")
    assert main(["validate", path, "--expect", "pilot.proposal/v1"]) == EXIT_OK
    assert main(["validate", path, "--expect", "pilot.campaign/v1"]) == EXIT_INVALID
    assert "format.unknown_schema" in capsys.readouterr().out


def test_validate_missing_path_is_a_usage_error(tmp_path, capsys):
    assert main(["validate", str(tmp_path / "absent.json")]) == EXIT_USAGE
    assert "cannot read" in capsys.readouterr().err
    assert main(["validate", str(tmp_path)]) == EXIT_USAGE
    assert "no files" in capsys.readouterr().err


def test_schemas_lists_every_contract(capsys):
    assert main(["schemas"]) == EXIT_OK
    lines = capsys.readouterr().out.splitlines()
    assert [line.split()[0] for line in lines] == list(record_ids())
    assert all(line.split()[1].startswith("sha256:") for line in lines)
    assert main(["schemas", "--format", "json"]) == EXIT_OK
    assert [row["schema"] for row in json.loads(capsys.readouterr().out)] == list(record_ids())


def test_digest_is_canonical(tmp_path, capsys):
    one, two, bad = tmp_path / "one.json", tmp_path / "two.json", tmp_path / "bad.json"
    one.write_text('{"b": 2, "a": [1.0, 2e0]}')
    two.write_text('{\n  "a": [1, 2],\n  "b": 2\n}\n')
    bad.write_text('{"a": 1, "a": 2}')
    assert main(["digest", str(one)]) == EXIT_OK
    first = capsys.readouterr().out
    assert main(["digest", str(two)]) == EXIT_OK
    assert capsys.readouterr().out == first
    assert first.startswith("sha256:") and len(first.strip()) == 71
    assert main(["digest", str(bad)]) == EXIT_INVALID
    assert "format.duplicate_key" in capsys.readouterr().err
    assert main(["digest", str(tmp_path / "absent.json")]) == EXIT_USAGE


def test_version_and_usage(capsys):
    with pytest.raises(SystemExit) as caught:
        main(["--version"])
    assert caught.value.code == 0
    assert capsys.readouterr().out.strip() == f"pilot {__version__}"
    with pytest.raises(SystemExit) as caught:
        main([])
    assert caught.value.code == EXIT_USAGE


def test_module_entry_point():
    done = subprocess.run(
        [sys.executable, "-m", "pilot", "validate", str(VALID / "close.json")],
        capture_output=True,
        text=True,
        check=False,
    )
    assert done.returncode == EXIT_OK
    assert "ok (pilot.close/v1)" in done.stdout
