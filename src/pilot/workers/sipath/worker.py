# SPDX-License-Identifier: Apache-2.0
"""The worker that runs a job with SiPath, through SiPath's MCP server.

The controller sees the same interface as with the simulated worker. Behind
it, every job is a detached runner process that owns an MCP session (see
``runner``) and a directory of files that say where the job stands (see
``jobs``). The worker itself only starts runners and reads those files, so
any controller process can pick up where another one stopped.

Settings (``pilot run --worker sipath --worker-config FILE``)::

    server     the command that starts SiPath's MCP server, as a list. Required.
               Its first member is made absolute; nothing is looked up later.
    design     an example name SiPath lists, or the path of a design file. Required.
    threads    threads SiPath may use for one job (SIPATH_THREADS). Required.
    through    the last step to run; default: the design's whole flow
    seed_parameters   step parameters set from the campaign seed;
               default ["place.seed"]
    mode       the mode timing is measured in, stated on timing measurements
    workload   the workload a power profile was simulated with
    power_corner      the corner the power profile was taken at
    min_activity_coverage   least fraction of pins a workload must annotate;
               default 1.0
    platform_files   the files the platform profile's set digests are of, by
               their paths below the PDK tree: {"libraries": {<library>:
               [paths]}, "rules": [paths], "decks": {<check>: path}}. The
               probe holds the manifest's platform to what SiPath read (see
               ``binding``); a library, the extraction rules or a deck with no
               file named here is refused.
    env        extra environment for the server: SIPATH_* settings, PDK_ROOT,
               PYTHONPATH. The server otherwise inherits only PATH, HOME and
               what Docker needs, so a setting in the operator's shell cannot
               change a result unnoticed.
    poll_seconds, timeouts   how often the runner polls and how long it waits

What this worker cannot do is said where it matters: it reports no CPU time
(SiPath records none), and it supports SiPath's Docker runtime only.
"""

from __future__ import annotations

import contextlib
import os
import platform
import shutil
import subprocess
import sys
import tempfile
import time
from collections.abc import Mapping
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from pilot.canonical import digest
from pilot.controller.clock import interval_problem
from pilot.controller.engine import WAKE_GRACE
from pilot.mcp import McpClient, McpError
from pilot.workers.base import (
    JobSpec,
    JobStatus,
    LeaseConflict,
    NotThisCampaign,
    Regrade,
    SettingsError,
    WorkerError,
    is_id,
)
from pilot.workers.sipath import binding, jobs
from pilot.workers.sipath import flow as mapping
from pilot.workers.sipath import regrade as again
from pilot.workers.sipath.artifacts import read as read_artifact
from pilot.workers.sipath.flow import flow_names, provenance_of

REQUIRED_TOOLS = (
    "list_designs",
    "describe_step",
    "open_run",
    "run_step",
    "job_status",
    "cancel_job",
    "list_attempts",
    "get_outputs",
    "close_run",
)
SETTINGS = {
    "server",
    "design",
    "threads",
    "through",
    "seed_parameters",
    "mode",
    "workload",
    "power_corner",
    "min_activity_coverage",
    "platform_files",
    "env",
    "poll_seconds",
    "timeouts",
}
TIMEOUTS = {"start": 60.0, "call": 120.0, "cancel": 60.0, "probe": 900.0, "handover": 30.0}
INHERITED = ("PATH", "HOME", "TMPDIR", "LANG", "LC_ALL", "DOCKER_HOST", "DOCKER_CONFIG")
ARCHITECTURES = {"arm64": "arm64", "aarch64": "arm64", "x86_64": "x86_64", "amd64": "x86_64"}
STALE_SECONDS = 2.0  # how long a job that was handed over may take to report at all
# The settings a result depends on. The others say where things are and how long to wait.
RESULT_SETTINGS = (
    "through",
    "seed_parameters",
    "mode",
    "workload",
    "power_corner",
    "min_activity_coverage",
)


MAX_TIMEOUT_SECONDS = 86400.0
"""The longest any of the worker's own time limits may be: a day. A limit is
waited for, so it must be a number a wait can take."""


def _settings(config: Mapping[str, Any]) -> dict[str, Any]:
    # A refusal names the setting and what is expected of it. It repeats
    # nothing that was supplied: a settings file may hold what its owner
    # would not want in a log.
    unknown = len(set(config) - SETTINGS)
    if unknown:
        raise SettingsError(
            f"unknown settings: the worker reads only {', '.join(sorted(SETTINGS))}; "
            f"{unknown} other{'s were' if unknown > 1 else ' was'} given"
        )
    # What no process can be started with is refused here, before anything
    # is made: a word or an environment entry with a NUL character, an
    # environment name that is empty or holds '=', a program that is not a
    # file that can be run. Whether the program then speaks MCP is found out
    # by starting it, and is a failure of the run, not of the settings.
    server = config.get("server")
    if not isinstance(server, list) or not server or not all(isinstance(s, str) for s in server):
        raise SettingsError("'server' must be the command that starts SiPath's MCP server")
    if not server[0] or any("\0" in word for word in server):
        raise SettingsError(
            "'server' must be a command that can be started: its first word names the "
            "program, and no word holds a NUL character"
        )
    program = shutil.which(server[0]) if os.sep not in server[0] else os.path.abspath(server[0])
    if program is None or not os.path.isfile(program) or not os.access(program, os.X_OK):
        raise SettingsError(
            "the program that 'server' names first was not found, or is not a file that can be run"
        )
    design = config.get("design")
    if not isinstance(design, str) or not design or "\0" in design:
        raise SettingsError("'design' must name a SiPath example or a design file")
    if os.sep in design or design.endswith((".yaml", ".yml", ".json")):
        design = os.path.abspath(design)
        if not os.path.isfile(design):
            raise SettingsError("the design file was not found")
    threads = config.get("threads")
    if not isinstance(threads, int) or isinstance(threads, bool) or threads < 1:
        raise SettingsError("'threads' must be a positive integer")
    seeds = config.get("seed_parameters", ["place.seed"])
    if not isinstance(seeds, list) or not all(isinstance(s, str) for s in seeds):
        raise SettingsError("'seed_parameters' must be a list of <step>.<parameter> names")
    for index, name in enumerate(seeds):
        try:
            mapping.split_knob(name)
        except mapping.PlanError:
            raise SettingsError(
                f"'seed_parameters' entry {index} must be a <step>.<parameter> name"
            ) from None
    extra = config.get("env", {})
    if not isinstance(extra, Mapping) or not all(
        isinstance(k, str) and isinstance(v, str) for k, v in extra.items()
    ):
        raise SettingsError("'env' must map names to strings")
    if any(not name or "=" in name or "\0" in name + value for name, value in extra.items()):
        raise SettingsError(
            "'env' must hold entries a process can be started with: a name is not empty "
            "and holds no '=', and neither a name nor a value holds a NUL character"
        )
    coverage = config.get("min_activity_coverage", 1.0)
    if not isinstance(coverage, int | float) or isinstance(coverage, bool) or not 0 < coverage <= 1:
        raise SettingsError("'min_activity_coverage' must be above 0 and at most 1")
    named = config.get("platform_files", {})
    libraries = named.get("libraries", {}) if isinstance(named, Mapping) else None
    rules = named.get("rules", []) if isinstance(named, Mapping) else None
    decks = named.get("decks", {}) if isinstance(named, Mapping) else None
    if (
        not isinstance(named, Mapping)
        or set(named) - {"libraries", "rules", "decks"}
        or not isinstance(libraries, Mapping)
        or not all(isinstance(name, str) for name in libraries)
        or not all(_file_names(files) for files in [rules, *libraries.values()])
        or not isinstance(decks, Mapping)
        or not all(isinstance(name, str) for name in decks)
        or not _file_names(list(decks.values()))
    ):
        raise SettingsError(
            "'platform_files' must be an object that may hold 'rules', a list of file paths "
            "below the PDK tree, 'libraries', which maps a library's name to such a list, and "
            "'decks', which maps a check's name to the path of its deck"
        )
    timeouts = dict(TIMEOUTS)
    given = config.get("timeouts", {})
    if not isinstance(given, Mapping) or set(given) - set(TIMEOUTS):
        raise SettingsError(f"'timeouts' may set only {', '.join(sorted(TIMEOUTS))}")
    for key, value in given.items():
        if (
            isinstance(value, bool)
            or not isinstance(value, int | float)
            or not 0 < value <= MAX_TIMEOUT_SECONDS
        ):
            raise SettingsError(
                f"timeout '{key}' must be a positive number of seconds, "
                f"at most {MAX_TIMEOUT_SECONDS:g}"
            )
        timeouts[key] = float(value)
    # The worker's own wait between two status calls, in its probe and in
    # every runner. It is not the controller's --poll-interval, and it is
    # held to the same rule: a number that can be slept.
    poll = config.get("poll_seconds", 0.5)
    unusable = interval_problem(poll)
    if unusable:
        raise SettingsError(f"'poll_seconds' {unusable}")
    poll = float(poll)
    labels = {}
    for member in ("mode", "workload", "power_corner", "through"):
        value = config.get(member)
        if value is not None and not is_id(value):
            raise SettingsError(f"'{member}' must be an identifier")
        labels[member] = value
    env = {name: os.environ[name] for name in INHERITED if name in os.environ}
    env.update(extra)
    env["SIPATH_THREADS"] = str(threads)
    env["SIPATH_RUNTIME"] = "docker"
    return {
        "server": [program, *server[1:]],
        "design": design,
        "threads": threads,
        "seed_parameters": list(seeds),
        "min_activity_coverage": float(coverage),
        "platform_files": {
            "libraries": {name: list(files) for name, files in libraries.items()},
            "rules": list(rules),
            "decks": dict(decks),
        },
        "env": env,
        "poll_seconds": poll,
        "timeouts": timeouts,
        **labels,
    }


def _file_names(names: Any) -> bool:
    return isinstance(names, list) and all(binding.relative_name(name) for name in names)


class SiPathWorker:
    name = "sipath"
    #: Times this worker cannot report. A task that limits one cannot run here.
    unmetered = ("cpu_seconds",)

    def __init__(
        self,
        root: Path | str,
        manifest: Mapping[str, Any],
        config: Mapping[str, Any] | None = None,
    ) -> None:
        self.root = Path(root).resolve()
        self.manifest = manifest
        self.settings = _settings(config or {})
        workload = self.settings["workload"]
        if workload is not None and workload != manifest["task"]["workloads"]["visible"]["id"]:
            # The label goes on every power measurement. It must name what the task froze.
            raise SettingsError("'workload' is not the task's visible workload")
        self.jobs = self.root / "jobs"
        self.jobs.mkdir(parents=True, exist_ok=True)
        self._probe: dict[str, Any] | None = None

    # -- the Worker interface ----------------------------------------------

    def environment(self) -> dict[str, Any]:
        """Ask SiPath what it would run under, by running the first step of the flow.

        SiPath records a run's provenance (tool image, platform, threads, PDK
        release, its own code) in the run's graph, and the graph exists only
        once a step has run. So the probe opens a throwaway run, runs the
        first step and reads that record. The same members are checked again
        on every job.

        A worker probes once. What it states of its environment, what it
        states of its setup (``fixture``) and what it holds every job to are
        read from that one probe, so nothing can be admitted on one reading
        and run on another. A new controller makes a new worker, and so a
        new probe.
        """
        probe = self._probed()
        found = probe["provenance"]
        declared = self.manifest["execution"]
        host = ARCHITECTURES.get(platform.machine().lower(), platform.machine().lower())
        container = ARCHITECTURES.get(str(found["platform"]).rpartition("/")[2], "unknown")
        cpus = found["cpus"] if isinstance(found["cpus"], int) else (os.cpu_count() or 1)
        return {
            "schema": "pilot.execution/v1",
            "id": declared["id"],
            "recorded": "effective",
            "hardware_class": f"{host}-{os.cpu_count() or 1}c",
            "host_arch": host,
            "container_arch": container,
            "emulated": host != container,
            "workers": 1,
            "cpus_per_worker": cpus,
            "threads_per_trial": found["threads"],
            "threads_per_tool": {"openroad": found["threads"]},
            "images": [{"name": "sipath-tools", "digest": found["image"]}],
            "runtimes": {
                "python": platform.python_version(),
                "sipath": f"{found['sipath']['version']}+{found['sipath']['code']}",
                "openroad": probe["openroad"],
                "pdk": f"{found['pdk']['name']}@{found['pdk']['release']}",
                "mcp": probe["protocol"],
            },
        }

    @property
    def seeded(self) -> bool:
        """Whether a job's seed reaches the tool. Without a seed parameter it does not."""
        return bool(self.settings["seed_parameters"])

    def fixture(self) -> dict[str, Any]:
        """What a result of this worker depends on beyond the manifest.

        The settings that change a result, and an identity of the inputs
        SiPath resolved the design from. No path and no environment value is
        in it: the design is named as SiPath names it, its description by
        SiPath's digest, and its files by a digest over their names and
        contents. A calibration report records this, and a campaign that
        cites the report must run on a worker that states the same.
        """
        found = self._probed()["inputs"]
        return {
            "settings": {name: self.settings[name] for name in RESULT_SETTINGS},
            "inputs": {
                "design": found["design"],
                "description": found["description"],
                "files": digest(found["files"]),
            },
        }

    def lookup(self, lease: str) -> JobStatus | None:
        directory = self._directory(lease)
        job = self._job(directory)
        if job is None:
            return None
        state = self._state(directory)
        if state is None:
            # Handed over, and nothing has reported. A runner that was just
            # started gets a moment; after that the lease is voided, which
            # also keeps a runner that shows up late from doing anything.
            deadline = time.monotonic() + STALE_SECONDS
            while state is None and time.monotonic() < deadline:
                time.sleep(0.1)
                state = self._state(directory)
            if state is None:
                state = self._void(directory, job, "the job was handed over and never started")
        return self._status(directory, job, state)

    def submit(self, lease: str, spec: JobSpec) -> JobStatus:
        directory = self._directory(lease)
        wanted = spec.digest()
        held = self._job(directory)
        if held is None:
            record = {
                "job": jobs.job_id(lease),
                "lease": lease,
                "spec": wanted,
                "record": spec.record(),
                "plan": self._plan(spec),
                "created": datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
            }
            try:
                directory.mkdir(parents=True, exist_ok=True)
                # If another controller created the job first, that one is the job.
                created = jobs.create(directory / jobs.JOB, record)
            except OSError as exc:
                raise WorkerError(f"the job could not be recorded: {exc.strerror}") from None
            held = record if created else self._job(directory)
        if held is None or held.get("spec") != wanted or held.get("lease") != lease:
            raise LeaseConflict(lease)
        if self._state(directory) is None:
            self._start(directory)
        deadline = time.monotonic() + self.settings["timeouts"]["handover"]
        while time.monotonic() < deadline:
            state = self._state(directory)
            if state is not None:
                return self._status(directory, held, state)
            time.sleep(0.05)
        raise WorkerError("the job was handed over and has not reported yet", transient=True)

    def poll(self, job: str) -> JobStatus:
        directory, held, state = self._held(job)
        return self._status(directory, held, state)

    def cancel(self, job: str) -> JobStatus:
        directory, held, state = self._held(job)
        if state.get("state") == "running":
            try:
                (directory / jobs.CANCEL).touch()
            except OSError as exc:
                raise WorkerError(f"the stop could not be recorded: {exc.strerror}") from None
            # The runner sees the request at its next poll. Give it that long.
            deadline = time.monotonic() + 2 * self.settings["poll_seconds"] + 1.0
            while time.monotonic() < deadline:
                state = self._state(directory) or state
                if state.get("state") != "running":
                    break
                time.sleep(0.1)
        return self._status(directory, held, state)

    def details(self, job: str) -> dict[str, Any]:
        """What the run of a job recorded about itself: its run, its thread count and its seed."""
        _, _, state = self._held(job)
        found = state.get("provenance")
        threads = found.get("threads") if isinstance(found, Mapping) else None
        seed = state.get("seed")
        return {
            "run": state.get("run"),
            "threads": threads if isinstance(threads, int) else None,
            "seed": seed if isinstance(seed, int) and not isinstance(seed, bool) else None,
        }

    def read(self, attempt: str, target: str) -> str:
        for path in sorted(self.jobs.glob(f"*/{jobs.JOB}")):
            try:
                job = jobs.load(path)
                state = jobs.load(path.parent / jobs.STATE)
            except (OSError, ValueError):
                continue
            if not job or not state or state.get("state") != "succeeded":
                continue
            if job.get("record", {}).get("attempt") != attempt:
                continue
            try:
                index = jobs.load(path.parent / jobs.REPORTS / "index.json") or {}
                name = index.get(target)
                if not isinstance(name, str) or os.sep in name:
                    break
                return (path.parent / jobs.REPORTS / name).read_text(encoding="utf-8")
            except (OSError, ValueError):
                break
        raise WorkerError(f"no report {target} for {attempt}", transient=False)

    def artifact(self, digest: str) -> bytes | None:
        """The bytes of an artifact a report of this worker names, or None if none are kept."""
        return read_artifact(self.root / "artifacts" / "sha256", digest)

    # -- the regrade capability (pilot.workers.base.Regrader) ----------------

    def regrade_refusal(self, attempt: str, report: Mapping[str, Any], level: str) -> str | None:
        """Why the attempt's checks cannot be run again at ``level``. None if they can."""
        return again.refusal(self, attempt, report, level)

    def regrade(self, attempt: str, report: Mapping[str, Any], level: str) -> Regrade:
        """Run the attempt's checks again in a new server process (``regrade`` beside this)."""
        return again.regrade(self, attempt, report, level)

    # -- job directories ----------------------------------------------------

    def _directory(self, lease: str) -> Path:
        if not is_id(lease):
            raise WorkerError("the lease is not an identifier", transient=False)
        return self.jobs / lease

    def _job(self, directory: Path) -> dict[str, Any] | None:
        try:
            return jobs.load(directory / jobs.JOB)
        except (OSError, ValueError) as exc:
            raise WorkerError(f"the job record of {directory.name} cannot be read: {exc}") from None

    def _state(self, directory: Path) -> dict[str, Any] | None:
        try:
            return jobs.load(directory / jobs.STATE)
        except (OSError, ValueError) as exc:
            raise WorkerError(f"the state of {directory.name} cannot be read: {exc}") from None

    def _held(self, job: str) -> tuple[Path, dict[str, Any], dict[str, Any]]:
        lease = jobs.lease_of(job) if isinstance(job, str) else None
        if lease is None or not is_id(lease):
            raise WorkerError(f"no such job: {job}", transient=False)
        directory = self.jobs / lease
        held = self._job(directory)
        state = self._state(directory)
        if held is None or state is None:
            raise WorkerError(f"no such job: {job}", transient=False)
        return directory, held, state

    def _void(self, directory: Path, job: Mapping[str, Any], detail: str) -> dict[str, Any]:
        """Take a lease nobody reported on, so that nothing can start under it later."""
        state = {
            "job": job["job"],
            "lease": job["lease"],
            "spec": job["spec"],
            "state": "failed",
            "code": "infrastructure.worker_lost",
            "transient": True,
            "detail": detail,
            "by": "worker",
        }
        try:
            created = jobs.create(directory / jobs.STATE, state)
        except OSError as exc:
            raise WorkerError(f"the lease could not be voided: {exc.strerror}") from None
        if created:
            return state
        found = self._state(directory)  # the runner got there first after all
        if found is None:
            raise WorkerError(f"the state of {directory.name} cannot be read")
        return found

    def _status(self, directory: Path, job: Mapping[str, Any], state: dict[str, Any]) -> JobStatus:
        if state.get("state") == "running" and not self._alive(state):
            state = self._lost(directory, state)
        elif state.get("state") != "running" and state.get("tools") == "unknown":
            state = self._confirm(directory, state)
        report = None
        if state.get("state") == "succeeded":
            try:
                report = jobs.load(directory / jobs.REPORT)
            except (OSError, ValueError):
                report = None
        costs = {}
        wall = state.get("wall_seconds")
        if state.get("by") != "worker" and isinstance(wall, int | float):
            costs["wall_seconds"] = float(wall)
        return JobStatus(
            job=state.get("job"),  # type: ignore[arg-type]
            lease=state.get("lease"),  # type: ignore[arg-type]
            spec=state.get("spec"),  # type: ignore[arg-type]
            state=state.get("state"),  # type: ignore[arg-type]
            report=report,
            code=state.get("code"),
            transient=bool(state.get("transient", False)),
            costs=costs,
            exit_code=None,
        )

    @staticmethod
    def _alive(record: Mapping[str, Any]) -> bool:
        """Whether the process a record names is running. Not knowing is an error, not a no."""
        try:
            return jobs.same_process(record.get("pid"), record.get("started"))
        except jobs.Unknown as exc:
            raise WorkerError(f"whether the job is still running is not known: {exc}") from None

    def _lost(self, directory: Path, state: dict[str, Any]) -> dict[str, Any]:
        """The runner of a running job is gone. End what it left and say the job is lost.

        All of it happens under the job's lock, and the runner writes under
        the same lock only while the state is still its own. So the state
        written here is final even if the runner turns out to be alive: at its
        next write it finds the job taken, ends its server and stops.

        The job is said to be lost only once its server and its tool
        containers are known to be gone. A lost job is retried, and a retry
        must never start beside tools of the run it replaces. While that is
        not known, nothing is recorded and the caller is told to ask again:
        the job stays what it was, a running job whose runner is gone.
        """
        try:
            with jobs.locked(directory):
                fresh = self._state(directory) or state
                if fresh.get("state") != "running":
                    return fresh  # it finished between the two reads
                if self._alive(fresh):
                    return fresh  # another runner state than the one first read; it is alive
                server = fresh.get("server")
                if isinstance(server, Mapping) and self._alive(server):
                    with contextlib.suppress(ProcessLookupError, PermissionError, TypeError):
                        os.killpg(server["pid"], 9)
                    deadline = time.monotonic() + 5.0
                    while self._alive(server):
                        if time.monotonic() > deadline:
                            raise WorkerError(
                                "the server of a lost job has not ended; ask again",
                                transient=True,
                            )
                        time.sleep(0.05)
                self._ended(directory)
                fresh = dict(fresh)
                fresh.update(
                    state="failed",
                    code="infrastructure.worker_lost",
                    transient=True,
                    detail="the runner of the job is gone",
                    tools="ended",
                )
                jobs.replace(directory / jobs.STATE, fresh)
                return fresh
        except OSError as exc:
            raise WorkerError(f"the lost job could not be recorded: {exc.strerror}") from None

    @staticmethod
    def _ended(directory: Path) -> None:
        """End the tool containers of a job's run, or say that this is not known to be done."""
        try:
            jobs.end_containers(directory / jobs.RUN)
        except jobs.Unknown as exc:
            raise WorkerError(
                f"whether the tools of the job have stopped is not known ({exc}); ask again",
                transient=True,
            ) from None

    def _confirm(self, directory: Path, state: dict[str, Any]) -> dict[str, Any]:
        """A job ended while its runner could not see its tool containers gone. See to it now.

        Until that is known the job's end is not handed on: whoever asks is
        told to ask again.
        """
        try:
            with jobs.locked(directory):
                fresh = self._state(directory) or state
                if fresh.get("state") == "running" or fresh.get("tools") != "unknown":
                    return fresh
                self._ended(directory)
                fresh = dict(fresh)
                fresh["tools"] = "ended"
                jobs.replace(directory / jobs.STATE, fresh)
                return fresh
        except OSError as exc:
            raise WorkerError(f"the job's end could not be recorded: {exc.strerror}") from None

    def _start(self, directory: Path) -> None:
        try:
            subprocess.run(
                [sys.executable, "-m", "pilot.workers.sipath.runner", str(directory)],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=30,
                check=True,
                env=self._runner_env(),
            )
        except (OSError, subprocess.SubprocessError) as exc:
            raise WorkerError(f"the job runner could not be started: {exc}") from None

    @staticmethod
    def _runner_env() -> dict[str, str]:
        env = {name: os.environ[name] for name in INHERITED if name in os.environ}
        env["PYTHONPATH"] = os.pathsep.join(path for path in sys.path if path)
        return env

    # -- planning and the probe ---------------------------------------------

    def _plan(self, spec: JobSpec) -> dict[str, Any]:
        probe = self._probed()
        settings = self.settings
        try:
            parameters = mapping.step_parameters(
                spec.config, spec.seed, settings["seed_parameters"]
            )
        except mapping.PlanError as exc:
            raise WorkerError(str(exc), transient=False) from None
        steps = probe["steps"]
        missing = sorted(set(parameters) - set(steps))
        if missing:
            raise WorkerError(f"the job sets a step that is not run: {missing}", transient=False)
        return {
            "server": settings["server"],
            "env": settings["env"],
            "design": settings["design"],
            "flow": probe["flow"],
            "steps": steps,
            "parameters": parameters,
            "seed_parameters": settings["seed_parameters"],
            "expect": probe["provenance"],
            "inputs": probe["inputs"],
            "task": {
                member: self.manifest["task"][member]
                for member in ("source", "constraints", "workloads")
            },
            "mode": settings["mode"],
            "workload": settings["workload"],
            "power_corner": settings["power_corner"],
            "min_activity_coverage": settings["min_activity_coverage"],
            "poll_seconds": settings["poll_seconds"],
            "timeouts": settings["timeouts"],
            "artifacts": str(self.root / "artifacts" / "sha256"),
        }

    def _probed(self) -> dict[str, Any]:
        if self._probe is None:
            self._probe = self._run_probe()
        return self._probe

    def _run_probe(self) -> dict[str, Any]:
        settings = self.settings
        parent = self.root / "preflight"
        try:
            parent.mkdir(parents=True, exist_ok=True)
            directory = Path(tempfile.mkdtemp(dir=parent, prefix="probe-"))
        except OSError as exc:
            raise WorkerError(f"the probe directory could not be made: {exc.strerror}") from None
        client = McpClient(settings["server"], directory, settings["env"], directory / "server.log")
        run_dir = directory / jobs.RUN
        ended = False
        try:
            found = self._probe_with(client, run_dir)
        except McpError as exc:
            raise WorkerError(f"SiPath's MCP server: {exc}", transient=exc.transient) from None
        except (OSError, ValueError) as exc:
            raise WorkerError(f"the probe failed: {exc}") from None
        finally:
            with contextlib.suppress(Exception):
                client.close()
            with contextlib.suppress(jobs.Unknown):
                jobs.end_containers(run_dir)
                ended = True
            shutil.rmtree(directory, ignore_errors=True)
        if not ended:
            # The probe ran a tool. Jobs are not started beside one that may still run.
            raise WorkerError(
                "whether the probe's tools have stopped is not known; try again", transient=True
            )
        return found

    def _stop_probe(self, client: McpClient, job: str) -> None:
        """Ask SiPath to stop the probe's job. The caller ends the server and its tools."""
        with contextlib.suppress(McpError):
            client.call("cancel_job", {"job_id": job}, self.settings["timeouts"]["cancel"])

    def _probe_with(self, client: McpClient, run_dir: Path) -> dict[str, Any]:
        settings = self.settings
        client.start(settings["timeouts"]["start"])
        offered = {tool.get("name") for tool in client.tools()}
        lacking = sorted(set(REQUIRED_TOOLS) - offered)
        if lacking:
            raise WorkerError(f"the MCP server lacks the tools {lacking}", transient=False)
        call = settings["timeouts"]["call"]
        design = settings["design"]
        if not os.path.isabs(design):
            listed = client.call("list_designs", {}, call)
            known = listed.get("designs") if isinstance(listed, Mapping) else None
            if not isinstance(known, Mapping) or design not in known:
                raise WorkerError(
                    "SiPath lists no design of the name that 'design' gives", transient=False
                )
        opened = client.call("open_run", {"design": design, "workdir": str(run_dir)}, call)
        if not isinstance(opened, Mapping) or not isinstance(opened.get("run_id"), str):
            raise WorkerError("open_run returned no run", transient=False)
        flow = flow_names(opened)
        if not flow:
            raise WorkerError("the design has no flow", transient=False)
        through = settings["through"]
        if through is not None and through not in flow:
            raise WorkerError(
                "the design's flow has no step of the name that 'through' gives", transient=False
            )
        steps = flow[: flow.index(through) + 1] if through else list(flow)
        schemas = client.call("describe_step", {}, call)
        problems = mapping.knob_problems(
            self.manifest["platform"]["knobs"],
            settings["seed_parameters"],
            schemas if isinstance(schemas, Mapping) else {},
            steps,
        )
        if problems:
            raise WorkerError("; ".join(problems), transient=False)
        run = opened["run_id"]
        started = client.call(
            "run_step", {"run_id": run, "step": flow[0], "background": True}, call
        )
        job = started.get("job_id") if isinstance(started, Mapping) else None
        if not isinstance(job, str):
            raise WorkerError("run_step started no job", transient=False)
        # The probe's limit is a moment on this clock. No wait is asked to
        # run past it and the clock is read again on waking, as the engine
        # times a job: the status asked for on reaching the limit is the last
        # that can end the probe in time, and a worker that wakes later than
        # the engine's allowance asks no more. Every answer must be about the
        # job that was started, as the runner requires of a job's.
        deadline, last = time.monotonic() + settings["timeouts"]["probe"], False
        while True:
            status = client.call("job_status", {"job_id": job}, call)
            about = (
                (status.get("id"), status.get("run_id"), status.get("kind"))
                if isinstance(status, Mapping)
                else None
            )
            if about != (job, run, f"run_step {flow[0]}"):
                self._stop_probe(client, job)
                raise WorkerError(
                    "job_status did not answer about the probe's own job, run and step",
                    transient=False,
                )
            state = status.get("status")
            if state != "running":
                break
            now = time.monotonic()
            if not last and now < deadline:
                time.sleep(min(settings["poll_seconds"], deadline - now))
                now = time.monotonic()
                last = now >= deadline
                if now <= deadline + WAKE_GRACE:
                    continue
            self._stop_probe(client, job)
            raise WorkerError("the probe step did not finish in time")
        if state != "done":
            raise WorkerError(f"the probe step ended '{state}'", transient=False)
        with contextlib.suppress(McpError):
            client.call("close_run", {"run_id": run}, call)
        graph = jobs.load(run_dir / "graph.json")
        if graph is None:
            raise WorkerError("the probe run recorded no graph", transient=False)
        found = provenance_of(graph)
        if found["runtime"] != "docker":
            raise WorkerError("only SiPath's Docker runtime is supported", transient=False)
        if found["pdk_match"] is not True:
            raise WorkerError(mapping.PDK_UNCONFIRMED, transient=False)
        if found["threads"] != settings["threads"]:
            raise WorkerError(
                "SiPath did not run with the configured thread count", transient=False
            )
        # What SiPath resolved the design from must be what the task froze. A
        # worker pointed at another design, or at an edited file under the
        # same name, is refused here and again on every job.
        inputs = mapping.inputs_of(graph)
        unfounded = mapping.source_problems(self.manifest["task"], inputs)
        if unfounded:
            raise NotThisCampaign(
                "the design SiPath opens is not the task's: " + "; ".join(unfounded)
            )
        # The platform SiPath resolved the design for must be the one the
        # manifest freezes: the PDK, its release, the decks and the files of
        # each library and of the extraction rules. A fixture of another
        # platform is refused here, as is a profile whose files have changed.
        unbound = binding.platform_problems(
            self.manifest["platform"], graph, settings["platform_files"]
        )
        if unbound:
            raise NotThisCampaign(
                "the platform SiPath resolves is not the manifest's: " + "; ".join(unbound)
            )
        return {
            "provenance": found,
            "inputs": inputs,
            "flow": flow,
            "steps": steps,
            "openroad": str(opened.get("openroad"))[:200],
            "protocol": client.protocol,
        }
