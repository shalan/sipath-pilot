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


# -- campaigns ---------------------------------------------------------------


@pytest.fixture
def started(tmp_path, capsys):
    """A manifest on disk and a helper that runs it with the grid policy."""
    from support.harness import GRID, manifest

    path = tmp_path / "manifest.json"
    path.write_text(json.dumps(manifest()))

    def run(*options, points="3"):
        argv = ["run", str(path), "--dir", str(tmp_path / "campaign"), *options]
        status = main([*argv, "--", sys.executable, str(GRID), "--points", points])
        return status, capsys.readouterr()

    return run, tmp_path / "campaign", path


def test_run_inspect_and_resume(started, capsys):
    run, root, _ = started
    status, output = run()
    assert status == EXIT_OK
    assert "nomination   var.2 (stopped; improves on the baseline)" in output.out
    assert json.loads((root / "run.json").read_text())["worker"]["kind"] == "sim"

    assert main(["inspect", str(root), "--events", "--format", "json"]) == EXIT_OK
    info = json.loads(capsys.readouterr().out)
    assert info["phase"] == "nominated" and info["events"] == len(info["ledger"])
    assert info["attempts"] == {"baseline": 1, "improved": 1, "neutral": 1, "regressed": 1}
    assert info["nomination"]["attempt"] == info["incumbent"] == "var.2"
    assert info["remaining"] == {"turns": 20, "proposals": 5, "promotions": 5}

    assert main(["inspect", str(root), "--events"]) == EXIT_OK
    text = capsys.readouterr().out
    assert "visible_grade   var.2" in text and "rejections   -" in text
    assert f"contracts    v1 revision {info['contracts']['revision']}" in text

    assert main(["resume", str(root)]) == EXIT_OK, "resuming a finished campaign is a no-op"
    assert f"events       {info['events']}" in capsys.readouterr().out


def test_run_refuses_a_bad_manifest_a_used_directory_and_a_missing_policy(
    started, tmp_path, capsys
):
    run, root, manifest_path = started
    assert main(["run", str(manifest_path), "--dir", str(root)]) == EXIT_USAGE
    assert "after '--'" in capsys.readouterr().err
    assert not root.exists()

    broken = json.loads(manifest_path.read_text())
    broken["task"]["budgets"]["max_proposals"] = 99
    (tmp_path / "broken.json").write_text(json.dumps(broken))
    status = main(["run", str(tmp_path / "broken.json"), "--dir", str(root), "--", "x"])
    assert status == EXIT_INVALID and "semantic.budget_order" in capsys.readouterr().err
    assert main(["run", str(tmp_path / "none.json"), "--dir", str(root), "--", "x"]) == EXIT_USAGE
    capsys.readouterr()

    status, output = run("--seed", "7")
    assert status == EXIT_USAGE and "seed" in output.err
    status, output = run()
    assert status == EXIT_USAGE and "already exists" in output.err


def test_run_reports_a_refused_preflight_without_values(started, tmp_path):
    run, root, _ = started
    (tmp_path / "sim.json").write_text(json.dumps({"environment": {"threads_per_trial": 64}}))
    status, output = run("--worker-config", str(tmp_path / "sim.json"))
    assert status == 3
    assert "/threads_per_trial" in output.err and "64" not in output.err
    assert main(["resume", str(root)]) == 3, "and it stays refused"


def test_cancel_makes_the_next_resume_nominate(started, tmp_path, capsys):
    run, root, _ = started
    (tmp_path / "sim.json").write_text(json.dumps({"environment": {"threads_per_trial": 64}}))
    run("--worker-config", str(tmp_path / "sim.json"))  # refused at preflight, so unfinished
    assert main(["cancel", str(root)]) == EXIT_OK
    assert main(["cancel", str(tmp_path / "nowhere")]) == EXIT_USAGE
    binding = json.loads((root / "run.json").read_text())
    binding["worker"]["config"] = {}
    (root / "run.json").write_text(json.dumps(binding))
    capsys.readouterr()
    assert main(["resume", str(root)]) == EXIT_OK
    output = capsys.readouterr().out
    assert "nomination   no candidate (cancelled; does not improve on the baseline)" in output
    assert "charged      -" in output, "a cancelled campaign starts no new work"


def test_resume_and_inspect_need_a_campaign_directory(tmp_path, capsys):
    assert main(["resume", str(tmp_path)]) == EXIT_INVALID
    assert main(["inspect", str(tmp_path)]) == EXIT_INVALID
    assert capsys.readouterr().err.count("does not exist") == 2


def test_conformance_command(tmp_path, capsys):
    from support.harness import FAULT, GRID

    assert main(["conformance", "--", sys.executable, str(GRID)]) == EXIT_OK
    assert capsys.readouterr().out.count("pass  ") == 7
    (tmp_path / "s.json").write_text("[]")
    argv = ["conformance", "--format", "json", "--"]
    status = main([*argv, sys.executable, str(FAULT), "--script", str(tmp_path / "s.json")])
    assert status == EXIT_INVALID
    report = json.loads(capsys.readouterr().out)
    assert [check["name"] for check in report if not check["passed"]] == [
        "refuses an unknown protocol version"
    ]
    assert main(["conformance"]) == EXIT_USAGE


def test_only_commands_that_take_a_policy_accept_one(capsys):
    with pytest.raises(SystemExit) as caught:
        main(["schemas", "--", "python3", "x.py"])
    assert caught.value.code == EXIT_USAGE
    assert "takes no policy command" in capsys.readouterr().err
