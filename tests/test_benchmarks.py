# SPDX-License-Identifier: Apache-2.0
"""The builders of the fixtures' manifests, against a pretend installation.

Two things are held here. The SKY130 builder makes, byte for byte, the
manifests it made before it shared its code with the IHP builder: the runs
recorded under ``benchmarks/evidence`` cite those manifests. And the IHP
builder makes a valid manifest whose one baseline job the worker can run and
the controller can grade.
"""

from __future__ import annotations

import copy
import hashlib
import importlib
import json
import sys
from pathlib import Path

import pytest

from conftest import ROOT
from pilot.canonical import digest
from pilot.contracts import check_record
from pilot.controller.grade import cost
from pilot.workers.base import report_problem
from pilot.workers.sipath import SiPathWorker
from support import installation
from support.sipath import Fake, finish, spec

sys.path.insert(0, str(ROOT / "benchmarks"))
ihp, manifests, sky130 = (importlib.import_module(name) for name in ("ihp", "manifests", "sky130"))

# The manifests ``benchmarks/sky130.py`` of PR A3 (commit cf81e1c) made from
# the pretend installation, before the builder was shared: the digest of each
# record and the sha256 of the file it wrote.
BEFORE = {
    "gcd8": (
        "sha256:1614aafadc7ebb8eb0babe2809b11cbefe1ab23865319a4809006e5979ac9638",
        "7e0271fccc85b314cbb7d1aa47e61c79d8c217867bbeb959b490ff5b6383b4da",
    ),
    "gcd8_power": (
        "sha256:01ce45444310bb4fcbe7beae16c89382405b288eaf75e7a39022199b5e10ffd7",
        "c65b683da012e5380481ea34ddc3cc75c46c62645d327f7fb36be898bf82fe57",
    ),
}
TOLERANCE = {"gcd8": 0.0, "gcd8_power": 0.03125}
THREADS = 2


@pytest.fixture
def installed(tmp_path, monkeypatch):
    """Both PDK trees, the package, the stand-in and an interpreter that runs it."""
    # The scorer's revision is this package's version. The recorded digests are of 0.1.0a3.
    monkeypatch.setattr(manifests, "__version__", "0.1.0a3")
    pdk_root = installation.ihp_tree(installation.sky130_tree(tmp_path / "pdk"))
    package = installation.package(tmp_path / "site")
    fake = Fake(tmp_path / "fake")
    python = installation.interpreter(tmp_path / "site", fake)
    return {"pdk_root": pdk_root, "package": package, "fake": fake, "python": python}


def sky130_record(installed, key: str, name: str | None = None) -> dict:
    """What the builder's functions make of a SKY130 fixture, before the environment is read."""
    package, fixture = installed["package"], sky130.FIXTURES[key]
    sources = {kind: package / path for kind, path in fixture["sources"].items()}
    if fixture["design"] is None:
        sources.update({kind: package / "power" / path for kind, path in fixture["beside"].items()})
    profile = manifests.platform(sky130.PLATFORM, installed["pdk_root"], package, installation.LOCK)
    name = name or f"sky130-{key.replace('_', '-')}"
    return manifests.manifest(name, fixture, sources, profile, TOLERANCE[key])


def build(module, installed, tmp_path: Path, fixture: str, *options: str):
    """Run a builder's command; its status, its manifest and its worker settings."""
    out = tmp_path / "out" / fixture
    argv = [fixture, "--sipath-python", str(installed["python"]), "--threads", str(THREADS)]
    argv += ["--pdk-root", str(installed["pdk_root"]), "--out", str(out), *options]
    prefix = "sky130" if module is sky130 else "ihp"
    status = manifests.main(module.PLATFORM, module.FIXTURES, prefix, module.__doc__, argv)
    if status:
        return status, None, None
    read = [json.loads((out / file).read_text()) for file in ("campaign.json", "worker.json")]
    return status, read[0], read[1]


# -- SKY130: what it made before -------------------------------------------------


@pytest.mark.parametrize("key", sorted(BEFORE))
def test_the_sky130_manifests_are_byte_for_byte_what_they_were(installed, key):
    record = sky130_record(installed, key)
    text = json.dumps(record, indent=2) + "\n"
    assert (digest(record), hashlib.sha256(text.encode()).hexdigest()) == BEFORE[key]


@pytest.mark.parametrize("key", sorted(BEFORE))
def test_the_sky130_command_writes_that_manifest_with_the_environment_it_read(
    installed, tmp_path, key
):
    design = installed["package"] / "power" / "gcd8.yaml"
    options = []
    if key == "gcd8_power":
        options = ["--design-file", str(design)]
        installed["fake"].set(**installation.POWER_SCENARIO)
    status, record, settings = build(sky130, installed, tmp_path, key, *options)
    assert status == 0 and check_record(record, "pilot.campaign/v1") == []
    expected = sky130_record(installed, key)
    expected["measurement"]["objective"]["tolerance"] = 0.0
    assert record["execution"]["recorded"] == "declared"
    assert record["execution"]["threads_per_trial"] == THREADS
    assert {**record, "execution": expected["execution"]} == expected
    assert list(record) == list(expected), "the members are written in the same order"
    assert settings["design"] == ("gcd8" if key == "gcd8" else str(design))
    assert settings["server"] == [str(installed["python"]), "-m", "sipath", "mcp"]
    assert ("workload" in settings) == (key == "gcd8_power")


@pytest.mark.parametrize(("folder", "key"), [("gcd8", "gcd8"), ("gcd8-power", "gcd8_power")])
def test_the_builder_still_makes_the_manifests_the_recorded_runs_cite(installed, folder, key):
    """All that differs from a recorded manifest is what was read from that installation."""
    recorded = json.loads((ROOT / "benchmarks" / "evidence" / folder / "campaign.json").read_text())
    assert recorded["measurement"]["scorer"]["revision"] == "0.1.0a3"
    record = sky130_record(installed, key, recorded["campaign"])
    read = [
        ("execution",),
        ("platform", "version"),
        ("platform", "pdk", "revision"),
        ("platform", "libraries", 0, "digest"),
        ("platform", "extraction", "rules"),
        ("platform", "decks"),
        ("task", "source", "digest"),
        ("task", "constraints", "implementation_sdc"),
        ("task", "workloads", "visible", "digest"),
        ("task", "tolerance_report"),
        ("measurement", "objective", "tolerance"),
    ]
    for path in read:
        ours, theirs = record, recorded
        for member in path[:-1]:
            ours, theirs = ours[member], theirs[member]
        ours[path[-1]] = copy.deepcopy(theirs[path[-1]])
    assert digest(record) == digest(recorded)
    assert json.dumps(record, indent=1) == json.dumps(recorded, indent=1)


def test_a_tree_of_another_release_is_refused(installed, tmp_path):
    (installed["pdk_root"] / "sky130A" / "SOURCES").write_text("open_pdks " + "f" * 40 + "\n")
    with pytest.raises(SystemExit, match="is not the open_pdks release SiPath locks"):
        build(sky130, installed, tmp_path, "gcd8")
    other = installation.ihp_tree(tmp_path / "other", release="f" * 40)
    with pytest.raises(SystemExit, match="is not the IHP-Open-PDK release SiPath locks"):
        manifests.platform(ihp.PLATFORM, other, installed["package"], installation.LOCK)
    with pytest.raises(SystemExit, match="is not the IHP-Open-PDK release SiPath locks"):
        manifests.platform(ihp.PLATFORM, installed["pdk_root"], installed["package"], {})


def test_the_power_fixture_needs_its_design_file_and_the_ihp_fixture_takes_none(
    installed, tmp_path, capsys
):
    with pytest.raises(SystemExit):
        build(sky130, installed, tmp_path, "gcd8_power")
    assert "gcd8_power needs --design-file" in capsys.readouterr().err
    with pytest.raises(SystemExit):
        build(ihp, installed, tmp_path, "add8", "--design-file", str(tmp_path / "d.yaml"))
    assert "add8 is built from SiPath's example" in capsys.readouterr().err


# -- IHP -----------------------------------------------------------------------


@pytest.fixture
def add8(installed, tmp_path):
    installed["fake"].set(**installation.IHP_SCENARIO)
    status, record, settings = build(ihp, installed, tmp_path, "add8")
    assert status == 0
    return record, settings


def test_the_ihp_manifest_states_the_platform_as_installed(installed, add8):
    record, settings = add8
    assert check_record(record, "pilot.campaign/v1") == []
    assert record["campaign"] == "ihp-add8" and record["task"]["task"] == "ihp-add8-place"
    platform = record["platform"]
    assert platform["id"] == record["task"]["platform"] == "ihp-sg13g2-stdcell"
    assert platform["version"] == installation.IHP_RELEASE[:12]
    assert platform["pdk"] == {
        "name": "ihp-sg13g2",
        "revision": f"IHP-Open-PDK {installation.IHP_RELEASE}",
    }
    assert platform["corners"] == [
        {"name": "tt_nom", "process": "tt", "voltage_v": 1.2, "temperature_c": 25, "rc": "nom"},
        {"name": "ss_nom", "process": "ss", "voltage_v": 1.08, "temperature_c": 125, "rc": "nom"},
        {"name": "ff_nom", "process": "ff", "voltage_v": 1.32, "temperature_c": -40, "rc": "nom"},
    ]
    tree = installed["pdk_root"] / "ihp-sg13g2"
    assert platform["decks"] == {
        "drc": manifests.sha256_file(tree / "libs.tech/klayout/tech/drc/ihp-sg13g2.drc"),
        "lvs": manifests.sha256_file(tree / "libs.tech/klayout/tech/lvs/sg13g2.lvs"),
    }
    assert [library["name"] for library in platform["libraries"]] == ["sg13g2_stdcell"]
    assert settings == {
        "server": [str(installed["python"]), "-m", "sipath", "mcp"],
        "design": "ihp_add8",
        "threads": THREADS,
        "mode": "func",
        # The files the profile's set digests are of, for the worker's probe to hold.
        "platform_files": {
            "libraries": {"sg13g2_stdcell": ihp.PLATFORM["libraries"]},
            "rules": ihp.PLATFORM["rules"],
            "decks": {name: path for name, (_, path) in ihp.PLATFORM["decks"].items()},
        },
        "env": {"PDK_ROOT": str(installed["pdk_root"])},
    }
    assert record["execution"]["runtimes"]["pdk"] == f"ihp-sg13g2@{installation.IHP_RELEASE}"


def test_the_ihp_task_ranks_area_and_wirelength_and_requires_no_equivalence(installed, add8):
    record, _ = add8
    task, measurement = record["task"], record["measurement"]
    source = installed["package"] / "examples" / "inputs"
    assert task["source"] == {
        "id": "ihp_add8",
        "digest": manifests.sha256_file(source / "ihp_add8.v"),
        "top": "ihp_add8",
    }
    assert task["constraints"]["implementation_sdc"] == manifests.sha256_file(
        source / "ihp_add8.sdc"
    )
    assert "reset" not in task["constraints"], "the adder has no reset"
    assert task["workloads"]["visible"]["id"] == "none"
    required = [check["name"] for check in task["checks"] if check["required"]]
    assert required == [
        "flow",
        "applied",
        "drc",
        "density",
        "lvs",
        "antenna",
        "setup",
        "hold",
        "drv",
    ]
    assert "equivalence" not in {check["name"] for check in task["checks"]}
    assert measurement["objective"] == {
        "costs": [
            {"metric": "cell_area", "unit": "um^2"},
            {"metric": "wirelength_hpwl", "unit": "um"},
        ],
        "tolerance": 0.0,
    }
    ranked = {entry["metric"] for entry in measurement["objective"]["costs"]}
    assert ranked <= set(measurement["resolution"])
    assert not ranked & {"effective_period", "energy_per_cycle"}
    assert task["tolerance_report"] is None, "not calibrated: its results cannot be ranked yet"


def test_the_baseline_of_the_ihp_fixture_runs_and_is_measured(installed, add8, tmp_path):
    record, settings = add8
    fast = {"poll_seconds": 0.02}
    worker = SiPathWorker(tmp_path / "worker", record, {**settings, **fast})
    assert {**worker.environment(), "recorded": "declared"} == record["execution"]
    done = finish(worker, worker.submit("lease-base", spec(record)).job)
    assert done.state == "succeeded"
    report = done.report
    assert report_problem(report) is None and report["promoted"] is True
    stated = {check["name"]: check["status"] for check in report["checks"]}
    for check in record["task"]["checks"]:
        if check["required"]:
            assert stated[check["name"]] == "pass", check["name"]
    assert "equivalence" not in stated
    # Every step of the flow ran, and none of them is a synthesis.
    ran = [call["arguments"]["step"] for call in installed["fake"].calls("run_step")]
    assert ran[-len(installation.IHP_FLOW) :] == installation.IHP_FLOW
    names = {measurement["name"] for measurement in report["measurements"]}
    assert not names & {"effective_period", "clock_period"}, "no period without a synthesis"
    corners = {m["corner"] for m in report["measurements"] if m["name"] == "setup_slack"}
    assert corners == {"tt_nom", "ss_nom", "ff_nom"}
    costs = [cost(report, wanted) for wanted in record["measurement"]["objective"]["costs"]]
    assert all(value is not None and value > 0 for value in costs), costs
