# SPDX-License-Identifier: Apache-2.0
"""The manifest's platform is held to what SiPath resolved, before anything is run on it.

A worker is pointed at a design, and the design names its PDK. Nothing in a
job says which platform the manifest froze. These tests hold the worker's
probe to the profile: the PDK, its release, the decks and the files of each
library and of the extraction rules; and they hold the commands to refusing
before a campaign or a calibration directory exists, and a resumed campaign
before any event is written.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

from pilot.cli.campaign import EXIT_PREFLIGHT, EXIT_STOPPED
from pilot.cli.main import main
from pilot.controller.engine import EngineError
from pilot.controller.store import CampaignStore
from pilot.workers.base import SettingsError, WorkerError
from pilot.workers.sipath import SiPathWorker
from pilot.workers.sipath.binding import files_digest, platform_problems
from support.harness import GRID
from support.sipath import (
    DECKS,
    LIBRARY,
    LIBRARY_FILES,
    PDK,
    PLATFORM_FILES,
    RULES_FILES,
    Fake,
    declared,
    manifest,
    pdk_digest,
    platform_of,
)
from test_sipath_worker import SiPathCampaign

OTHER = "ihp-sg13g2"
REFUSED = "the platform SiPath resolves is not the manifest's: "


@pytest.fixture
def fake(tmp_path):
    return Fake(tmp_path / "fake")


def refusal(tmp_path: Path, fake: Fake, record: dict, **settings) -> str:
    """What the worker's probe says of a manifest it does not admit."""
    worker = SiPathWorker(tmp_path / "w", record, fake.settings(**settings))
    with pytest.raises(WorkerError) as refused:
        worker.environment()
    assert not refused.value.transient, "the same call cannot succeed later"
    text = str(refused.value)
    assert text.startswith(REFUSED), text
    return text.removeprefix(REFUSED)


def quiet(text: str, fake: Fake, record: dict) -> None:
    """A refusal names the member and repeats nothing that was supplied."""
    supplied = [str(fake.pdk_root), "sha256:", record["platform"]["pdk"]["revision"]]
    supplied += [record["platform"]["pdk"]["name"], OTHER, *LIBRARY_FILES, *RULES_FILES]
    assert not [value for value in supplied if value in text], text


# -- the worker's probe ----------------------------------------------------------------


def test_the_platform_the_manifest_freezes_is_admitted(tmp_path, fake):
    worker = SiPathWorker(tmp_path / "w", manifest(), fake.settings())
    assert worker.environment()["runtimes"]["pdk"] == f"{PDK}@release-1"


@pytest.mark.parametrize(("frozen", "installed"), [(PDK, OTHER), (OTHER, PDK)])
def test_a_fixture_of_another_platform_is_refused_in_both_directions(
    tmp_path, fake, frozen, installed
):
    fake.tree(OTHER)
    fake.set(pdk=installed)
    record = manifest(**platform_of(frozen))
    text = refusal(tmp_path, fake, record)
    assert text == "/platform/pdk/name is not the PDK SiPath resolves the design for"
    quiet(text, fake, record)
    # And nothing was started on it.
    assert [call["arguments"]["step"] for call in fake.calls("run_step")] == ["synth"]
    assert fake.job_runs() == []


def test_a_platform_of_the_other_name_with_the_right_tree_is_admitted(tmp_path, fake):
    fake.tree(OTHER)
    fake.set(pdk=OTHER)
    SiPathWorker(tmp_path / "w", manifest(**platform_of(OTHER)), fake.settings()).environment()


def test_another_release_of_the_pdk_is_refused(tmp_path, fake):
    fake.set(releases={PDK: "release-2"})
    record = manifest()
    text = refusal(tmp_path, fake, record)
    assert text == "/platform/pdk/revision does not name the PDK release SiPath states"
    quiet(text, fake, record)


@pytest.mark.parametrize("deck", sorted(DECKS))
def test_a_changed_deck_is_refused(tmp_path, fake, deck):
    (fake.pdk_root / PDK / DECKS[deck]).write_text("another deck\n")
    record = manifest()
    text = refusal(tmp_path, fake, record)
    assert (
        text == f"/platform/decks/{deck} is not the content of the file the run read as that deck"
    )
    quiet(text, fake, record)


# E14: a digest found among the files a run read does not say which check's deck it is.
def test_deck_digests_exchanged_between_two_checks_are_refused(tmp_path, fake):
    record = manifest()
    decks = record["platform"]["decks"]
    assert decks["drc"] != decks["lvs"]
    decks["drc"], decks["lvs"] = decks["lvs"], decks["drc"]
    text = refusal(tmp_path, fake, record)
    assert text.split("; ") == [
        "/platform/decks/drc is not the content of the file the run read as that deck",
        "/platform/decks/lvs is not the content of the file the run read as that deck",
    ]
    quiet(text, fake, record)


def test_one_file_may_be_the_deck_of_two_checks(tmp_path, fake):
    shared = pdk_digest(PDK, DECKS["drc"])
    record = manifest(**{"platform/decks": {"drc": shared, "lvs": shared}})
    named = {**PLATFORM_FILES, "decks": {"drc": DECKS["drc"], "lvs": DECKS["drc"]}}
    worker = SiPathWorker(tmp_path / "w", record, fake.settings(platform_files=named))
    assert worker.environment()["runtimes"]["pdk"] == f"{PDK}@release-1"
    # Named as two files, the same profile is the digest of the wrong one for LVS.
    text = refusal(tmp_path / "other", fake, record)
    assert text == "/platform/decks/lvs is not the content of the file the run read as that deck"


@pytest.mark.parametrize("named", [{}, {"drc": DECKS["drc"]}, {"lvs": "libs.tech/lvs/none.lvs"}])
def test_a_deck_with_no_file_to_hold_it_to_is_refused(tmp_path, fake, named):
    record = manifest()
    text = refusal(tmp_path, fake, record, platform_files={**PLATFORM_FILES, "decks": named})
    assert "/platform/decks/lvs cannot be held to the run" in text
    assert ("/platform/decks/drc" in text) == ("drc" not in named)
    quiet(text, fake, record)


def test_a_changed_library_file_is_refused(tmp_path, fake):
    (fake.pdk_root / PDK / LIBRARY_FILES[1]).write_text("another view\n")
    record = manifest()
    text = refusal(tmp_path, fake, record)
    assert text == (
        "/platform/libraries/0/digest is not the digest of the installed files that "
        "'platform_files' names for it"
    )
    quiet(text, fake, record)


def test_changed_extraction_rules_are_refused(tmp_path, fake):
    (fake.pdk_root / PDK / RULES_FILES[0]).write_text("other rules\n")
    text = refusal(tmp_path, fake, manifest())
    assert text.startswith("/platform/extraction/rules is not the digest of the installed files")


def test_a_profile_that_states_another_digest_is_refused(tmp_path, fake):
    other = platform_of(OTHER)  # the digests of another tree under this PDK's name
    record = manifest(
        **{
            "platform/libraries": other["platform/libraries"],
            "platform/extraction": other["platform/extraction"],
            "platform/decks": other["platform/decks"],
        }
    )
    text = refusal(tmp_path, fake, record)
    assert text.split("; ") == [
        "/platform/decks/drc is not the content of the file the run read as that deck",
        "/platform/decks/lvs is not the content of the file the run read as that deck",
        "/platform/extraction/rules is not the digest of the installed files that "
        "'platform_files' names for it",
        "/platform/libraries/0/digest is not the digest of the installed files that "
        "'platform_files' names for it",
    ]


@pytest.mark.parametrize(
    ("named", "member", "words"),
    [
        ({}, "extraction/rules", "names no files for it"),
        ({"rules": RULES_FILES}, "libraries/0/digest", "names no files for it"),
        (
            {"rules": RULES_FILES, "libraries": {"another": LIBRARY_FILES}},
            "libraries/0/digest",
            "names no files for it",
        ),
        (
            {"rules": RULES_FILES, "libraries": {LIBRARY: ["libs.ref/none.lib"]}},
            "libraries/0/digest",
            "file 0 that 'platform_files' names for it cannot be read in the installed PDK",
        ),
        (
            {"rules": ["rules"], "libraries": PLATFORM_FILES["libraries"]},
            "extraction/rules",
            "file 0 that 'platform_files' names for it cannot be read in the installed PDK",
        ),
    ],
)
def test_a_set_digest_with_no_files_to_hold_it_to_is_refused(tmp_path, fake, named, member, words):
    record = manifest()
    text = refusal(tmp_path, fake, record, platform_files=named)
    assert f"/platform/{member} cannot be held to the run" in text and words in text
    quiet(text, fake, record)


@pytest.mark.parametrize(
    "named",
    [
        [],
        {"rules": "libs.tech/rcx/patterns.rules"},
        {"rules": ["/etc/passwd"]},
        {"rules": ["../outside"]},
        {"rules": ["a/../b"]},
        {"rules": [""]},
        {"libraries": {LIBRARY: "file"}},
        {"libraries": [LIBRARY_FILES]},
        {"decks": ["x"]},
        {"decks": {"drc": "/etc/passwd"}},
        {"decks": {"drc": ["a.drc"]}},
        {"other": {}},
    ],
)
def test_platform_files_are_names_below_the_tree(tmp_path, fake, named):
    with pytest.raises(SettingsError, match="'platform_files' must be an object") as refused:
        SiPathWorker(tmp_path / "w", manifest(), fake.settings(platform_files=named))
    assert "/etc/passwd" not in str(refused.value) and "outside" not in str(refused.value)


# -- the comparison itself ---------------------------------------------------------------


def graph_of(files: dict[str, str], **release) -> dict:
    """A run's record: the PDK, its release and the files it read, by leading digits."""
    return {
        "pdk": PDK,
        "provenance": {"pdk_release": {"version": "release-1", "match": True, **release}},
        "inputs": {"files": {path: name.partition(":")[2][:16] for path, name in files.items()}},
    }


def tree_files(root: str = "/pdk/sky130A") -> dict[str, str]:
    names = (*LIBRARY_FILES, *RULES_FILES, *DECKS.values())
    return {f"{root}/{name}": pdk_digest(PDK, name) for name in names}


def test_a_file_exchanged_after_sipath_read_it_is_found():
    files = tree_files()
    profile = manifest()["platform"]
    assert platform_problems(profile, graph_of(files), PLATFORM_FILES, files.__getitem__) == []

    exchanged = dict(files)
    exchanged[f"/pdk/sky130A/{LIBRARY_FILES[0]}"] = "sha256:" + "5" * 64
    problems = platform_problems(profile, graph_of(files), PLATFORM_FILES, exchanged.__getitem__)
    assert problems == [
        "/platform/libraries/0/digest cannot be held to the run: file 0 that 'platform_files' "
        "names for it was changed after SiPath read it"
    ]


def test_a_named_file_the_run_did_not_read_is_hashed_in_the_tree_sipath_states():
    files = tree_files()
    extra = "libs.ref/cells/cells.min.lef"  # a view of a corner the flow does not use
    named = {**PLATFORM_FILES, "libraries": {LIBRARY: [*LIBRARY_FILES, extra]}}
    on_disk = {**files, f"/pdk/sky130A/{extra}": "sha256:" + "7" * 64}
    stated = files_digest(
        {**{name: pdk_digest(PDK, name) for name in LIBRARY_FILES}, extra: "sha256:" + "7" * 64}
    )
    profile = manifest()["platform"]
    profile["libraries"][0]["digest"] = stated

    def read(path: str) -> str:
        if path not in on_disk:
            raise FileNotFoundError(path)
        return on_disk[path]

    graph = graph_of(files, tree="/pdk/sky130A")
    assert platform_problems(profile, graph, named, read) == []
    # Without a tree SiPath states, there is nowhere to read it.
    assert platform_problems(profile, graph_of(files), named, read) == [
        "/platform/libraries/0/digest cannot be held to the run: file 2 that 'platform_files' "
        "names for it is not a file the run read"
    ]
    # A set none of whose files the run read says nothing about the run.
    only = {**PLATFORM_FILES, "libraries": {LIBRARY: [extra]}}
    assert platform_problems(profile, graph, only, read) == [
        "/platform/libraries/0/digest cannot be held to the run: 'platform_files' names no "
        "file for it that the run read"
    ]


def test_a_name_that_is_two_files_of_the_run_is_refused():
    files = {**tree_files(), **tree_files("/elsewhere/sky130A")}
    problems = platform_problems(
        manifest()["platform"], graph_of(files), PLATFORM_FILES, files.__getitem__
    )
    assert problems[:3] == [
        "/platform/decks/drc cannot be held to the run: the file 'platform_files' names for "
        "it is more than one file the run read",
        "/platform/decks/lvs cannot be held to the run: the file 'platform_files' names for "
        "it is more than one file the run read",
        "/platform/extraction/rules cannot be held to the run: file 0 that 'platform_files' "
        "names for it is more than one file the run read",
    ]


def test_a_run_that_records_no_inputs_binds_nothing():
    graph = graph_of({})
    assert platform_problems(manifest()["platform"], graph, PLATFORM_FILES) == [
        "/platform cannot be held to the run: SiPath recorded no input files for it"
    ]
    graph["provenance"] = {}
    assert platform_problems(manifest()["platform"], graph, PLATFORM_FILES)[0] == (
        "/platform/pdk/revision does not name the PDK release SiPath states"
    )


# -- the commands ---------------------------------------------------------------------------


def files(tmp_path: Path, fake: Fake, **changes) -> dict:
    """A declared manifest and the worker's settings, as the commands read them."""
    record = manifest(**changes)
    record["task"]["tolerance_report"] = None
    record = declared(record, fake, tmp_path)
    (tmp_path / "campaign.json").write_text(json.dumps(record))
    (tmp_path / "worker.json").write_text(json.dumps(fake.settings()))
    return record


def run_command(tmp_path: Path) -> list[str]:
    policy = [sys.executable, str(GRID), "--points", "2", "--name", "grid", "--build", "0.1.0"]
    worker = ["--worker", "sipath", "--worker-config", str(tmp_path / "worker.json")]
    argv = ["run", str(tmp_path / "campaign.json"), "--dir", str(tmp_path / "campaign")]
    return [*argv, *worker, "--poll-interval", "0.02", "--", *policy]


def calibrate_command(tmp_path: Path) -> list[str]:
    worker = ["--worker", "sipath", "--worker-config", str(tmp_path / "worker.json")]
    argv = ["calibrate", str(tmp_path / "campaign.json"), "--dir", str(tmp_path / "cal")]
    return [*argv, *worker, "--repeats", "2", "--poll-interval", "0.02"]


def other_platform(fake: Fake) -> None:
    fake.tree(OTHER)
    fake.set(pdk=OTHER)


def changed_deck(fake: Fake) -> None:
    (fake.pdk_root / PDK / DECKS["lvs"]).write_text("another deck\n")


def changed_library(fake: Fake) -> None:
    (fake.pdk_root / PDK / LIBRARY_FILES[0]).write_text("another view\n")


CHANGES = {
    "another platform": (other_platform, "/platform/pdk/name"),
    "a changed deck": (changed_deck, "/platform/decks/lvs"),
    "a changed library": (changed_library, "/platform/libraries/0/digest"),
}


@pytest.mark.parametrize("change", sorted(CHANGES))
def test_run_refuses_before_a_campaign_directory_exists(tmp_path, fake, capsys, change):
    files(tmp_path, fake)
    alter, member = CHANGES[change]
    alter(fake)
    assert main(run_command(tmp_path)) == EXIT_PREFLIGHT
    err = capsys.readouterr().err
    assert "refused: the worker cannot run this campaign" in err and REFUSED in err
    assert member in err and "Nothing was created" in err
    assert not (tmp_path / "campaign").exists() and fake.job_runs() == []


@pytest.mark.parametrize("change", sorted(CHANGES))
def test_calibrate_refuses_before_its_directory_exists(tmp_path, fake, capsys, change):
    files(tmp_path, fake)
    alter, member = CHANGES[change]
    alter(fake)
    assert main(calibrate_command(tmp_path)) == EXIT_PREFLIGHT
    err = capsys.readouterr().err
    assert "refused: the worker cannot run this manifest" in err and member in err
    assert not (tmp_path / "cal").exists() and fake.job_runs() == []


def test_run_refuses_deck_digests_exchanged_in_the_manifest(tmp_path, fake, capsys):
    record = files(tmp_path, fake)
    decks = record["platform"]["decks"]
    assert decks["drc"] != decks["lvs"]
    decks["drc"], decks["lvs"] = decks["lvs"], decks["drc"]
    (tmp_path / "campaign.json").write_text(json.dumps(record))
    assert main(run_command(tmp_path)) == EXIT_PREFLIGHT
    err = capsys.readouterr().err
    assert REFUSED in err and "/platform/decks/drc" in err and "/platform/decks/lvs" in err
    assert "Nothing was created" in err
    assert not (tmp_path / "campaign").exists() and fake.job_runs() == []


def test_run_refuses_a_toolchain_the_manifest_does_not_declare(tmp_path, fake, capsys):
    files(tmp_path, fake)
    # Another tool image, another build of SiPath and another release of the PDK
    # than the ones the manifest declares. The profile still names that release.
    fake.set(
        provenance={
            "id": "sha256:" + "cd" * 32,
            "sipath": {"version": "0.0.1", "code_digest": "other"},
        }
    )
    assert main(run_command(tmp_path)) == EXIT_PREFLIGHT
    err = capsys.readouterr().err
    assert "the worker's environment is not the one the manifest declares" in err
    assert "/images/0/digest" in err and "/runtimes/sipath" in err
    assert "cd" * 32 not in err and "0.0.1" not in err
    assert not (tmp_path / "campaign").exists() and fake.job_runs() == []


def test_run_admits_the_platform_and_the_toolchain_it_declares(tmp_path, fake, capsys):
    files(tmp_path, fake)
    assert main(run_command(tmp_path)) == 0, capsys.readouterr().err
    assert (tmp_path / "campaign").is_dir() and fake.job_runs()


@pytest.mark.parametrize("change", sorted(CHANGES))
def test_resume_refuses_before_any_event_is_written(tmp_path, fake, capsys, change):
    record = manifest()
    campaign = SiPathCampaign(tmp_path, fake, record)  # frozen, and nothing run yet
    store = campaign.store()
    before = store.events()
    store.close()
    alter, member = CHANGES[change]
    alter(fake)

    with pytest.raises(EngineError, match="the worker cannot report its environment") as refused:
        campaign.run()
    assert REFUSED in str(refused.value) and member in str(refused.value)
    store = CampaignStore.open(tmp_path / "campaign")
    assert store.events() == before and fake.job_runs() == []
    store.close()


def test_the_resume_command_stops_before_any_event(tmp_path, fake, capsys):
    files(tmp_path, fake)
    assert main(run_command(tmp_path)) == 0
    store = CampaignStore.open(tmp_path / "campaign")
    closed = store.events()
    store.close()
    # A finished campaign asks nothing of its worker. One that was cut off does.
    cut = tmp_path / "cut"
    record = json.loads((tmp_path / "campaign.json").read_text())
    campaign = SiPathCampaign(cut, fake, record)
    binding = json.loads((tmp_path / "campaign" / "run.json").read_text())
    (cut / "campaign" / "run.json").write_text(json.dumps(binding))
    store = campaign.store()
    before = store.events()
    store.close()
    assert len(before) < len(closed)
    changed_deck(fake)
    capsys.readouterr()
    assert main(["resume", str(cut / "campaign")]) == EXIT_STOPPED
    err = capsys.readouterr().err
    assert REFUSED in err and "/platform/decks/lvs" in err
    store = CampaignStore.open(cut / "campaign")
    assert store.events() == before
    store.close()
