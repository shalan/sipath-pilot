# SPDX-License-Identifier: Apache-2.0
"""Commands that run, resume, inspect and cancel a campaign, and qualify a policy."""

from __future__ import annotations

import argparse
import contextlib
import json
import os
import shutil
import sys
import tempfile
from collections import Counter
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from pilot.canonical import FormatError, digest, strict_loads
from pilot.conformance import run_conformance
from pilot.contracts import check_record
from pilot.contracts.manifest import execution_mismatch
from pilot.controller.clock import MAX_POLL_SECONDS, interval_problem
from pilot.controller.engine import Engine, EngineError, PreflightFailed, freeze, unmetered_limit
from pilot.controller.state import LedgerError, State, replay
from pilot.controller.store import LEDGER_FILE, CampaignStore, StoreError
from pilot.evaluation import calibrate
from pilot.workers.base import NotThisCampaign, SettingsError, Worker, WorkerError
from pilot.workers.sim import SimWorker
from pilot.workers.sipath import SiPathWorker

EXIT_OK = 0
EXIT_INVALID = 1
EXIT_USAGE = 2
EXIT_PREFLIGHT = 3
EXIT_STOPPED = 4

BINDING = "run.json"
CANCEL = "cancel.request"
CALIBRATION = "calibration.json"


def _fail(message: str, status: int) -> int:
    print(message, file=sys.stderr)
    return status


def _policy_argv(words: list[str]) -> list[str]:
    """The policy command, with program and file arguments made absolute.

    A policy runs in its own empty directory, so a path relative to where
    ``pilot`` was invoked would not resolve there. A path is made absolute
    without following symbolic links: the interpreter of a virtual
    environment is a link to the base interpreter, and following it would
    run the policy outside the environment the operator chose.
    """
    out = []
    for index, word in enumerate(words):
        if word and Path(word).exists():  # an empty argument is an argument, not this directory
            out.append(os.path.abspath(word))
        elif index == 0 and (found := shutil.which(word)):
            out.append(found)
        else:
            out.append(word)
    return out


WORKERS = {"sim": SimWorker, "sipath": SiPathWorker}


def _policy_problem(policy: Any) -> str | None:
    """Why these words cannot be started as a policy command. None if they can be tried.

    Told from the words alone, so before anything is started: the command
    is a list of words, its first word names the program and so is not
    empty, and no word holds a NUL character, which no argument of a
    process can. A later word may be empty. Whether the program exists and
    whether it speaks the protocol is found out by starting it, and is
    reported as that. The answer completes a sentence whose subject the
    caller names, and repeats none of the words.
    """
    if not (isinstance(policy, list) and policy and all(isinstance(word, str) for word in policy)):
        return "must be the policy command, a list of words"
    if not policy[0]:
        return "must be the policy command, and its first word, the program, is empty"
    if any("\0" in word for word in policy):
        return "must be the policy command, and one of its words holds a NUL character"
    return None


def _worker(root: Path, store: CampaignStore, binding: dict[str, Any]) -> Worker:
    kind = binding["worker"].get("kind", "sim")
    if kind not in WORKERS:
        raise SettingsError(f"the worker kind must be one of {', '.join(sorted(WORKERS))}")
    return WORKERS[kind](root / "worker", store.manifest, binding["worker"]["config"])


def _execute(
    root: Path,
    store: CampaignStore,
    binding: dict[str, Any],
    report: dict[str, Any] | None = None,
) -> int:
    """Run the campaign in ``store`` as ``binding`` says, and close the store.

    ``binding`` is the one the caller checked. It is not read again from the
    directory, so what was checked is what runs. The store is closed however
    this ends, also when the worker or the engine cannot be made.

    ``report`` is the calibration report the caller validated for this
    campaign, or None if the campaign runs without one. Whether one is
    needed is the caller's to decide, from the manifest and the worker kind,
    and never from whether a file happens to be there when this runs. With a
    report, the worker made here is held to it before the engine starts, and
    the campaign's copy must still be that report.
    """
    try:
        problem = interval_problem(binding.get("poll_interval", 0.5))
        if problem:
            # Whoever called: nothing is run at an interval that cannot be
            # slept, and the worker is not made to find that out.
            return _fail(f'{root}: "poll_interval" {problem}', EXIT_USAGE)
        try:
            worker = _worker(root, store, binding)
            engine = Engine(
                store,
                worker,
                binding["policy"],
                cancelled=(root / CANCEL).exists,
                poll_interval=binding.get("poll_interval", 0.5),
            )
        except (ValueError, TypeError, KeyError, AttributeError) as exc:
            # The settings saved with the campaign, since ``run`` refuses
            # unusable ones before it creates anything. The worker is made
            # before the engine reads or writes: no job, no event.
            return _fail(
                f"{root}: the worker's settings cannot be used: {_unusable(exc)}. No job was "
                f"started; correct them in {BINDING}, then run 'pilot resume'",
                EXIT_USAGE,
            )
        except EngineError as exc:
            # Refused by the engine before it read or wrote anything.
            return _fail(f"{root}: the campaign cannot be run as it was started: {exc}", EXIT_USAGE)
        if report is not None:
            # The worker that is about to run the campaign is the one held to
            # the report, not another made for the purpose: what it states
            # here is what every job of it is then compared with. The report
            # is the one the caller validated. The campaign's copy is read
            # once more only to see that it is still there and still that
            # report: a campaign must not go on beside a copy that has been
            # taken away or exchanged while the worker was being made.
            kept = root / CALIBRATION
            kind = binding["worker"].get("kind", "sim")
            fault = _copy_fault(kept, report) or _setup_fault(store.manifest, report, kind, worker)
            if fault:
                return _fail(f"{kept}: {fault}", EXIT_PREFLIGHT)
        state = engine.run()
        _summary(state, store, sys.stdout)
    except PreflightFailed as exc:
        return _fail(f"refused: {exc}", EXIT_PREFLIGHT)
    except (EngineError, StoreError, LedgerError) as exc:
        return _fail(f"stopped: {exc}\nthe ledger is intact; run 'pilot resume'", EXIT_STOPPED)
    except KeyboardInterrupt:
        return _fail("interrupted; run 'pilot resume' to continue", 130)
    finally:
        store.close()
    return EXIT_OK


def _command(words: list[str]) -> tuple[list[str], str | None]:
    """The policy command given after ``--``, and why it cannot be used."""
    if not words:
        return [], "give the policy command after '--'"
    problem = _policy_problem(list(words))
    if problem:
        return [], f"what follows '--' {problem}"
    return _policy_argv(words), None


def _run(args: argparse.Namespace) -> int:
    policy, problem = _command(args.policy)
    if problem:
        return _fail(problem, EXIT_USAGE)
    try:
        manifest = strict_loads(Path(args.manifest).read_bytes())
    except OSError as exc:
        return _fail(f"{args.manifest}: cannot read: {exc.strerror}", EXIT_USAGE)
    except FormatError as exc:
        return _fail(f"{args.manifest}: {exc}", EXIT_INVALID)
    issues = check_record(manifest, "pilot.campaign/v1")
    if issues:
        for issue in issues:
            print(
                f"{args.manifest}: {issue.code} at {issue.pointer or '/'}: {issue.message}",
                file=sys.stderr,
            )
        return EXIT_INVALID
    config: dict[str, Any] = {}
    if args.worker_config:
        try:
            config = strict_loads(Path(args.worker_config).read_bytes())
        except (OSError, FormatError) as exc:
            return _fail(f"{args.worker_config}: {exc}", EXIT_USAGE)
    problem = interval_problem(args.poll_interval)
    if problem:
        # Before the directory exists: the first wait comes after work was recorded.
        return _fail(f"--poll-interval {problem}", EXIT_USAGE)
    refusal = _worker_fault(args.worker, manifest, config)
    if refusal:
        return _fail(*refusal)
    root = Path(args.dir)
    seed = args.seed if args.seed is not None else manifest["measurement"]["seeds"][0]
    binding = {
        "policy": policy,
        "worker": {"kind": args.worker, "config": config},
        "poll_interval": args.poll_interval,
    }
    # The binding is checked as the file it will be, before anything exists:
    # what ``resume`` could not read back must never be written.
    saved, problem = _as_saved(binding)
    if problem:
        return _fail(problem, EXIT_USAGE)
    if (
        not args.calibration
        and args.worker != "sim"
        and manifest["task"]["tolerance_report"] is not None
    ):
        # A tolerance nobody can check is a claim. With a real tool it must be shown.
        return _fail(
            "the task cites a tolerance report; give it with --calibration", EXIT_PREFLIGHT
        )
    # With a real tool, the worker is asked before anything exists whether it
    # can run this campaign: its probe holds the design and the platform to
    # the manifest, and its environment must be the one the manifest declares.
    report, refusal = _admission(args.calibration, manifest, args.worker, config)
    if refusal:
        return _fail(refusal, EXIT_PREFLIGHT)
    if report is not None:
        # So that a later resume knows a report belongs to this campaign,
        # whatever worker it runs on and whatever is left in the directory.
        binding["calibration"] = digest(report)
        saved, problem = _as_saved(binding)
        if problem:
            return _fail(problem, EXIT_USAGE)
    store = None
    try:
        store = CampaignStore.create(root, manifest)
        (root / BINDING).write_text(saved, encoding="utf-8")
        if report is not None:
            text = json.dumps(report, indent=2) + "\n"
            (root / CALIBRATION).write_text(text, encoding="utf-8")
        freeze(store, seed)
    except (StoreError, EngineError, ValueError, OSError) as exc:
        if store is not None:
            store.close()
        return _fail(f"cannot start the campaign: {exc}", EXIT_USAGE)
    return _execute(root, store, binding, report)


def _worker_fault(kind: str, manifest: dict[str, Any], config: Any) -> tuple[str, int] | None:
    """Why a campaign cannot run on this worker with these settings, before it is created.

    Everything that can be refused without running anything is refused here,
    so that a refusal never leaves a frozen campaign directory behind.
    """
    if not isinstance(config, dict):
        return "the worker's settings are not an object", EXIT_USAGE
    try:
        with tempfile.TemporaryDirectory() as scratch:
            WORKERS[kind](Path(scratch) / "worker", manifest, config)
    except (ValueError, TypeError) as exc:
        return f"the worker's settings cannot be used: {_unusable(exc)}", EXIT_USAGE
    unmetered = unmetered_limit(WORKERS[kind], manifest)
    if unmetered:
        return unmetered, EXIT_PREFLIGHT
    return None


def _unusable(exc: Exception) -> str:
    """What to say of settings a worker refused, without repeating any of them.

    A worker's own refusal names the setting and what is expected of it and
    nothing that was supplied. Any other exception may carry a supplied
    value in its text, so its text is not shown.
    """
    if isinstance(exc, SettingsError):
        return str(exc)
    return "they are not settings this worker can read"


WORKER_SHAPE = (
    f'"worker" in {BINDING} must be an object that holds the worker\'s settings as an '
    'object under "config"'
)


def _binding_problem(binding: dict[str, Any]) -> str | None:
    """Why a saved binding cannot be used, as far as the binding alone shows it.

    The interval comes first and keeps its own words. What the worker's
    settings must be is the worker's to say, once the manifest is at hand.
    Here they must be an object: ``null`` in the file is not "no settings",
    which only a caller of the worker's constructor can say.
    """
    problem = interval_problem(binding.get("poll_interval", 0.5))
    if problem:
        return f'"poll_interval" in {BINDING} {problem}'
    problem = _policy_problem(binding.get("policy"))
    if problem:
        return f'"policy" in {BINDING} {problem}'
    worker = binding.get("worker")
    if not isinstance(worker, dict) or not isinstance(worker.get("config"), dict):
        return f"the worker's settings cannot be used: {WORKER_SHAPE}"
    kind = worker.get("kind", "sim")
    if not isinstance(kind, str) or kind not in WORKERS:
        return (
            f'the worker\'s settings cannot be used: "kind" of "worker" in {BINDING} names '
            "no worker of this version"
        )
    return None


def _as_saved(binding: dict[str, Any]) -> tuple[str, str | None]:
    """The text ``run`` saves a binding as, and why ``resume`` could not use it.

    The settings file was read by the strict rules as a document of its own.
    In ``run.json`` it stands two levels down, so settings that were just
    shallow enough by themselves are too deep there, and a policy word can
    hold what JSON text cannot carry. So the whole binding is written and
    read back with the reader ``resume`` uses, and must come back as it
    went in.
    """
    try:
        text = json.dumps(binding, indent=2) + "\n"
    except (ValueError, TypeError, RecursionError):
        return "", f"cannot start the campaign: {BINDING} could not be written. Nothing was created"
    again, problem = _read(text.encode("utf-8"), "would not be strict JSON")
    if problem is None and again != binding:
        problem = f"{BINDING} would not read back as it was written"
    if problem is None:
        return text, None
    hint = ""
    if "nesting is too deep" in problem:
        hint = (
            f" The worker's settings are saved two levels down in {BINDING}, which is read "
            "by the same strict rules as the settings file: settings nested to the limit of "
            "those rules by themselves are nested too deeply there."
        )
    return text, (
        f"cannot start the campaign: as it would be saved for 'pilot resume', {problem}. "
        f"Nothing was created.{hint}"
    )


def _saved(root: Path) -> tuple[dict[str, Any], str | None]:
    """The binding ``run`` saved, and why it cannot be used. Read once, and strictly.

    The file is read as ``run`` reads a settings file: a repeated key, a
    number that is not finite or beyond 2**53 - 1 and text that is not JSON
    are refused, because each of them reads differently to different
    readers. Nothing is taken from a file that is refused. A file that is
    not there gives an empty binding and no fault: that directory is
    reported as not started here, once the ledger has been looked at.

    One exception keeps an older diagnostic. A saved interval written as a
    number no strict reader accepts (``NaN``, ``1e999``) is still reported
    as an unusable interval, which is what it is.
    """
    try:
        data = (root / BINDING).read_bytes()
    except FileNotFoundError:
        return {}, None
    except OSError as exc:
        return {}, f"{BINDING} cannot be read: {exc.strerror}"
    return _read(data)


def _read(
    data: bytes, said: str = "is not the strict JSON that 'pilot run' wrote"
) -> tuple[dict[str, Any], str | None]:
    """A binding from the bytes of ``run.json``, and why it cannot be used.

    ``said`` is what is said of bytes the strict reader refuses.
    """
    try:
        binding = strict_loads(data)
    except FormatError as exc:
        try:
            loose = json.loads(data)
        except (ValueError, RecursionError):
            loose = None
        if isinstance(loose, dict):
            problem = interval_problem(loose.get("poll_interval", 0.5))
            if problem:
                return {}, f'"poll_interval" in {BINDING} {problem}'
        return {}, f"{BINDING} {said} ({exc})"
    if not isinstance(binding, dict):
        return {}, f"{BINDING} must hold an object"
    return binding, _binding_problem(binding)


def _binding(root: Path) -> dict[str, Any]:
    """What ``run`` saved for ``resume``. Empty if it is missing or unreadable."""
    try:
        binding = json.loads((root / BINDING).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return binding if isinstance(binding, dict) else {}


def _open(directory: str) -> tuple[Path, CampaignStore, dict[str, Any]]:
    root = Path(directory)
    store = CampaignStore.open(root)
    return root, store, _binding(root)


def _resume(args: argparse.Namespace) -> int:
    root = Path(args.dir)
    # run.json is read once, here. This copy is the one that is checked and
    # the one the campaign runs with: a file that changes while the ledger is
    # opened changes nothing about this run.
    binding, problem = _saved(root)
    # Everything the file alone shows is checked before the ledger is opened,
    # the worker made or the policy started: that it is strict JSON, the
    # interval, the policy command and that the worker's settings are an
    # object. A directory that holds no ledger is reported as that, below.
    if problem and (root / LEDGER_FILE).is_file():
        return _fail(
            f"{args.dir}: {problem}. Nothing was started or "
            "changed; correct the value in that file, then run 'pilot resume' again",
            EXIT_USAGE,
        )
    try:
        store = CampaignStore.open(root)
    except StoreError as exc:
        return _fail(f"{args.dir}: {exc}", EXIT_INVALID)
    if not binding:
        store.close()
        return _fail(f"{args.dir}: no {BINDING}; the campaign was not started here", EXIT_USAGE)
    # The binding was checked above: its worker is an object, of a kind this
    # version has, with its settings as an object. What the settings
    # themselves must be needs the manifest, which is in the ledger.
    # ``_execute`` makes the worker, which checks them, before the engine
    # reads or writes anything.
    kind = binding["worker"].get("kind", "sim")
    cited = store.manifest["task"]["tolerance_report"] is not None
    kept = root / CALIBRATION
    report = None
    # Whether a report is needed follows from how the campaign was started
    # and what its task cites, not from what is in the directory now.
    if kept.exists() or binding.get("calibration") is not None or (kind != "sim" and cited):
        # The report is checked again on every resume, before anything is
        # asked of the worker or appended to the ledger. With a real tool a
        # cited report that is no longer here is a tolerance nobody can check.
        if not kept.exists():
            fault: str | None = GONE
        else:
            # What can be told without the worker. The worker's own setup is
            # held to the report by the worker that resumes, before it runs.
            report, fault = _report(kept, store.manifest, kind)
            if fault is None and binding.get("calibration") not in (None, digest(report)):
                fault = "is not the report the campaign was started with"
        if fault:
            store.close()
            return _fail(f"{kept}: {fault}", EXIT_PREFLIGHT)
    return _execute(root, store, binding, report)


def _report(
    path: Path, manifest: dict[str, Any], worker: str
) -> tuple[dict[str, Any] | None, str | None]:
    """Read a calibration report and say why it does not stand behind the manifest."""
    try:
        report = strict_loads(path.read_bytes())
    except (OSError, FormatError) as exc:
        return None, f"cannot be read: {exc}"
    issues = check_record(report, calibrate.SCHEMA)
    if issues:
        return None, f"is not a valid report: {issues[0].code} at {issues[0].pointer or '/'}"
    problems = calibrate.binding_problems(manifest, report, worker)
    return report, "; ".join(problems) or None


GONE = (
    "the task cites a tolerance report and the campaign's copy of it is gone; "
    "put the report back to resume"
)


def _copy_fault(kept: Path, report: dict[str, Any]) -> str | None:
    """Why the campaign's copy is no longer the validated report. None if it still is."""
    try:
        found = strict_loads(kept.read_bytes())
    except FileNotFoundError:
        return GONE
    except (OSError, FormatError) as exc:
        return f"cannot be read: {exc}"
    if digest(found) != digest(report):
        return "is not the report that was checked for this campaign"
    return None


def _setup_fault(
    manifest: dict[str, Any], report: dict[str, Any], kind: str, worker: Worker
) -> str | None:
    """Why this worker may not run a campaign that cites this report. None if it may.

    The worker is asked what its results depend on beyond the manifest: the
    settings that change a result and the inputs its tool resolves. The
    report must have been measured with the same. For SiPath that takes the
    worker's probe run.
    """
    try:
        setup = calibrate.setup_of(worker)
    except (WorkerError, ValueError, TypeError, OSError) as exc:
        return f"what the worker's results depend on could not be established: {exc}"
    return "; ".join(calibrate.binding_problems(manifest, report, kind, setup)) or None


def _unadmitted(manifest: dict[str, Any], worker: Worker) -> str | None:
    """Why a worker that runs a real tool cannot run this campaign. None if it can.

    The worker is asked for its environment, which for SiPath takes its probe
    run: the probe refuses a design source that is not the task's and a
    platform that is not the manifest's, in name, release or content. What the
    worker then states must be what the manifest declares: the tool image,
    SiPath's version and code, the PDK and its release, the threads and the
    architecture. The members that differ are
    named, and no value of either side is repeated.

    Only what shows that no run here could be the manifest's is refused. A
    worker that could not be asked (a server that does not start, a design it
    does not find) is a fault of the run: the campaign is created, the fault
    is told where the run meets it, and the campaign can be resumed.
    """
    try:
        effective = worker.environment()
    except NotThisCampaign as exc:
        return f"refused: the worker cannot run this campaign: {exc}. Nothing was created"
    except WorkerError:
        return None
    mismatch = execution_mismatch(manifest["execution"], effective)
    if mismatch:
        return (
            "refused: the worker's environment is not the one the manifest declares. It "
            f"differs in {', '.join(mismatch)}. Nothing was created"
        )
    return None


def _admission(
    calibration: str | None, manifest: dict[str, Any], worker: str, config: Any
) -> tuple[dict[str, Any] | None, str | None]:
    """Whether a campaign can start on this worker, told before the campaign exists.

    Returns the calibration report, if one was given, and why the campaign
    is refused, if it is. A worker is made in a directory of its own, which
    is removed again. With a real tool it is asked whether it can run the
    campaign at all (``_unadmitted``); with a report it is asked for its
    setup, which the report must have been measured with. This is the early
    refusal that leaves nothing behind. It does not admit the campaign: the
    worker that runs it is held to all of it again when it is made.

    The simulation runs nothing and states the environment its manifest
    declares unless it is set up to state another, which is then recorded as
    the preflight of the campaign. It is not asked here.
    """
    report = None
    if calibration:
        report, fault = _report(Path(calibration), manifest, worker)
        if report is None or fault:
            return report, f"{calibration}: {fault}"
    elif worker == "sim":
        return None, None
    try:
        with tempfile.TemporaryDirectory() as scratch:
            made = WORKERS[worker](Path(scratch) / "worker", manifest, config)
            if worker != "sim":
                refusal = _unadmitted(manifest, made)
                if refusal:
                    return report, refusal
            if report is not None:
                fault = _setup_fault(manifest, report, worker, made)
                if fault:
                    return report, f"{calibration}: {fault}"
    except (ValueError, TypeError, OSError) as exc:
        if report is None:
            return None, (
                "refused: whether the worker can run this campaign could not be established: "
                f"{_unusable(exc)}. Nothing was created"
            )
        return report, (
            f"{calibration}: what the worker's results depend on could not be established: {exc}"
        )
    return report, None


def _write_whole(path: Path, text: str) -> None:
    """Write a file so that it is the old one or the new one, never part of either."""
    handle, name = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.")
    try:
        with os.fdopen(handle, "w", encoding="utf-8") as out:
            out.write(text)
            out.flush()
            os.fsync(out.fileno())
        os.replace(name, path)
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(name)
        raise


def _calibrate(args: argparse.Namespace) -> int:
    try:
        manifest = strict_loads(Path(args.manifest).read_bytes())
        config = strict_loads(Path(args.worker_config).read_bytes()) if args.worker_config else {}
    except (OSError, FormatError) as exc:
        return _fail(f"cannot read: {exc}", EXIT_USAGE)
    issues = check_record(manifest, "pilot.campaign/v1")
    if issues:
        for issue in issues:
            print(f"{issue.code} at {issue.pointer or '/'}: {issue.message}", file=sys.stderr)
        return EXIT_INVALID
    if manifest["task"]["tolerance_report"] is not None:
        return _fail("calibrate a manifest whose task has no tolerance report yet", EXIT_USAGE)
    if not isinstance(config, dict):
        return _fail("the worker's settings are not an object", EXIT_USAGE)
    declared = manifest["execution"]["threads_per_trial"]
    threads = [declared, *(count for count in args.alternative if count != declared)]
    root = Path(args.dir)
    out = Path(args.out) if args.out else root / CALIBRATION

    def settings(count: int) -> dict[str, Any]:
        return {**config, "threads": count} if args.worker == "sipath" else config

    # Everything that can be refused without running anything is refused
    # here, before a directory exists and before a job is made.
    problems = calibrate.prerequisites(manifest)
    unusable = interval_problem(args.poll_interval)
    if unusable:
        problems.append(f"--poll-interval {unusable}")
    plan = None
    try:
        plan = calibrate.plan_of(manifest, threads, args.repeats)
    except calibrate.CalibrationError as exc:
        if str(exc) not in problems:
            problems.append(str(exc))
    if args.out and not out.parent.is_dir():
        problems.append(f"--out: the directory {out.parent} does not exist")
    refused = None
    if not problems:
        try:
            with tempfile.TemporaryDirectory() as scratch:
                for count in threads:
                    tried = WORKERS[args.worker](
                        Path(scratch) / str(count), manifest, settings(count)
                    )
                    if getattr(tried, "seeded", True) is False:
                        problems.append(
                            "the worker sets no parameter from the seed (seed_parameters is "
                            "empty), so a seed range cannot be measured"
                        )
                        break
                    if args.worker != "sim" and count == declared:
                        # With a real tool, the worker is asked before a directory
                        # exists whether what it resolves is the manifest's platform.
                        # Any other fault is told by the run that meets it.
                        try:
                            tried.environment()
                        except NotThisCampaign as exc:
                            refused = str(exc)
                            break
                        except WorkerError:
                            pass
        except (ValueError, TypeError) as exc:
            problems.append(f"the worker's settings cannot be used: {_unusable(exc)}")
    if refused is not None and not problems:
        return _fail(
            f"refused: the worker cannot run this manifest: {refused}. Nothing was created",
            EXIT_PREFLIGHT,
        )
    if problems or plan is None:
        return _fail("cannot calibrate: " + "; ".join(problems), EXIT_USAGE)

    def worker(count: int) -> Worker:
        return WORKERS[args.worker](root / f"threads-{count}", manifest, settings(count))

    # One calibration at a time works in the directory, from before anything
    # in it is read until the report is written. A second one is told so and
    # leaves everything as it is.
    try:
        with calibrate.reserved(root):
            return _calibrated(args, manifest, config, plan, worker, out)
    except calibrate.Busy as exc:
        return _fail(
            f"stopped: {exc}\nrun the same command again when the other one has ended",
            EXIT_STOPPED,
        )
    except calibrate.CalibrationError as exc:
        return _fail(f"stopped: {exc}\nrun the same command again to continue", EXIT_STOPPED)


def _calibrated(
    args: argparse.Namespace,
    manifest: dict[str, Any],
    config: dict[str, Any],
    plan: dict[str, Any],
    worker: Any,
    out: Path,
) -> int:
    """Measure and write the report, for a command that holds the directory."""
    try:
        profiles = calibrate.measure(
            manifest,
            plan,
            worker,
            poll_seconds=args.poll_interval,
            progress=lambda line: print(line, flush=True),
            setup={"worker": args.worker, "config": config},
        )
        created = datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
        report = calibrate.summarize(manifest, plan, profiles, args.worker, {}, created)
    except (calibrate.CalibrationError, WorkerError, ValueError, TypeError, OSError) as exc:
        return _fail(f"stopped: {exc}\nrun the same command again to continue", EXIT_STOPPED)
    except KeyboardInterrupt:
        return _fail("interrupted; run the same command again to continue", 130)
    issues = check_record(report, calibrate.SCHEMA)
    if issues:
        return _fail(f"the report is not valid: {issues[0].code} at {issues[0].pointer}", 1)
    try:
        _write_whole(out, json.dumps(report, indent=2) + "\n")
    except OSError as exc:
        # The runs are kept where they were made. The same command finds them and writes again.
        return _fail(
            f"stopped: the report could not be written to {out}: {exc.strerror}\n"
            "the runs are kept; run the same command again to write it",
            EXIT_STOPPED,
        )
    print(f"report       {out}")
    print(f"digest       {digest(report)}")
    for profile in report["profiles"]:
        noise = profile["log_gain"]
        usable = sum(1 for run in profile["runs"] if run["usable"])
        print(
            f"threads={profile['threads']:<3} usable runs {usable}/{len(profile['runs'])}  "
            f"repeat range {_show(noise['repeat_range'])}  "
            f"seed range {_show(noise['seed_range'])}  "
            f"resolution {_show(noise['resolution'])}  "
            f"gating tolerance {_show(noise['tolerance'])}"
        )
    return EXIT_OK if all(p["log_gain"]["calibrated"] for p in report["profiles"]) else 1


def _show(value: float | None) -> str:
    return "uncalibrated" if value is None else f"{value:.6g}"


def _cancel(args: argparse.Namespace) -> int:
    root = Path(args.dir)
    if not (root / "ledger.sqlite").is_file():
        return _fail(f"{args.dir}: not a campaign directory", EXIT_USAGE)
    (root / CANCEL).write_text("cancel requested by the operator\n", encoding="utf-8")
    print("cancellation requested; a running campaign stops at its next step")
    return EXIT_OK


def describe(state: State, store: CampaignStore) -> dict[str, Any]:
    """A summary of a campaign, from its ledger alone. It holds no measured value."""
    budget = state.budget(store.manifest["task"]["budgets"])
    events = store.events()
    rejections = Counter(e["payload"]["class"] for e in events if e["kind"] == "rejection")
    outcomes = Counter(a.outcome or a.status for a in state.attempts.values())
    if state.closed:
        phase = "nominated"
    elif state.baseline is None:
        phase = "baseline"
    else:
        phase = "search"
    return {
        "campaign": store.campaign,
        "manifest": store.manifest_digest,
        "seed": state.seed,
        "contracts": state.contracts,
        "events": state.count,
        "head": state.head,
        "phase": phase,
        "baseline": state.baseline,
        "incumbent": state.incumbent,
        "nomination": state.nomination,
        "requests": state.requests,
        "attempts": dict(sorted(outcomes.items())),
        "rejections": dict(sorted(rejections.items())),
        "charged": dict(state.charged),
        "reserved": dict(state.reserved),
        "remaining": budget.remaining(),
        "in_flight": [a.attempt for a in state.attempts.values() if a.in_flight],
        "open_request": state.request.request if state.request else None,
    }


def _summary(state: State, store: CampaignStore, out: Any) -> None:
    info = describe(state, store)
    for key in ("campaign", "manifest", "seed"):
        print(f"{key:<12} {info[key]}", file=out)
    print(f"{'contracts':<12} v1 revision {info['contracts']['revision']}", file=out)
    for key in ("events", "head", "phase"):
        print(f"{key:<12} {info[key]}", file=out)
    print(f"{'baseline':<12} {info['baseline'] or '-'}", file=out)
    print(f"{'incumbent':<12} {info['incumbent'] or '-'}", file=out)
    if info["nomination"]:
        nomination = info["nomination"]
        chosen = nomination["attempt"] or "no candidate"
        better = "improves on" if nomination["improved"] else "does not improve on"
        reason = nomination["reason"]
        print(f"{'nomination':<12} {chosen} ({reason}; {better} the baseline)", file=out)
    for key in ("attempts", "rejections", "charged", "remaining"):
        text = ", ".join(f"{name}={value}" for name, value in info[key].items()) or "-"
        print(f"{key:<12} {text}", file=out)
    if info["in_flight"]:
        print(f"{'in flight':<12} {', '.join(info['in_flight'])}", file=out)
    if info["open_request"]:
        print(f"{'open request':<12} {info['open_request']}", file=out)


def _inspect(args: argparse.Namespace) -> int:
    try:
        _root, store, _binding = _open(args.dir)
    except StoreError as exc:
        return _fail(f"{args.dir}: {exc}", EXIT_INVALID)
    try:
        events = store.events()
        state = replay(events)
    except LedgerError as exc:
        store.close()
        return _fail(f"{args.dir}: the chain verifies but cannot be replayed: {exc}", EXIT_INVALID)
    if args.format == "json":
        info = describe(state, store)
        if args.events:
            info["ledger"] = events
        json.dump(info, sys.stdout, indent=2)
        sys.stdout.write("\n")
    else:
        _summary(state, store, sys.stdout)
        if args.events:
            for event in events:
                subject = event.get("attempt") or event.get("request") or ""
                print(f"{event['sequence']:>5}  {event['kind']:<15} {subject}")
    store.close()
    return EXIT_OK


def _conformance(args: argparse.Namespace) -> int:
    policy, problem = _command(args.policy)
    if problem:
        return _fail(problem, EXIT_USAGE)
    checks = run_conformance(policy, deadline=args.deadline)
    if args.format == "json":
        json.dump([check.__dict__ for check in checks], sys.stdout, indent=2)
        sys.stdout.write("\n")
    else:
        for check in checks:
            mark = "pass" if check.passed else "FAIL"
            print(f"{mark}  {check.name}" + (f": {check.detail}" if check.detail else ""))
    return EXIT_OK if all(check.passed for check in checks) else EXIT_INVALID


def add_commands(commands: Any) -> None:
    run = commands.add_parser(
        "run",
        help="start a campaign and run it to its nomination",
        usage="pilot run [-h] --dir DIR [--seed SEED] [--worker {sim,sipath}] "
        "[--worker-config FILE] [--poll-interval SECONDS] MANIFEST -- POLICY ...",
        description="Freeze MANIFEST into a new campaign directory and run it. The policy "
        "command follows '--'. The default worker is a simulation that runs no tool; "
        "'sipath' runs SiPath through its MCP server and needs --worker-config. Exit "
        "status: 0 nominated, 1 invalid manifest, 2 usage, 3 refused at preflight, "
        "4 stopped and resumable.",
    )
    run.add_argument("manifest", metavar="MANIFEST")
    run.add_argument("--dir", required=True, help="campaign directory to create")
    run.add_argument("--seed", type=int, help="one of the manifest's seeds (default: the first)")
    run.add_argument(
        "--worker", choices=sorted(WORKERS), default="sim", help="what runs the jobs (default: sim)"
    )
    run.add_argument("--worker-config", metavar="FILE", help="JSON settings of the worker")
    run.add_argument(
        "--calibration",
        metavar="FILE",
        help="the calibration report the task cites; checked against the manifest",
    )
    run.add_argument(
        "--poll-interval",
        type=float,
        default=0.5,
        metavar="SECONDS",
        help=f"between job polls: above 0, at most {MAX_POLL_SECONDS:g} (default 0.5)",
    )
    run.set_defaults(run=_run, takes_policy=True)

    noise = commands.add_parser(
        "calibrate",
        help="measure a fixture's noise floor and write the calibration report",
        description="Run the manifest's baseline repeatedly, in the manifest's thread profile "
        "and in each alternative: --repeats times at the first seed and once at every other "
        "seed, each run fresh. Write the report a task then cites by digest. Interrupted, "
        "the same command continues. A run that passes the manifest's step limit is "
        "stopped and leaves its profile uncalibrated. Exit status: 0 every profile "
        "calibrated, 1 not calibrated or invalid manifest, 2 usage, or a manifest or "
        "settings no noise floor can be measured with, 4 stopped, also when the report "
        "could not be written: the runs are kept and the same command continues. One "
        "calibration at a time works in a directory: a second one stops with status 4 and "
        "changes nothing there.",
    )
    noise.add_argument("manifest", metavar="MANIFEST")
    noise.add_argument("--dir", required=True, help="directory for the runs and the report")
    noise.add_argument("--worker", choices=sorted(WORKERS), default="sim")
    noise.add_argument("--worker-config", metavar="FILE", help="JSON settings of the worker")
    noise.add_argument(
        "--alternative",
        type=int,
        nargs="*",
        default=[],
        metavar="THREADS",
        help="other thread counts to measure beside the manifest's own",
    )
    noise.add_argument("--repeats", type=int, default=5, help="runs at the repeated seed")
    noise.add_argument("--out", metavar="FILE", help="where to write the report")
    noise.add_argument("--poll-interval", type=float, default=1.0, metavar="SECONDS")
    noise.set_defaults(run=_calibrate)

    resume = commands.add_parser(
        "resume",
        help="continue a campaign from its ledger",
        description="Replay the ledger, reconcile anything left in flight and continue. "
        "Refused if the execution environment no longer matches the manifest.",
    )
    resume.add_argument("dir", metavar="DIR")
    resume.set_defaults(run=_resume)

    inspect = commands.add_parser(
        "inspect",
        help="verify a campaign's ledger and summarize its state",
        description="Verify the hash chain, replay the ledger and print where the campaign "
        "stands. Exit status: 0 consistent, 1 the ledger does not verify or replay.",
    )
    inspect.add_argument("dir", metavar="DIR")
    inspect.add_argument("--events", action="store_true", help="also list every event")
    inspect.add_argument("--format", choices=("text", "json"), default="text")
    inspect.set_defaults(run=_inspect)

    cancel = commands.add_parser(
        "cancel",
        help="ask a campaign to stop and nominate its incumbent",
        description="Leave a cancellation request in the campaign directory. A running "
        "campaign cancels its job and nominates; a stopped one does so when resumed.",
    )
    cancel.add_argument("dir", metavar="DIR")
    cancel.set_defaults(run=_cancel)

    conformance = commands.add_parser(
        "conformance",
        help="check that a policy command speaks the protocol",
        usage="pilot conformance [-h] [--deadline SECONDS] [--format {text,json}] -- POLICY ...",
        description="Start the policy command several times and probe its side of "
        "pilot.policy/v1. Exit status: 0 every probe passed, 1 at least one failed.",
    )
    conformance.add_argument("--deadline", type=float, default=5.0, help="seconds per reply")
    conformance.add_argument("--format", choices=("text", "json"), default="text")
    conformance.set_defaults(run=_conformance, takes_policy=True)
