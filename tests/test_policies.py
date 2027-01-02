# SPDX-License-Identifier: Apache-2.0
"""The shipped policies, the conformance suite and the simulated worker."""

from __future__ import annotations

import importlib.util
import json
import sys

import pytest

from pilot.conformance import PROBES, observation, run_conformance
from pilot.workers.base import JobSpec, LeaseConflict, WorkerError, report_problem
from pilot.workers.sim import SimWorker
from support.harness import FAULT, GRID, SCRIPTED, manifest

POLICIES = {
    "grid": [sys.executable, str(GRID), "--points", "3"],
    "scripted": [sys.executable, str(SCRIPTED), "--script", "{script}"],
}


def command(name, tmp_path, steps=None):
    script = tmp_path / "script.json"
    default = [
        {"kind": "variant", "knob": "probe.ratio", "value": 0.5},
        {"kind": "read", "target": "base.0/probe/detail"},
        {"kind": "abstain", "reason": "wait"},
    ]
    script.write_text(json.dumps(default if steps is None else steps))
    return [word.replace("{script}", str(script)) for word in POLICIES[name]]


@pytest.mark.parametrize("name", sorted(POLICIES))
def test_both_shipped_policies_pass_the_same_conformance_suite(name, tmp_path):
    checks = run_conformance(command(name, tmp_path), tmp_path, deadline=5.0)
    assert [check.name for check in checks] == [probe[0] for probe in PROBES]
    assert [check for check in checks if not check.passed] == []


@pytest.mark.parametrize("path", [GRID, SCRIPTED, FAULT], ids=lambda p: p.parent.name)
def test_policies_share_no_code_with_the_controller(path):
    source = path.read_text(encoding="utf-8")
    assert "pilot" not in [line.split()[1].split(".")[0] for line in source.splitlines()
                           if line.startswith(("import ", "from "))]  # fmt: skip
    spec = importlib.util.spec_from_file_location("policy_under_test", path)
    module = importlib.util.module_from_spec(spec)
    before = set(sys.modules)
    spec.loader.exec_module(module)
    loaded = {name.split(".")[0] for name in set(sys.modules) - before}
    assert loaded <= set(sys.stdlib_module_names), "standard library only"


def failures(checks):
    return {check.name: check.detail for check in checks if not check.passed}


def test_the_suite_fails_a_policy_that_accepts_any_protocol(tmp_path):
    (tmp_path / "s.json").write_text("[]")
    argv = [sys.executable, str(FAULT), "--script", str(tmp_path / "s.json")]
    assert list(failures(run_conformance(argv, tmp_path, deadline=5.0))) == [
        "refuses an unknown protocol version"
    ]


def test_the_suite_fails_a_policy_that_ignores_what_is_legal(tmp_path):
    steps = [{"action": {"kind": "variant", "knob": "probe.ratio", "value": 9.0}}] * 4
    (tmp_path / "s.json").write_text(json.dumps(steps))
    argv = [sys.executable, str(FAULT), "--script", str(tmp_path / "s.json"), "--ready", "ok"]
    failed = failures(run_conformance(argv, tmp_path, deadline=5.0))
    assert "policy.value_out_of_bounds" in failed["answers each request with an allowed proposal"]
    assert "policy.action_not_legal" in failed["keeps to the legal actions"]


@pytest.mark.parametrize(
    ("body", "probe", "detail"),
    [
        ("time.sleep(60)", "negotiates a protocol version", "handshake timeout"),
        ("sys.exit(0)", "negotiates a protocol version", "handshake lost"),
        ("print('hello', flush=True); time.sleep(60)", "negotiates a protocol version", "invalid"),
    ],
)
def test_the_suite_reports_why_a_policy_never_got_started(tmp_path, body, probe, detail):
    script = tmp_path / "bad.py"
    script.write_text(f"import sys, time\n{body}\n")
    failed = failures(run_conformance([sys.executable, str(script)], tmp_path, deadline=0.5))
    assert detail in failed[probe]


def test_the_suite_fails_a_policy_that_reuses_a_key_or_will_not_leave(tmp_path):
    script = tmp_path / "sticky.py"
    script.write_text(
        "import json, signal, sys\n"
        "signal.signal(signal.SIGTERM, signal.SIG_IGN)\n"
        "while True:\n"
        "    line = sys.stdin.readline()\n"
        "    if not line:\n"
        "        continue\n"  # never notices that its input ended
        "    m = json.loads(line)\n"
        "    if m['schema'] == 'pilot.hello/v1':\n"
        "        if 'pilot.policy/v1' not in m['protocols']: sys.exit(3)\n"
        "        r = {'schema': 'pilot.ready/v1', 'campaign': m['campaign'],\n"
        "             'protocol': 'pilot.policy/v1', 'policy': {'name': 's', 'build': '1'}}\n"
        "    elif m['schema'] == 'pilot.observation/v1':\n"
        "        r = {'schema': 'pilot.proposal/v1', 'campaign': m['campaign'],\n"
        "             'request': m['request'], 'idempotency_key': 'always-the-same',\n"
        "             'role': m['role'], 'parent': m['parent'],\n"
        "             'action': {'kind': 'abstain', 'reason': 'x'}}\n"
        "    else:\n"
        "        continue\n"
        "    print(json.dumps(r), flush=True)\n"
    )
    failed = failures(run_conformance([sys.executable, str(script)], tmp_path, deadline=0.5))
    assert failed["answers each request with an allowed proposal"] == "reused an idempotency key"
    assert "no reply" in failed["answers a correction for the same request"]
    assert "exits when the session is closed" in failed
    assert "exits when its input ends" in failed


def test_the_synthetic_observation_is_a_valid_record():
    assert observation(3)["request"] == "req-0003"
    assert observation(1, ["stop"])["legal_actions"] == {"kinds": ["stop"], "knobs": []}


def load_grid():
    spec = importlib.util.spec_from_file_location("grid_policy", GRID)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.mark.parametrize(
    ("knob", "points", "values"),
    [
        ({"type": "number", "min": 0.3, "max": 0.9}, 3, [0.3, 0.6, 0.9]),
        ({"type": "number", "min": 0.3, "max": 0.9}, 1, [0.6]),
        ({"type": "number", "min": 2, "max": 2}, 4, [2.0]),
        ({"type": "integer", "min": 1, "max": 3}, 5, [1, 2, 3]),
        ({"type": "boolean"}, 9, [False, True]),
        ({"type": "choice", "values": ["area", "delay"]}, 9, ["area", "delay"]),
    ],
)
def test_grid_points_stay_inside_the_bounds(knob, points, values):
    assert load_grid().values_for(knob, points) == pytest.approx(values)


# -- the simulated worker ---------------------------------------------------


def spec(attempt="var.1", **config):
    return JobSpec("demo-01", "sha256:" + "ab" * 32, attempt, "variant", "base.0", config, 1)


@pytest.fixture
def sim(tmp_path):
    def make(**config):
        return SimWorker(tmp_path / "worker", manifest(), config)

    return make


def finish(worker, job):
    status = worker.poll(job)
    while not status.finished:
        status = worker.poll(job)
    return status


def test_a_lease_runs_one_job_however_often_it_is_submitted(sim):
    worker = sim(duration_polls=2)
    first = worker.submit("lease-a", spec(**{"place.density": 0.6}))
    again = worker.submit("lease-a", spec(**{"place.density": 0.6}))
    assert first.job == again.job and worker.submissions == ["lease-a"]
    with pytest.raises(LeaseConflict):
        worker.submit("lease-a", spec(**{"place.density": 0.7}))
    assert worker.lookup("lease-a").state == "running"
    assert worker.lookup("lease-b") is None
    assert worker.poll(first.job).state == "running"
    done = worker.poll(first.job)
    assert done.state == "succeeded" and report_problem(done.report) is None
    assert worker.poll(first.job) == done, "polling a finished job changes nothing"
    assert worker.cancel(first.job).state == "succeeded"


def test_the_simulation_is_a_function_of_settings_and_seed(sim, tmp_path):
    worker = sim(noise=0.01)
    one = finish(worker, worker.submit("lease-a", spec("var.1", **{"place.density": 0.6})).job)
    other = SimWorker(tmp_path / "elsewhere", manifest(), {"noise": 0.01})
    two = finish(other, other.submit("lease-z", spec("var.1", **{"place.density": 0.6})).job)
    assert one.report == two.report
    moved = finish(worker, worker.submit("lease-b", spec("var.2", **{"place.density": 0.7})).job)
    assert moved.report["measurements"] != one.report["measurements"]
    assert moved.report["artifacts"] != one.report["artifacts"]


def test_the_worker_state_outlives_the_client(sim):
    first = sim(duration_polls=3)
    job = first.submit("lease-a", spec()).job
    first.poll(job)
    second = sim(duration_polls=3)
    assert second.lookup("lease-a").job == job and second.submissions == []
    assert finish(second, job).state == "succeeded"
    assert second.read("var.1", "var.1/sta/setup").startswith("simulated report")
    with pytest.raises(WorkerError):
        second.read("var.1", "somewhere/else")
    with pytest.raises(WorkerError):
        second.poll("job-unknown")


def test_unknown_fault_kinds_are_refused(sim):
    with pytest.raises(ValueError, match="unknown fault"):
        sim(faults=[{"attempt": "var.1", "kind": "explode"}])


@pytest.mark.parametrize(
    ("report", "problem"),
    [
        ([], "is not an object"),
        ({}, "lacks 'run'"),
        ({"run": "", "graph": "g", "promoted": True, "checks": [], "measurements": [],
          "artifacts": [], "reports": []}, "'run' is not an identifier"),
        ({"run": "r", "graph": "g", "promoted": 1, "checks": [], "measurements": [],
          "artifacts": [], "reports": []}, "'promoted' is not a boolean"),
        ({"run": "r", "graph": "g", "promoted": True, "checks": [{"name": "drc"}],
          "measurements": [], "artifacts": [], "reports": []}, "unknown status"),
        ({"run": "r", "graph": "g", "promoted": True, "checks": {}, "measurements": [],
          "artifacts": [], "reports": []}, "'checks' is not a list"),
        ({"run": "r", "graph": "g", "promoted": True, "checks": [], "measurements": [],
          "artifacts": [], "reports": []}, "does not state the contract"),
        ({"schema": "pilot.job-report/v1", "run": "r", "graph": "g", "promoted": True,
          "checks": [], "measurements": [{"name": "area", "value": 1.0}],
          "artifacts": [], "reports": []}, "required at /measurements/0"),
        ({"schema": "pilot.job-report/v1", "run": "r", "graph": "g", "promoted": True,
          "checks": [], "measurements": [], "artifacts": [{"role": "gds"}],
          "reports": []}, "not a valid pilot.job-report/v1"),
        ({"schema": "pilot.job-report/v1", "run": "r", "graph": "g", "promoted": True,
          "checks": [], "measurements": [], "artifacts": [], "reports": [],
          "extra": 1}, "not a valid pilot.job-report/v1"),
    ],
)  # fmt: skip
def test_a_report_is_checked_before_it_is_trusted(report, problem):
    assert problem in report_problem(report)
