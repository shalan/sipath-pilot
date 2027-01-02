# SPDX-License-Identifier: Apache-2.0
"""The SiPath worker, against a stand-in MCP server that runs no tool."""

from __future__ import annotations

import json
import os
import signal
import subprocess
import sys
from pathlib import Path

import pytest

from pilot.contracts import check_record
from pilot.controller.clock import SystemClock
from pilot.workers.base import LeaseConflict, WorkerError, report_problem
from pilot.workers.sipath import SettingsError, SiPathWorker, jobs
from support.fake_sipath import FLOW as FAKE_FLOW
from support.harness import Campaign, grid
from support.sipath import THREADS, Fake, declared, finish, manifest, spec, wait_for


@pytest.fixture
def fake(tmp_path):
    return Fake(tmp_path / "fake")


@pytest.fixture
def record():
    return manifest()


def worker(tmp_path: Path, record, fake: Fake, **settings) -> SiPathWorker:
    return SiPathWorker(tmp_path / "worker", record, fake.settings(**settings))


def state_of(tmp_path: Path, lease: str) -> dict:
    return json.loads((tmp_path / "worker" / "jobs" / lease / "state.json").read_text())


def alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    return True


# -- settings ----------------------------------------------------------------


@pytest.mark.parametrize(
    "change",
    [
        {"server": "python"},
        {"server": []},
        {"server": ["/no/such/program"]},
        {"design": ""},
        {"design": "/no/such/design.yaml"},
        {"threads": 0},
        {"threads": True},
        {"seed_parameters": ["seed"]},
        {"env": {"A": 1}},
        {"min_activity_coverage": 0},
        {"timeouts": {"other": 1}},
        {"mode": "not an id"},
        {"surprise": 1},
    ],
)
def test_settings_that_cannot_be_used_are_refused(tmp_path, record, fake, change):
    with pytest.raises(SettingsError):
        worker(tmp_path, record, fake, **change)


def test_the_server_gets_a_stated_environment_and_not_the_callers(
    tmp_path, record, fake, monkeypatch
):
    monkeypatch.setenv("SIPATH_THREADS", "99")
    monkeypatch.setenv("SIPATH_OPENROAD_IMAGE", "something-else")
    env = worker(tmp_path, record, fake).settings["env"]
    assert env["SIPATH_THREADS"] == str(THREADS)
    assert "SIPATH_OPENROAD_IMAGE" not in env
    assert env["SIPATH_RUNTIME"] == "docker"


# -- the environment ----------------------------------------------------------


def test_the_environment_is_what_the_server_recorded(tmp_path, record, fake):
    found = worker(tmp_path, record, fake).environment()
    assert check_record(found, "pilot.execution/v1") == []
    assert found["recorded"] == "effective"
    assert found["threads_per_trial"] == THREADS
    assert found["threads_per_tool"] == {"openroad": THREADS}
    assert found["images"] == [{"name": "sipath-tools", "digest": "sha256:" + "ab" * 32}]
    assert found["container_arch"] == "arm64"
    assert found["runtimes"]["sipath"] == "0.0.0+fake"
    assert found["runtimes"]["pdk"] == "sky130A@release-1"
    # The probe ran the first step of the flow and nothing else, in a throwaway directory.
    assert [c["arguments"]["step"] for c in fake.calls("run_step")] == ["synth"]
    assert list((tmp_path / "worker" / "preflight").iterdir()) == []


@pytest.mark.parametrize(
    ("scenario", "settings", "words"),
    [
        ({"omit_tools": ["cancel_job"]}, {}, "lacks the tools"),
        ({}, {"design": "unlisted"}, "lists no design"),
        ({}, {"through": "nowhere"}, "no step of the name that 'through' gives"),
        ({"provenance": {"kind": "native"}}, {}, "Docker runtime"),
        ({"provenance": {"threads": 7}}, {}, "thread count"),
        ({"provenance": {"pdk_release": {"version": "x", "match": False}}}, {}, "PDK"),
        ({"job_error": {"synth": "boom"}}, {}, "probe step ended"),
        ({"flow": []}, {}, "no flow"),
    ],
)
def test_preflight_refuses_what_cannot_run(tmp_path, record, fake, scenario, settings, words):
    fake.set(**scenario)
    with pytest.raises(WorkerError, match=words) as caught:
        worker(tmp_path, record, fake, **settings).environment()
    assert caught.value.transient is False


@pytest.mark.parametrize(
    ("knob", "words"),
    [
        ({"name": "density", "type": "number", "min": 0.1, "max": 0.2}, "<step>.<parameter>"),
        ({"name": "route.effort", "type": "boolean"}, "no step 'route'"),
        ({"name": "place.unknown", "type": "boolean"}, "no parameter 'unknown'"),
        ({"name": "place.density", "type": "number", "min": 0.01, "max": 0.9}, "below SiPath"),
        ({"name": "place.density", "type": "number", "min": 0.3, "max": 1.5}, "above SiPath"),
        ({"name": "place.density", "type": "boolean"}, "boolean"),
        ({"name": "place.seed", "type": "number", "min": 0, "max": 1}, "declares number"),
        ({"name": "place.strategy", "type": "choice", "values": ["area", "power"]}, "accept"),
    ],
)
def test_preflight_refuses_a_knob_sipath_cannot_carry(tmp_path, fake, knob, words):
    record = manifest(**{"platform/knobs": [knob]})
    record["task"]["allowed_edits"]["knobs"] = []
    with pytest.raises(WorkerError, match=words):
        worker(tmp_path, record, fake).environment()


def test_a_server_that_cannot_start_is_a_transient_fault(tmp_path, record, fake):
    settings = fake.settings()
    settings["server"] = [sys.executable, "-c", "raise SystemExit(3)"]
    with pytest.raises(WorkerError) as caught:
        SiPathWorker(tmp_path / "worker", record, settings).environment()
    assert caught.value.transient is True


# -- one job -------------------------------------------------------------------


def test_a_job_runs_the_flow_and_reports(tmp_path, record, fake):
    w = worker(tmp_path, record, fake)
    status = w.submit("lease-1", spec(record, **{"place.density": 0.7}))
    assert status.job == "job-lease-1"
    assert status.lease == "lease-1"
    assert status.spec == spec(record, **{"place.density": 0.7}).digest()
    done = finish(w, status.job)
    assert done.state == "succeeded"
    assert done.exit_code is None
    assert set(done.costs) == {"wall_seconds"}  # no CPU time: SiPath records none
    report = done.report
    assert report_problem(report) is None
    assert report["graph"] == "signoff.0"
    assert report["promoted"] is True
    assert {c["name"]: c["status"] for c in report["checks"]} == {
        "flow": "pass",
        "applied": "pass",
        "equivalence": "pass",
        "drc": "pass",
        "lvs": "pass",
        "antenna": "pass",
        "setup": "pass",
        "hold": "pass",
        "harness": "inconclusive",  # SiPath skipped it: skipped is not passed
    }
    # The knob went to the step it names, with the campaign seed beside it.
    placed = [c["arguments"] for c in fake.calls("run_step") if c["arguments"]["step"] == "place"]
    assert placed[-1]["variants"] == [{"density": 0.7, "seed": 1}]
    assert placed[-1]["parent"] == "floorplan.0"
    assert placed[-1]["background"] is True
    by_name = {
        (m["name"], m.get("corner")): m
        for m in report["measurements"]
        if m["name"] != "tool_seconds"
    }
    slack = by_name[("setup_slack", "ss_max")]
    assert slack == {
        "name": "setup_slack",
        "value": pytest.approx(3.976),
        "unit": "ns",
        "corner": "ss_max",
        "mode": "func",
    }
    assert by_name[("effective_period", "ss_max")]["value"] == pytest.approx(10.0 - 3.976)
    assert by_name[("cell_area", None)]["unit"] == "um^2"
    assert by_name[("power_default_activity", "tt_nom")]["unit"] == "W"
    assert not any(name.startswith("power_workload") for name, _ in by_name)


def test_artifacts_are_stored_under_their_digests(tmp_path, record, fake):
    import hashlib

    w = worker(tmp_path, record, fake)
    done = finish(w, w.submit("lease-1", spec(record)).job)
    roles = [a["role"] for a in done.report["artifacts"]]
    assert roles == ["gds", "def", "netlist", "signoff", "spef", "graph"]
    for artifact in done.report["artifacts"]:
        name = artifact["digest"].removeprefix("sha256:")
        stored = tmp_path / "worker" / "artifacts" / "sha256" / name[:2] / name
        content = stored.read_bytes()
        assert hashlib.sha256(content).hexdigest() == name
        assert len(content) == artifact["bytes"]


def test_a_policy_reads_only_filtered_reports(tmp_path, record, fake):
    home = os.path.expanduser("~")
    fake.set(leak=f"see {home}/secret and {tmp_path}/worker/jobs/lease-1/run/x")
    w = worker(tmp_path, record, fake)
    done = finish(w, w.submit("lease-1", spec(record)).job)
    assert "base.0/sta/setup" in done.report["reports"]
    text = w.read("base.0", "base.0/sta/setup")
    assert home not in text
    assert str(tmp_path) not in text
    assert "<run>" in text
    summary = json.loads(w.read("base.0", "base.0/flow/summary"))
    assert summary["head"] == "signoff.0"
    # The stand-in also names a file outside the run: it is never read.
    for name in done.report["reports"]:
        assert "localhost" not in w.read("base.0", name)
    for target in ("base.0/none", "../state.json", "base.0/../../job.json"):
        with pytest.raises(WorkerError) as caught:
            w.read("base.0", target)
        assert caught.value.transient is False
    with pytest.raises(WorkerError):
        w.read("var.9", "var.9/flow/summary")


def test_the_flow_may_stop_early(tmp_path, record, fake):
    w = worker(tmp_path, record, fake, through="place")
    done = finish(w, w.submit("lease-1", spec(record)).job)
    assert done.state == "succeeded"
    assert done.report["graph"] == "place.0"
    assert done.report["promoted"] is False
    assert [c["arguments"]["step"] for c in fake.calls("run_step")][-3:] == [
        "synth",
        "floorplan",
        "place",
    ]
    # No signoff ran, so no signoff verdict: only the worker's own checks are stated.
    assert [check["name"] for check in done.report["checks"]] == ["flow", "applied"]


def test_a_seed_parameter_cannot_be_a_knob(tmp_path, record, fake):
    w = worker(tmp_path, record, fake)
    with pytest.raises(WorkerError, match="campaign seed") as caught:
        w.submit("lease-1", spec(record, **{"place.seed": 4}))
    assert caught.value.transient is False
    assert w.lookup("lease-1") is None


# -- leases ---------------------------------------------------------------------


def test_submitting_again_returns_the_same_job(tmp_path, record, fake):
    w = worker(tmp_path, record, fake)
    first = w.submit("lease-1", spec(record))
    finish(w, first.job)
    again = worker(tmp_path, record, fake).submit("lease-1", spec(record))
    assert again.job == first.job
    assert again.state == "succeeded"
    assert len(fake.job_runs()) == 1


def test_a_lease_holds_one_spec(tmp_path, record, fake):
    w = worker(tmp_path, record, fake)
    finish(w, w.submit("lease-1", spec(record)).job)
    with pytest.raises(LeaseConflict):
        w.submit("lease-1", spec(record, **{"place.density": 0.4}))


def test_lookup_finds_nothing_for_an_unknown_lease(tmp_path, record, fake):
    w = worker(tmp_path, record, fake)
    assert w.lookup("lease-9") is None
    for job in ("job-lease-9", "lease-9", "job-../x", 7):
        with pytest.raises(WorkerError) as caught:
            w.poll(job)
        assert caught.value.transient is False
    with pytest.raises(WorkerError):
        w.lookup("../escape")


def test_a_job_that_was_handed_over_and_never_started_is_voided(tmp_path, record, fake):
    w = worker(tmp_path, record, fake)
    directory = tmp_path / "worker" / "jobs" / "lease-1"
    wanted = spec(record)
    plan = w._plan(wanted)
    directory.mkdir(parents=True)
    held = {"job": "job-lease-1", "lease": "lease-1", "spec": wanted.digest()}
    jobs.create(directory / jobs.JOB, {**held, "record": wanted.record(), "plan": plan})
    before = len(fake.job_runs())

    status = w.lookup("lease-1")
    assert status.state == "failed"
    assert status.code == "infrastructure.worker_lost"
    assert status.transient is True
    assert status.costs == {}
    # The lease is taken: a runner that shows up late does nothing under it.
    runner = [sys.executable, "-m", "pilot.workers.sipath.runner", "--foreground", str(directory)]
    assert subprocess.run(runner, check=False, timeout=60).returncode == 0
    assert len(fake.job_runs()) == before
    assert w.lookup("lease-1").state == "failed"


@pytest.mark.parametrize("name", ["job.json", "state.json"])
def test_a_damaged_job_file_is_an_error_and_not_an_absence(tmp_path, record, fake, name):
    w = worker(tmp_path, record, fake)
    finish(w, w.submit("lease-1", spec(record)).job)
    (tmp_path / "worker" / "jobs" / "lease-1" / name).write_text("{not json")
    with pytest.raises(WorkerError):
        w.lookup("lease-1")
    with pytest.raises(WorkerError):
        w.submit("lease-1", spec(record))


# -- what can go wrong in a job ---------------------------------------------------


def test_a_step_that_yields_nothing_fails_the_candidate(tmp_path, record, fake):
    fake.set(fail={"cts": "clock tree synthesis failed"})
    w = worker(tmp_path, record, fake)
    done = finish(w, w.submit("lease-1", spec(record)).job)
    assert done.state == "succeeded"  # the job ran; the design did not get through
    assert report_problem(done.report) is None
    assert done.report["checks"][0] == {"name": "flow", "status": "fail"}
    assert [check["name"] for check in done.report["checks"]] == ["flow", "applied"]
    assert done.report["measurements"] == []
    assert done.report["graph"] == "place.0"
    assert done.report["promoted"] is True  # it advanced past placement before failing
    summary = json.loads(w.read("base.0", "base.0/flow/summary"))
    assert summary["failed_step"] == "cts"


def test_failing_at_placement_is_not_a_promotion(tmp_path, record, fake):
    fake.set(fail={"place": "cannot place"})
    w = worker(tmp_path, record, fake)
    done = finish(w, w.submit("lease-1", spec(record)).job)
    assert done.report["promoted"] is False
    assert done.report["checks"][0] == {"name": "flow", "status": "fail"}
    summary = json.loads(w.read("base.0", "base.0/flow/summary"))
    assert summary["steps"][-1]["error"] == "cannot place"


def test_a_step_that_ends_without_selecting_fails_the_candidate(tmp_path, record, fake):
    fake.set(unselected=["cts"])
    w = worker(tmp_path, record, fake)
    done = finish(w, w.submit("lease-1", spec(record)).job)
    assert done.state == "succeeded"
    assert done.report["checks"][0] == {"name": "flow", "status": "fail"}


def test_a_parameter_sipath_changed_is_not_measured_as_asked(tmp_path, record, fake):
    # SiPath raises a placement density the design does not fit in, and says so
    # only in a metric. The run then is not the candidate that was proposed.
    fake.set(floor=0.46)
    w = worker(tmp_path, record, fake)
    done = finish(w, w.submit("lease-1", spec(record, **{"place.density": 0.4})).job)
    assert done.state == "succeeded"
    stated = {c["name"]: c["status"] for c in done.report["checks"]}
    assert stated["applied"] == "fail"
    assert stated["flow"] == "pass"
    assert done.report["measurements"] == []
    summary = json.loads(w.read("base.0", "base.0/flow/summary"))
    assert summary["not_applied"] == ["place.density: asked 0.4, SiPath used 0.46"]

    ok = finish(w, w.submit("lease-2", spec(record, "var.1", **{"place.density": 0.5})).job)
    assert {"name": "applied", "status": "pass"} in ok.report["checks"]
    assert ok.report["measurements"]


def test_a_failed_check_is_reported_as_failed(tmp_path, record, fake):
    fake.set(checks={"drc": "failed", "lvs": "omitted"})
    w = worker(tmp_path, record, fake)
    done = finish(w, w.submit("lease-1", spec(record)).job)
    stated = {c["name"]: c["status"] for c in done.report["checks"]}
    assert stated["drc"] == "fail"
    assert stated["lvs"] == "inconclusive"
    assert stated["flow"] == "pass"


@pytest.mark.parametrize(
    ("scenario", "code", "transient"),
    [
        ({"job_error": {"place": "the tool crashed"}}, "infrastructure.tool_error", False),
        ({"tool_error": {"run_step": "refused"}}, "infrastructure.tool_error", False),
        ({"tool_error": {"list_attempts": "refused"}}, "infrastructure.tool_error", False),
        ({"exit_at": "place"}, "infrastructure.worker_lost", True),
        ({"flow": ["synth", "place"]}, "infrastructure.tool_error", False),
        ({"provenance": {"id": "sha256:" + "cd" * 32}}, "infrastructure.tool_error", False),
        ({"provenance": {"platform": "linux/amd64"}}, "infrastructure.tool_error", False),
    ],
)
def test_a_fault_of_the_tooling_is_an_infrastructure_failure(
    tmp_path, record, fake, scenario, code, transient
):
    w = worker(tmp_path, record, fake)
    w.environment()
    fake.set(**scenario)
    done = finish(w, w.submit("lease-1", spec(record)).job)
    assert (done.state, done.code, done.transient) == ("failed", code, transient)
    assert done.report is None


def test_a_different_environment_names_what_differs(tmp_path, record, fake):
    w = worker(tmp_path, record, fake)
    w.environment()
    fake.set(provenance={"id": "sha256:" + "cd" * 32})
    finish(w, w.submit("lease-1", spec(record)).job)
    assert state_of(tmp_path, "lease-1")["detail"].endswith("preflight: image")


# -- stopping --------------------------------------------------------------------


def test_cancel_stops_the_step_through_sipath(tmp_path, record, fake):
    fake.set(hang=["place"])
    w = worker(tmp_path, record, fake)
    status = w.submit("lease-1", spec(record))
    wait_for(lambda: state_of(tmp_path, "lease-1").get("step") == "place")
    w.cancel(status.job)
    done = finish(w, status.job)
    assert done.state == "cancelled"
    assert done.report is None
    assert len(fake.calls("cancel_job")) == 1
    steps = [c["arguments"]["step"] for c in fake.calls("run_step")]
    assert "cts" not in steps
    assert w.cancel(status.job).state == "cancelled"  # cancelling again changes nothing


def test_a_server_that_ignores_cancel_is_ended(tmp_path, record, fake):
    fake.set(hang=["place"], ignore_cancel=True)
    w = worker(tmp_path, record, fake)
    status = w.submit("lease-1", spec(record))
    wait_for(lambda: state_of(tmp_path, "lease-1").get("step") == "place")
    server = state_of(tmp_path, "lease-1")["server"]["pid"]
    w.cancel(status.job)
    done = finish(w, status.job)
    assert done.state == "cancelled"
    wait_for(lambda: not alive(server))


def test_cancelling_a_finished_job_keeps_its_result(tmp_path, record, fake):
    w = worker(tmp_path, record, fake)
    done = finish(w, w.submit("lease-1", spec(record)).job)
    assert w.cancel(done.job).state == "succeeded"
    assert w.poll(done.job).report == done.report


# -- the controller or the runner goes away -----------------------------------------


def test_a_job_outlives_the_worker_object_that_started_it(tmp_path, record, fake):
    fake.set(seconds={"place": 0.6})
    first = worker(tmp_path, record, fake)
    status = first.submit("lease-1", spec(record))
    del first
    second = worker(tmp_path, record, fake)
    found = second.lookup("lease-1")
    assert found.job == status.job
    assert found.state == "running"
    assert finish(second, status.job).state == "succeeded"
    assert len(fake.job_runs()) == 1


def test_a_lost_runner_is_reported_and_its_server_ended(tmp_path, record, fake):
    fake.set(hang=["place"])
    w = worker(tmp_path, record, fake)
    status = w.submit("lease-1", spec(record))
    wait_for(lambda: state_of(tmp_path, "lease-1").get("step") == "place")
    state = state_of(tmp_path, "lease-1")
    assert alive(state["server"]["pid"])
    os.kill(state["pid"], signal.SIGKILL)
    wait_for(lambda: not jobs.same_process(state["pid"], state["started"]))

    lost = w.poll(status.job)
    assert (lost.state, lost.code, lost.transient) == (
        "failed",
        "infrastructure.worker_lost",
        True,
    )
    wait_for(lambda: not alive(state["server"]["pid"]))
    assert w.poll(status.job).state == "failed"  # and it stays that way


def test_a_terminated_runner_reports_itself_lost(tmp_path, record, fake):
    fake.set(hang=["place"])
    w = worker(tmp_path, record, fake)
    status = w.submit("lease-1", spec(record))
    wait_for(lambda: state_of(tmp_path, "lease-1").get("step") == "place")
    os.kill(state_of(tmp_path, "lease-1")["pid"], signal.SIGTERM)
    done = finish(w, status.job)
    assert (done.state, done.code, done.transient) == (
        "failed",
        "infrastructure.worker_lost",
        True,
    )


def test_a_reused_process_identifier_is_not_mistaken_for_the_runner(tmp_path, record, fake):
    w = worker(tmp_path, record, fake)
    done = finish(w, w.submit("lease-1", spec(record)).job)
    path = tmp_path / "worker" / "jobs" / "lease-1" / "state.json"
    state = json.loads(path.read_text())
    # Pretend the job was still running under this test's process identifier,
    # with another start time: the identifier alone must not count as the runner.
    state.update(state="running", pid=os.getpid(), started="Thu Jan 1 00:00:00 1970")
    path.write_text(json.dumps(state))
    assert w.poll(done.job).code == "infrastructure.worker_lost"


# -- a workload-driven power measurement ----------------------------------------------


def test_a_power_profile_is_measured_with_its_conditions(tmp_path, record, fake):
    fake.set(power={"coverage": 1.0, "total_w": 3.0e-4})
    w = worker(tmp_path, record, fake, workload="wl-1", power_corner="tt_nom")
    done = finish(w, w.submit("lease-1", spec(record)).job)
    power = {m["name"]: m for m in done.report["measurements"] if m.get("workload")}
    assert set(power) == {
        "power_workload",
        "power_workload_peak",
        "activity_coverage",
        "energy_per_cycle",
    }
    conditions = {"corner": "tt_nom", "mode": "func", "workload": "wl-1"}
    assert power["power_workload"] == {
        "name": "power_workload",
        "value": 3.0e-4,
        "unit": "W",
        **conditions,
    }
    # 0.3 mW for one 10 ns cycle is 3 pJ.
    assert power["energy_per_cycle"]["value"] == pytest.approx(3.0)
    assert power["energy_per_cycle"]["unit"] == "pJ"
    assert {"name": "activity_coverage", "status": "pass"} in done.report["checks"]


def test_a_workload_that_covers_too_little_measures_no_power(tmp_path, record, fake):
    fake.set(power={"coverage": 0.8})
    w = worker(tmp_path, record, fake, workload="wl-1", power_corner="tt_nom")
    done = finish(w, w.submit("lease-1", spec(record)).job)
    names = {m["name"] for m in done.report["measurements"]}
    assert "activity_coverage" in names  # how much it covered is still stated
    assert not names & {"power_workload", "power_workload_peak", "energy_per_cycle"}
    assert {"name": "activity_coverage", "status": "fail"} in done.report["checks"]


def test_a_lower_coverage_bar_can_be_set(tmp_path, record, fake):
    fake.set(power={"coverage": 0.8})
    w = worker(
        tmp_path, record, fake, workload="wl-1", power_corner="tt_nom", min_activity_coverage=0.75
    )
    done = finish(w, w.submit("lease-1", spec(record)).job)
    assert {"name": "activity_coverage", "status": "pass"} in done.report["checks"]


# -- a whole campaign -------------------------------------------------------------------


class SiPathCampaign(Campaign):
    def __init__(self, root: Path, fake: Fake, record, points: int = 3, **settings) -> None:
        self.fake, self.worker_settings = fake, settings
        super().__init__(root, declared(record, fake, root), grid(points), sim={})

    def new_worker(self) -> SiPathWorker:
        return SiPathWorker(self.root / "worker", self.record, self.fake.settings())

    def engine(self, store, **options):
        # Real jobs take real time: a clock that jumps would time them out.
        options.setdefault("clock", SystemClock())
        options.setdefault("poll_interval", 0.02)
        return super().engine(store, **options)


def test_a_campaign_runs_to_a_nomination(tmp_path, record, fake):
    campaign = SiPathCampaign(tmp_path, fake, record)
    state = campaign.run()
    assert state.nomination is not None
    # The stand-in's slack is best at density 0.65; of 0.3, 0.6 and 0.9 the grid finds 0.6.
    configs = {
        job["record"]["attempt"]: job["record"]["config"]
        for job in (
            json.loads(p.read_text()) for p in (tmp_path / "worker" / "jobs").glob("*/job.json")
        )
    }
    assert configs["base.0"] == {}
    assert {"place.density": 0.6} in configs.values()
    assert configs[state.incumbent] == {"place.density": 0.6}
    results = campaign.results()
    assert all(check_record(result, "pilot.result/v1") == [] for result in results)
    ran = [result for result in results if result["costs"]["trials"]]
    assert len(ran) == 4
    assert all(result["costs"]["cpu_seconds"] is None for result in ran)  # unreported, not zero
    assert all(result["costs"]["wall_seconds"] > 0 for result in ran)


def test_a_campaign_refuses_a_worker_in_another_environment(tmp_path, record, fake):
    from pilot.controller.engine import PreflightFailed

    campaign = SiPathCampaign(tmp_path, fake, record)
    fake.set(provenance={"id": "sha256:" + "cd" * 32})
    with pytest.raises(PreflightFailed, match="images"):
        campaign.run()
    assert list((tmp_path / "worker" / "jobs").iterdir()) == []


def test_a_task_cannot_limit_a_time_the_worker_does_not_report(tmp_path, fake):
    from pilot.controller.engine import EngineError

    record = manifest()
    record["task"]["budgets"]["max_cpu_seconds"] = 100
    campaign = SiPathCampaign(tmp_path, fake, record)
    with pytest.raises(EngineError, match="max_cpu_seconds"):
        campaign.run()


def test_a_new_controller_takes_over_a_running_job(tmp_path, record, fake):
    campaign = SiPathCampaign(tmp_path, fake, record)
    fake.set(hang=["place"])

    # Stop the first controller the moment its baseline job is in placement.
    class Gone(Exception):
        pass

    def stop_at_place() -> bool:
        jobs_dir = tmp_path / "worker" / "jobs"
        for path in jobs_dir.glob("*/state.json"):
            if json.loads(path.read_text()).get("step") == "place":
                raise Gone
        return False

    store = campaign.store()
    try:
        with pytest.raises(Gone):
            campaign.engine(store, cancelled=stop_at_place).run()
    finally:
        store.close()
    (running,) = (tmp_path / "worker" / "jobs").glob("*/state.json")
    pid = json.loads(running.read_text())["pid"]
    assert alive(pid)  # the job went on without a controller

    fake.set()  # the step may finish now
    campaign.worker = campaign.new_worker()
    state = campaign.run()
    assert state.nomination is not None
    # One run per lease: the baseline was not started a second time.
    runs = fake.job_runs()
    assert len(runs) == len(set(runs)) == len(campaign.of("dispatch"))
    assert pid == json.loads(running.read_text())["pid"]
    assert "infrastructure.worker_lost" not in json.dumps(campaign.events())


def test_a_lost_job_is_retried_under_a_new_lease(tmp_path, record, fake):
    campaign = SiPathCampaign(tmp_path, fake, record)
    fake.set(exit_at="cts")
    killed = {"done": False}

    def heal() -> bool:
        # Once the server has died under the first job, let later jobs run.
        if not killed["done"] and any(
            json.loads(p.read_text()).get("state") == "failed"
            for p in (tmp_path / "worker" / "jobs").glob("*/state.json")
        ):
            fake.set()
            killed["done"] = True
        return False

    state = campaign.run(cancelled=heal)
    assert state.nomination is not None
    assert "infrastructure.worker_lost" in json.dumps(campaign.results())
    # The baseline ran twice, under two leases, and the second run is the one that counts.
    assert len(fake.job_runs()) == len(campaign.of("dispatch"))
    assert len(campaign.of("dispatch")) == len(campaign.of("baseline")) + 3 + 1


# -- telling a runner that is gone from one that cannot be seen --------------------------------


def test_not_knowing_whether_the_runner_lives_is_not_taken_for_gone(
    tmp_path, record, fake, monkeypatch
):
    fake.set(hang=["place"])
    w = worker(tmp_path, record, fake)
    status = w.submit("lease-1", spec(record))
    wait_for(lambda: state_of(tmp_path, "lease-1").get("step") == "place")

    def cannot_tell(pid, *_):
        raise jobs.Unknown("ps could not be run")

    with monkeypatch.context() as patched:
        patched.setattr(jobs, "process_started", cannot_tell)
        with pytest.raises(WorkerError, match="not known") as caught:
            w.poll(status.job)
        assert caught.value.transient
        with pytest.raises(WorkerError, match="not known"):
            w.lookup("lease-1")
    # Nothing was given up: the job is still the runner's, and still running.
    assert state_of(tmp_path, "lease-1")["state"] == "running"
    assert w.poll(status.job).state == "running"
    assert w.cancel(status.job).state in ("running", "cancelled")
    assert finish(w, status.job).state == "cancelled"


def test_a_runner_that_was_given_up_on_writes_nothing_more(tmp_path, record, fake, monkeypatch):
    """The worker may be wrong about a runner. What it recorded must stand all the same."""
    fake.set(seconds={"place": 1.0})
    w = worker(tmp_path, record, fake)
    status = w.submit("lease-1", spec(record))
    wait_for(lambda: state_of(tmp_path, "lease-1").get("step") == "place")
    runner = state_of(tmp_path, "lease-1")
    with monkeypatch.context() as patched:
        patched.setattr(jobs, "same_process", lambda pid, started: False)
        lost = w.poll(status.job)
    assert (lost.state, lost.code, lost.transient) == ("failed", "infrastructure.worker_lost", True)
    # The runner was alive. It finds the job taken at its next write and ends,
    # and the state the worker wrote is still the state.
    wait_for(lambda: not jobs.same_process(runner["pid"], runner["started"]))
    after = state_of(tmp_path, "lease-1")
    assert (after["state"], after["code"]) == ("failed", "infrastructure.worker_lost")
    assert not (tmp_path / "worker" / "jobs" / "lease-1" / "report.json").exists()
    assert w.poll(status.job).state == "failed"
    log = (tmp_path / "worker" / "jobs" / "lease-1" / "runner.log").read_text()
    assert "taken from this runner" in log


def test_the_start_time_of_a_process_is_read_from_the_proc_filesystem(tmp_path):
    proc = tmp_path / "proc"
    (proc / "self").mkdir(parents=True)
    (proc / "self" / "stat").write_text("1 (x) S")
    fields = " ".join(["S", *(str(n) for n in range(4, 22)), "777001", "23"])
    (proc / "4242").mkdir()
    # A command name may hold spaces and parentheses.
    (proc / "4242" / "stat").write_text(f"4242 (odd) name (1)) {fields}\n")
    assert jobs.process_started(4242, proc) == "ticks:777001"
    assert jobs.process_started(4243, proc) is None  # no such process
    (proc / "4244").mkdir()
    (proc / "4244" / "stat").write_text(f"4244 (gone) {fields.replace('S', 'Z', 1)}\n")
    assert jobs.process_started(4244, proc) is None  # exited, only waiting to be collected
    (proc / "4245").mkdir()
    (proc / "4245" / "stat").write_text("4245 (short) S 1 2\n")
    with pytest.raises(jobs.Unknown):
        jobs.process_started(4245, proc)


def test_a_ps_that_cannot_answer_is_not_an_absent_process(tmp_path, monkeypatch):
    nowhere = tmp_path / "no-proc"

    def run(returncode, stdout=""):
        def fake_run(*_, **__):
            return subprocess.CompletedProcess([], returncode, stdout, "")

        return fake_run

    monkeypatch.setattr(jobs.subprocess, "run", run(0, " Thu Jan  1 00:00:01 1970\n"))
    assert jobs.process_started(4242, nowhere) == "Thu Jan 1 00:00:01 1970"
    monkeypatch.setattr(jobs.subprocess, "run", run(1))
    assert jobs.process_started(4242, nowhere) is None
    monkeypatch.setattr(jobs.subprocess, "run", run(2))
    with pytest.raises(jobs.Unknown):
        jobs.process_started(4242, nowhere)

    def missing(*_, **__):
        raise FileNotFoundError("ps")

    monkeypatch.setattr(jobs.subprocess, "run", missing)
    with pytest.raises(jobs.Unknown):
        jobs.process_started(4242, nowhere)
    with pytest.raises(jobs.Unknown):
        jobs.same_process(4242, "Thu Jan 1 00:00:01 1970", nowhere)


def test_a_full_disk_is_a_worker_error(tmp_path, record, fake, monkeypatch):
    w = worker(tmp_path, record, fake)

    def full(*_):
        raise OSError(28, "No space left on device")

    with monkeypatch.context() as patched:
        patched.setattr(jobs, "create", full)
        with pytest.raises(WorkerError, match="could not be recorded"):
            w.submit("lease-1", spec(record))
    assert w.lookup("lease-1") is None


def test_the_signoff_verdict_survives_a_later_step_without_one(tmp_path, record, fake):
    fake.set(flow=[*FAKE_FLOW, "report"])
    w = worker(tmp_path, record, fake)
    done = finish(w, w.submit("lease-1", spec(record)).job)
    assert done.state == "succeeded"
    stated = {check["name"]: check["status"] for check in done.report["checks"]}
    assert stated["flow"] == "pass"
    assert stated["drc"] == "pass" and stated["lvs"] == "pass"
