# SPDX-License-Identifier: Apache-2.0
"""A simulated worker for offline tests and demonstrations.

It runs no tool. A job's measurements come from a fixed analytic function of
the knob settings and the seed, so a campaign against this worker is fully
reproducible and proves nothing about any design. What it does model
faithfully is the part the controller depends on: leases, jobs that take
time, jobs that fail, hang or disappear, and state that outlives the
controller process. The state is kept in a directory for that reason.

Configuration (all members optional)::

    duration_polls   polls before a job finishes (default 1)
    cpu_seconds      CPU time charged per job (default 12.0)
    wall_seconds     wall time charged per job (default 4.0)
    optimum          {knob: value} at which the simulated costs are lowest
    defaults         {knob: value} used when an attempt does not set a knob
    noise            relative seed-to-seed variation (default 0.0)
    violations       [{"knob", "above" or "below", "check"}] checks that fail
    faults           [{"attempt", "kind", ...}] see ``FAULTS``
    environment      members that override the declared execution environment

The settings are checked when the worker is made, before it creates its
directory: see ``settings_problem``. Settings that cannot be used raise
``SettingsError``, so nothing is ever started with them. The check covers
each setting by itself, with every number bounded, and the settings and the
platform together, so that the simulated costs of every configuration the
platform allows are finite (``_domain_problem``). No settings at all are the
empty object, and are checked against the platform like any other.

After that no call of the worker raises for what it was given or for what it
finds saved. A saved job is used only as the job that was started
(``_saved_problem``): its record is the one its specification is the digest
of, its fault is one this version accepts and the fault of its attempt, and
its counts, its state and its outcome are ones that fault lets the job reach
(``_course_problem``). A file is held to the course of a job as a whole: each
member is accepted as the worker can have written it at some step, given
the others. A file these rules cannot be applied to at all is judged as one
that fails them (``_judged``). Any other job, and a job whose
costs cannot be computed, is answered for as failed with
``infrastructure.tool_error``, and its file is left as it was found: see
``SimWorker._status``. Such a file does not decide how its job ended
either (``_ended_as_saved``). A report is made from the canonical form of
the record (``_canonical``), so it does not depend on how a file spells a
number.
"""

from __future__ import annotations

import hashlib
import json
import math
import os
import tempfile
from collections.abc import Mapping
from fractions import Fraction
from pathlib import Path
from typing import Any

from pilot.canonical import MAX_DEPTH, MAX_SAFE_INTEGER, canonical_bytes, digest, digest_bytes
from pilot.workers.base import (
    REPORT,
    JobSpec,
    JobStatus,
    LeaseConflict,
    SettingsError,
    WorkerError,
)

FAULTS = (
    "fail",  # the job fails; "code" and "transient" describe how
    "hang",  # the job never finishes
    "check_fail",  # the job succeeds and the named "check" fails
    "no_promotion",  # the job succeeds without advancing past placement
    "submit_error",  # submit raises after the job was started: a lost reply
    "forget",  # the worker loses the job once it was started
    "corrupt",  # the lease ends up holding a different specification
    "bad_report",  # the job succeeds with a malformed report
    "bad_exit",  # the job reports success and the process exit status "exit_code";
    # "transient" is reported with it as given
    "unmetered",  # the job succeeds and reports none of the times named in "times"
    # The three cancel faults take "hang": true to keep the job from finishing by itself.
    "cancel_error",  # cancel cannot reach the worker, "times" times (default 1; -1 always)
    "cancel_slow",  # cancel is accepted and the job stops "polls" polls later (default 2)
    "cancel_ignored",  # cancel is accepted and the job never stops
    "wrong_identity",  # the answer to "where" (submit, lookup, poll or cancel; default
    # poll) names another job and lease
    "patch_report",  # the job succeeds and "patch" is merged over its report
    "measure",  # the job succeeds and reports "metric" as "value" in "unit"
    "read_error",  # reading a report of the attempt fails; "transient" says how,
    # "times" how often (default -1, always)
)


SETTINGS = (
    "duration_polls",
    "cpu_seconds",
    "wall_seconds",
    "optimum",
    "defaults",
    "noise",
    "violations",
    "faults",
    "environment",
)

WHERE = ("submit", "lookup", "poll", "cancel")
"""The calls a ``wrong_identity`` fault can answer wrongly."""

TIMES = ("cpu_seconds", "wall_seconds")
"""The times a job reports, and so the ones an ``unmetered`` fault can leave out."""

COMMON = ("attempt", "kind", "hang", "exit_code")
"""What a fault of any kind may state. ``hang`` keeps the job from finishing by
itself, and ``exit_code`` is the exit status the job reports once it ends."""

FAULT_MEMBERS = {
    # What a fault of each kind may state beside the common members. A member
    # the worker only passes on (a failure code, an exit status, a measured
    # value, the members of a patch) may hold anything: such a fault exists
    # to report what no sound worker would.
    "fail": ("code", "transient"),
    "hang": (),
    "check_fail": ("check",),
    "no_promotion": (),
    "submit_error": (),
    "forget": (),
    "corrupt": (),
    "bad_report": (),
    "bad_exit": ("transient",),
    "unmetered": ("times",),
    "cancel_error": ("times",),
    "cancel_slow": ("polls",),
    "cancel_ignored": (),
    "wrong_identity": ("where",),
    "patch_report": ("patch",),
    "measure": ("metric", "value", "unit"),
    "read_error": ("transient", "times"),
}


LARGEST = MAX_SAFE_INTEGER
"""The largest magnitude of a number in the settings: 2**53 - 1. It is the
largest number a settings file or a contract record holds, so nothing beyond
it could be read or recorded anyway."""

COSTLIEST = 10**15
"""The largest magnitude a simulated cost may take, for any configuration the
platform allows. It lies well inside ``LARGEST``, which is about 9.007e15:
the margin covers what the double arithmetic of ``_costs`` and the six
digits a cost is reported with can add to the exact worst case."""

NUMERIC = ("number", "integer")
"""The knob types the simulated costs depend on."""

RANGE = f"from 0 to {LARGEST}"


class _Uncomputable(Exception):
    """The simulated costs of a job have no finite value."""


def _number(value: Any) -> bool:
    """Whether ``value`` is a number of magnitude at most ``LARGEST``.

    True and false are not numbers. A whole number is compared as one, so one
    of any size is answered for without being converted.
    """
    if isinstance(value, bool):
        return False
    if isinstance(value, int):
        return -LARGEST <= value <= LARGEST
    return isinstance(value, float) and math.isfinite(value) and abs(value) <= LARGEST


def _count_of(value: Any, least: int) -> bool:
    """Whether ``value`` is a whole number, written as one, from ``least`` to ``LARGEST``."""
    return isinstance(value, int) and not isinstance(value, bool) and least <= value <= LARGEST


def _others(count: int) -> str:
    return "1 other member was given" if count == 1 else f"{count} other members were given"


def _fault_problem(fault: Any) -> str | None:
    """Why a fault cannot be used. None if it can. No supplied value is repeated."""
    if not isinstance(fault, Mapping):
        return "must be an object"
    kind = fault.get("kind")
    if not isinstance(kind, str) or kind not in FAULTS:
        return 'unknown fault kind: "kind" must be one of ' + ", ".join(FAULTS)
    if not isinstance(fault.get("attempt"), str) or not fault["attempt"]:
        return '"attempt" must name the attempt the fault is for'
    allowed = (*COMMON, *FAULT_MEMBERS[kind])
    extra = sum(1 for name in fault if name not in allowed)
    if extra:
        return f'a "{kind}" fault reads only {", ".join(allowed)}; {_others(extra)}'
    if "hang" in fault and not isinstance(fault["hang"], bool):
        return '"hang" must be true or false'
    if kind == "check_fail" and (not isinstance(fault.get("check"), str) or not fault["check"]):
        return '"check" must name the check that fails'
    if kind == "wrong_identity" and not (
        isinstance(fault.get("where", "poll"), str) and fault.get("where", "poll") in WHERE
    ):
        return f'"where" must be one of {", ".join(WHERE)}'
    if kind == "cancel_slow" and not _count_of(fault.get("polls", 2), least=0):
        return f'"polls" must be a whole number {RANGE}'
    if kind in ("cancel_error", "read_error") and not _count_of(fault.get("times", -1), least=-1):
        return f'"times" must be a whole number {RANGE}, or -1 for always'
    if kind == "unmetered":
        times = fault.get("times", [])
        if not isinstance(times, list) or any(
            not isinstance(name, str) or name not in TIMES for name in times
        ):
            return f'"times" must be a list of {" and ".join(TIMES)}'
    if kind == "patch_report" and not isinstance(fault.get("patch"), Mapping):
        return '"patch" must be an object'
    if kind == "measure":
        missing = [name for name in ("metric", "value", "unit") if name not in fault]
        if missing:
            return f'a "measure" fault must state {", ".join(missing)}'
        if not isinstance(fault["metric"], str):
            return '"metric" must name a metric'
    return None


RULE_MEMBERS = ("knob", "above", "below", "check")


def _violation_problem(rule: Any) -> str | None:
    if not isinstance(rule, Mapping):
        return "must be an object"
    extra = sum(1 for name in rule if name not in RULE_MEMBERS)
    if extra:
        return f"a rule reads only {', '.join(RULE_MEMBERS)}; {_others(extra)}"
    for name in ("knob", "check"):
        if not isinstance(rule.get(name), str) or not rule[name]:
            return f'"{name}" must be a name'
    if "above" not in rule and "below" not in rule:
        return 'must state "above" or "below"'
    for name in ("above", "below"):
        if name in rule and not _number(rule[name]):
            return f'"{name}" must be a finite number of magnitude at most {LARGEST}'
    return None


STATES = ("running", "succeeded", "failed", "cancelled")
"""The states a job is saved in."""

OCCURRENCES = (("cancel_errors", "cancel_error", 1), ("read_errors", "read_error", -1))
"""What a job file counts of a fault that happens a limited number of times:
the member, the fault kind that writes it, and that kind's ``times`` when the
fault does not state one."""

ANOTHER = digest_bytes(b"another specification")
"""The specification a ``corrupt`` fault leaves a lease holding."""


class _Saved(dict):
    """A job as it was read from its file.

    ``repeated`` says that the file repeats a key in some object. Such a file
    reads differently to different readers, so the worker does not act on
    it, whichever value this reader happened to keep.
    """

    repeated = False


UNJUDGEABLE = (ArithmeticError, LookupError, RecursionError, TypeError, ValueError)
"""What judging a file may raise when the file is not what a worker writes.

The checks below read a saved job member by member and are written to answer
for whatever they find. This is the second line for what they did not foresee:
text that has no encoding, a number no arithmetic takes, a value nested
deeper than the interpreter follows. Where a file is judged (``_judged``, and
the search for a report in ``SimWorker.read``), any of these means that the
file is not usable evidence. None of them leaves a call of the worker.
``WorkerError`` is none of them."""


def _encodable(text: str) -> bool:
    """Whether a text can be written as UTF-8: one with an unpaired surrogate cannot."""
    try:
        text.encode("utf-8")
    except UnicodeError:
        return False
    return True


DEEPEST = MAX_DEPTH + 2
"""How deep a job file is nested at most, counted as ``check_value`` counts.

``MAX_DEPTH`` is the depth of any value that has a canonical form, and so of
anything the controller can record. A job file is two levels more: the file
around the record and the fault, and the fault around what it passes on, since
a ``patch`` puts its members into the report one level higher than the fault
holds them. So nothing that was ever recorded came from a deeper file, and no
settings file holds a fault that makes one. A deeper file is not followed
(``_shape_problem``): the worker could not write it back, and its own checks
would depend on how deep the interpreter can call.

Settings given in process are not read from a file and are not held to its
depth. A fault among them that is nested deeper than this starts a job, and
the job is then the tool failure every deeper file is."""


def _too_deep(value: Any) -> bool:
    """Whether a JSON value is nested deeper than ``DEEPEST``.

    It walks the value with a list of its own, so that a value of any depth
    is answered for.
    """
    stack = [(value, 0)]
    while stack:
        item, depth = stack.pop()
        if item is None or isinstance(item, bool):
            continue
        if depth > DEEPEST:
            return True
        if isinstance(item, Mapping):
            stack.extend((child, depth + 1) for child in item.values())
        elif isinstance(item, list):
            stack.extend((child, depth + 1) for child in item)
    return False


def _job_of(text: str, lease: str | None = None) -> _Saved | None:
    """The job a saved file holds, or None if it names none.

    A file names a job when it is an object with the job, the lease and the
    specification it was started under, each stated once, and the record of
    what was asked: that is the identity the worker answers with. The job is
    the job of its lease, as the worker names it. ``lease`` is the lease the
    file is kept under, if the caller knows it.

    A lease that cannot be written as UTF-8 names no job either: the worker
    keeps a job under a name made from its lease (``SimWorker._path``), and
    there is none for such a text, so no file is that job's own.
    """
    repeats: list[tuple[dict[str, Any], set[str]]] = []

    def once(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
        made = dict(pairs)
        if len(made) != len(pairs):
            seen: set[str] = set()
            again = {key for key, _ in pairs if key in seen or seen.add(key)}
            repeats.append((made, again))
        return made

    try:
        job = json.loads(text, object_pairs_hook=once)
    except (ValueError, RecursionError):
        return None
    if not isinstance(job, dict):
        return None
    names = ("job", "lease", "spec")
    if any(made is job and again.intersection(names) for made, again in repeats):
        return None
    if any(not isinstance(job.get(name), str) or not job[name] for name in names):
        return None
    if job["job"] != f"job-{job['lease']}" or (lease is not None and job["lease"] != lease):
        return None
    if not _encodable(job["lease"]):
        return None  # no file is kept under such a lease: ``SimWorker._path`` has no name for it
    record = job.get("record")
    if not isinstance(record, dict) or not isinstance(record.get("config"), dict):
        return None
    if not isinstance(record.get("attempt"), str) or "seed" not in record:
        return None
    saved = _Saved(job)
    saved.repeated = bool(repeats)
    return saved


def _record_problem(job: Mapping[str, Any], fault: Mapping[str, Any] | None) -> str | None:
    """Why the record saved with a job is not the one the job was started with.

    The worker answers for a job under the specification it was submitted
    with, and makes the report from the record. The specification is the
    digest of that record, so the two are held together here: a record whose
    digest is not the saved specification is the record of some other job,
    and no report is made from it. One exception is the worker's own doing:
    a ``corrupt`` fault leaves the lease holding ``ANOTHER`` specification,
    which no controller takes for the one it asked for.
    """
    record = job.get("record")
    if not isinstance(record, Mapping) or not isinstance(job.get("spec"), str):
        return '"record" and "spec" must be the record and the specification of the job'
    try:
        same = digest(record) == job["spec"]
    except (ValueError, TypeError, RecursionError):
        same = False
    deliberate = fault is not None and fault.get("kind") == "corrupt" and job["spec"] == ANOTHER
    if not (same or deliberate):
        return '"record" is not the record of the specification the job was started with'
    if fault is not None and fault.get("attempt") != record.get("attempt"):
        return '"fault" is the fault of another attempt'
    return None


OUTCOME = ("code", "transient", "exit_code")
"""What a job file states of how its job ended, beside the state."""


def _ending(state: str, fault: Mapping[str, Any] | None) -> dict[str, Any]:
    """What a job that ends in ``state`` under ``fault`` is saved with, beside the state.

    How a job ends is decided by its fault and by nothing else: a ``fail``
    fault ends it as failed with the fault's code, exit status and transient
    mark, and every other job that ends by itself succeeds with the exit
    status its fault names, or zero. A job that is running or was cancelled
    has no outcome. ``_advance`` writes what this returns, and a saved job
    is held to it (``_course_problem``), so the two cannot come apart.
    """
    fault = fault or {}
    if state == "failed":
        return {
            "code": fault.get("code", "infrastructure.tool_error"),
            "transient": bool(fault.get("transient", False)),
            "exit_code": fault.get("exit_code", 1),
        }
    if state == "succeeded":
        ending = {"exit_code": fault.get("exit_code", 0)}
        if fault.get("kind") == "bad_exit":
            ending["transient"] = bool(fault.get("transient", False))
        return ending
    return {}


def _same(one: Any, other: Any) -> bool:
    """Whether two JSON values are the same value: true is not 1, and 1 is 1.0.

    The pairs still to be compared are kept in a list, so that how deep a
    value is nested is not a matter of how deep the interpreter can call.
    """
    pairs = [(one, other)]
    while pairs:
        one, other = pairs.pop()
        if isinstance(one, bool) or isinstance(other, bool):
            same = isinstance(one, bool) and isinstance(other, bool) and one == other
        elif isinstance(one, int | float) and isinstance(other, int | float):
            same = one == other or (one != one and other != other)
        elif isinstance(one, Mapping) and isinstance(other, Mapping):
            same = one.keys() == other.keys()
            pairs.extend((one[name], other[name]) for name in one if same)
        elif isinstance(one, list) and isinstance(other, list):
            same = len(one) == len(other)
            pairs.extend(zip(one, other, strict=False))
        else:
            same = type(one) is type(other) and one == other
        if not same:
            return False
    return True


def _count_problem(job: Mapping[str, Any], fault: Mapping[str, Any] | None) -> str | None:
    """Why a count saved with a job is not one the job can have reached.

    Each count is held to what it means. An occurrence count is written only
    by the fault that is limited by it, starts at nothing and never passes
    that fault's ``times`` (``-1`` there means no limit). ``stopping`` is
    written when a ``cancel_slow`` job is asked to stop, and only then: it
    starts at the fault's ``polls`` and goes down by one with every poll,
    and the job is cancelled by the poll that takes it to zero or, when it
    started at zero, to -1. So a job that was asked has the count, and the
    count has not gone down by more polls than the job has taken.
    """
    kind = fault.get("kind") if fault is not None else None
    if "cancel_requested" in job and job["cancel_requested"] is not True:
        return '"cancel_requested" must be true where it is stated'
    asked = "cancel_requested" in job
    for name, writer, default in OCCURRENCES:
        if name not in job:
            continue
        times = fault.get("times", default) if kind == writer else None
        seen = job[name]
        if not _count_of(times, least=-1) or not _count_of(seen, least=0) or 0 <= times < seen:
            return f'"{name}" is not a count this job can have reached'
    if "read_errors" in job and job["state"] != "succeeded":
        return '"read_errors" is not a count this job can have reached'  # no report to read yet
    if kind == "cancel_error" and asked:
        # The request got through, so every failure the fault is limited to had happened.
        times = fault.get("times", 1)
        if not _count_of(times, least=0) or job.get("cancel_errors", 0) != times:
            return '"cancel_errors" is not a count this job can have reached'
    if "stopping" in job or (kind == "cancel_slow" and asked):
        polls = fault.get("polls", 2) if kind == "cancel_slow" else None
        left = job.get("stopping")
        if not _count_of(polls, least=0) or not asked or not _count_of(left, least=-1):
            return '"stopping" is not a count this job can have reached'
        waiting = job["state"] == "running" and (left == polls == 0 or 1 <= left <= polls)
        stopped = job["state"] == "cancelled" and left == (0 if polls else -1)
        if not (waiting or stopped) or polls - left > job["polls"]:
            return '"stopping" is not a count this job can have reached'
    return None


def _course_problem(job: Mapping[str, Any], fault: Mapping[str, Any] | None) -> str | None:
    """Why a saved job is not in a state its fault lets it reach. None if it is.

    The members of a job file are not independent: the worker writes each
    of them at one step of a job's course, and the fault decides which
    steps there are. So the file is held to that course as a whole:

    * a job that ended by itself took at least one poll, was not asked to
      stop, and has a fault that lets it end: not ``hang`` or ``forget``,
      and no ``hang`` member that is set. It failed if and only if its
      fault is ``fail``;
    * its outcome is the one its fault gives (``_ending``), and a job that
      is running or was cancelled states none;
    * a job is cancelled only by a request, and a request cancels it at
      once unless its fault is ``cancel_slow``, which has the count of
      ``_count_problem``, or ``cancel_ignored``, which leaves it running;
    * a job the worker forgot stays as it was started: running, and never
      asked to stop, because no call reaches it.

    How many polls a job took before it ended is not held to
    ``duration_polls``: that is a setting, and the settings may have been
    corrected since the job was started.
    """
    kind = fault.get("kind") if fault is not None else None
    state, asked = job["state"], "cancel_requested" in job
    unending = kind in ("hang", "forget") or bool((fault or {}).get("hang"))
    if state in ("succeeded", "failed"):
        if unending or (state == "failed") != (kind == "fail"):
            return '"state" is not one this job can have reached'
        if job["polls"] < 1:
            return '"polls" is not a count this job can have reached'
    if kind == "forget" and state != "running":
        return '"state" is not one this job can have reached'
    if state == "cancelled" and not asked:
        return '"state" is not one this job can have reached'
    if asked and kind != "cancel_slow":
        reached = "running" if kind == "cancel_ignored" else "cancelled"
        if kind == "forget" or state != reached:
            return '"cancel_requested" is not what this job can have been asked'
    stated = {name: job[name] for name in OUTCOME if name in job}
    if not _same(stated, _ending(state, fault)):
        return '"code", "transient" and "exit_code" are not the outcome of this job'
    return None


def _shape_problem(job: Mapping[str, Any]) -> str | None:
    """Why a saved job is not in the form the worker writes. None if it is."""
    if getattr(job, "repeated", False):
        return "the file repeats a key"
    if _too_deep(job):
        return "the file is nested deeper than any file the worker writes"
    if not _count_of(job.get("polls"), least=0):
        return '"polls" must be a whole number of at least 0'
    if not isinstance(job.get("state"), str) or job["state"] not in STATES:
        return f'"state" must be one of {", ".join(STATES)}'
    if "fault" not in job:
        return '"fault" must be a fault or null'
    return None


def _evidence_problem(job: Mapping[str, Any]) -> str | None:
    """Why a saved job is not evidence of the job that was started. None if it is.

    Everything a saved job is held to, except whether this version would
    accept its fault as a setting:

    * the file states every member once, is nested no deeper than
      ``DEEPEST``, the state is one of ``STATES`` and the polls are a count
      (``_shape_problem``);
    * the fault is null or an object. An object is a fault of the job only
      if it names the job's attempt, and nothing that is not an object
      names one;
    * the record is the one the job was started with, and the fault, if
      there is one, is the fault of that attempt (``_record_problem``);
    * the counts are ones the job can have reached (``_count_problem``);
    * the state, the outcome and the request to stop are ones the fault
      lets the job reach (``_course_problem``).

    A fault is read here member by member and only for what these rules
    need, as the worker that wrote the file read it, so a job whose fault
    ``_fault_problem`` refuses is still told apart from a file that is not
    that job's own.
    """
    problem = _shape_problem(job)
    if problem:
        return problem
    fault = job["fault"]
    if fault is not None and not isinstance(fault, Mapping):
        return '"fault" must be a fault or null'  # and null alone is no fault
    return _record_problem(job, fault) or _count_problem(job, fault) or _course_problem(job, fault)


def _saved_problem(job: Mapping[str, Any]) -> str | None:
    """Why the worker cannot act on a job it finds saved. None if it can.

    A job file outlives the process that wrote it. It may have been written
    by a version that did not check its settings, or changed since. So what
    the worker computes with is checked every time a job is asked about, and
    before any of it is read:

    * the file is in the form the worker writes (``_shape_problem``);
    * the fault is one the rule for a supplied fault accepts
      (``_fault_problem``);
    * the file is evidence of the job that was started: its record, the
      attempt of its fault and its counts (``_evidence_problem``).
    """
    problem = _shape_problem(job)
    if problem:
        return problem
    if job["fault"] is not None:
        problem = _fault_problem(job["fault"])
        if problem:
            return f'"fault": {problem}'
    return _evidence_problem(job)


def _judged(rules: Any, job: Mapping[str, Any]) -> str | None:
    """What ``rules`` find wrong with a saved job. None if nothing.

    The one place a saved job is judged from. Rules that cannot be applied
    to a file (``UNJUDGEABLE``) have not found it sound: the file is then
    not usable evidence, which is an answer, and the call goes on to give
    it (``SimWorker._status``).
    """
    try:
        return rules(job)
    except UNJUDGEABLE:
        return "the file cannot be judged"


def _ended_as_saved(job: Mapping[str, Any]) -> bool:
    """Whether a job the worker cannot act on is answered with the outcome it was saved with.

    One case only: a job an earlier version ran to its end, as failed or
    cancelled, under a fault that this version refuses as a setting. Its
    file is the job's own in every other respect (``_evidence_problem``),
    so the outcome it states is the one that job had, and it is not made a
    different failure after the fact.

    Nothing else about a file may decide how its job ended. A file that
    states a member twice, whose record is another job's or whose counts
    cannot have been reached says nothing that can be relied on, and that
    includes its state, its failure code and whether the failure was
    transient: a retry is not spent on which of two values a reader keeps.
    """
    return job.get("state") in ("failed", "cancelled") and _judged(_evidence_problem, job) is None


def _canonical(record: Mapping[str, Any]) -> dict[str, Any]:
    """A saved record with every member as the canonical form has it.

    A record is the record of a specification when the two have the same
    canonical form, and a number has one canonical form and many spellings:
    a seed of ``1`` may be saved as ``1.0e0``. What is made from a record is
    made from this, so that the same record gives the same report, byte for
    byte, however a file spells it.
    """
    return json.loads(canonical_bytes(record))


def _bowl(knob: Mapping[str, Any], optimum: Mapping[str, Any]) -> tuple[Any, Any]:
    """Where the costs of a numeric knob are lowest, and the span they are counted in.

    Both are the numbers ``_costs`` computes with, rounded as it rounds
    them: the middle of a range is a double, and it is not always the exact
    middle. The middle of two adjacent doubles is one of the two. The check
    of the settings takes the same two numbers from here, so that what it
    bounds is what is computed.
    """
    span = (knob["max"] - knob["min"]) or 1.0
    best = optimum.get(knob["name"], (knob["min"] + knob["max"]) / 2)
    return best, span


ROUNDING = Fraction(2**40 + 1, 2**40)
"""What the exact worst case is enlarged by before it is held to ``COSTLIEST``.

``_costs`` starts from the same optimum and span (``_bowl``) and then takes a
handful of steps in doubles, each of them correctly rounded, so that it ends
within a few parts in 2**53 of the exact value. One part in 2**40 covers
that many times over. A cost at the bound is then reported as at most
``COSTLIEST`` itself, which the six digits of a report do not change."""


def _domain_problem(config: Mapping[str, Any], manifest: Mapping[str, Any]) -> str | None:
    """Why the simulated costs might have no value a record can hold. None if they always do.

    The costs grow with the square of each numeric knob's distance from its
    optimum, counted in spans of the knob. A knob with a narrow range and an
    optimum far outside it makes that number as large as one likes, although
    every setting and every bound is an ordinary number by itself. So the
    worst case is computed here, exactly, in rational arithmetic, before
    anything is started: for every numeric knob the farthest it can be from
    its optimum, at either end of its range or at its default, and from the
    sum of those the largest magnitude any cost can take with the largest
    noise. The optimum and the span are the doubles ``_costs`` computes
    with (``_bowl``), not the exact middle and width of the range, and the
    result is enlarged by ``ROUNDING``. The settings are refused unless
    that is at most ``COSTLIEST``.

    A configuration inside the platform's ranges then always has costs that
    are finite and that a record can hold, and no step of computing them in
    doubles can overflow: the squared distance is below ``COSTLIEST`` and
    every product stays below its square.
    """
    optimum, defaults = config.get("optimum", {}), config.get("defaults", {})
    distance, farthest, far = Fraction(0), Fraction(-1), ""
    for knob in manifest["platform"]["knobs"]:
        if knob["type"] not in NUMERIC:
            continue
        name = knob["name"]
        if not (_number(knob["min"]) and _number(knob["max"])):
            return (
                f'the platform gives the knob "{name}" bounds the simulated worker cannot '
                f"compute with: both must be numbers of magnitude at most {LARGEST}"
            )
        best, span = (Fraction(number) for number in _bowl(knob, optimum))
        reach = [knob["min"], knob["max"], *([defaults[name]] if name in defaults else [])]
        term = max(((Fraction(value) - best) / span) ** 2 for value in reach)
        distance += term
        if term > farthest:
            farthest, far = term, name
    period = manifest["task"]["constraints"]["clocks"][0]["period_ns"]
    if not _number(period):
        return (
            "the task's first clock has a period the simulated worker cannot compute with: "
            f"it must be a number of magnitude at most {LARGEST}"
        )
    period, spread = abs(Fraction(period)), 1 + Fraction(config.get("noise", 0.0))

    def largest(distance: Fraction) -> Fraction:
        return ROUNDING * max(
            period + period * (Fraction(8, 100) + Fraction(6, 10) * distance) * spread,
            1000 * (1 + Fraction(3, 10) * distance) * spread,
            Fraction(5, 2) * (1 + Fraction(4, 10) * distance) * spread,
        )

    if largest(distance) <= COSTLIEST:
        return None
    if largest(Fraction(0)) > COSTLIEST:
        return (
            f"the simulated costs could exceed {COSTLIEST}, the largest the simulated worker "
            "reports, even with every knob at its optimum. They grow with the period of the "
            'task\'s first clock and with "noise": lower "noise", or use the simulated worker '
            "for a task with a shorter period"
        )
    about = f' The knob farthest from its optimum is "{far}".' if far else ""
    return (
        f"the simulated costs could exceed {COSTLIEST}, the largest the simulated worker "
        "reports, for a configuration the platform allows. They grow with the square "
        "of each numeric knob's distance from its optimum, counted in spans of the knob's "
        'range, and with "noise": bring "optimum" and "defaults" nearer to the range of '
        f'their knobs, or lower "noise".{about}'
    )


def settings_problem(config: Any, manifest: Mapping[str, Any] | None = None) -> str | None:
    """Why the simulated worker cannot be made with these settings. None if it can.

    Every member the worker reads is held to the type and range the worker
    computes with, so that nothing it reads can raise once a campaign runs:
    a count is a whole number, a time or a share a number that is not
    negative, a table an object, a list a list. True and false are not
    numbers, and no number is larger in magnitude than ``LARGEST``, whole
    numbers of any size included. A member the worker does not know is
    refused as well: a misspelt setting would otherwise change nothing and
    say nothing.

    With a ``manifest`` the knob tables are also held to its platform:
    ``optimum`` and ``defaults`` name knobs of it and give a number for a
    numeric one, and the settings and the platform together must keep the
    simulated costs within what a record holds (``_domain_problem``).

    The answer names the setting, the entry and what is expected. It never
    repeats a value that was supplied, and no name that was supplied either:
    a name it prints is one the worker or the platform defines.
    """
    if config is None:
        config = {}  # no settings: the defaults, which the platform is held to as well
    if not isinstance(config, Mapping):
        return "the settings must be an object"
    extra = sum(1 for name in config if name not in SETTINGS)
    if extra:
        return f"unknown settings: the worker reads only {', '.join(SETTINGS)}; {_others(extra)}"
    if "duration_polls" in config and not _count_of(config["duration_polls"], least=0):
        return f'"duration_polls" must be a whole number {RANGE}, written as one'
    for name in ("cpu_seconds", "wall_seconds", "noise"):
        if name in config and not (_number(config[name]) and config[name] >= 0):
            return f'"{name}" must be a finite number {RANGE}'
    for name in ("optimum", "defaults", "environment"):
        if name in config:
            table = config[name]
            if not isinstance(table, Mapping):
                return f'"{name}" must be an object'
            if any(not isinstance(key, str) for key in table):
                return f'"{name}" must be an object with names for keys'
    knobs = (
        {knob["name"]: knob["type"] for knob in manifest["platform"]["knobs"]}
        if manifest is not None
        else None
    )
    for name in ("optimum", "defaults"):
        for knob, value in config.get(name, {}).items():
            if knobs is not None and knob not in knobs:
                return (
                    f'"{name}" names a knob the platform does not have; '
                    f"its knobs are {', '.join(sorted(knobs))}"
                )
            numeric = name == "optimum" if knobs is None else knobs[knob] in NUMERIC
            if name == "optimum" and not numeric:
                return (
                    '"optimum" names a knob that is not numeric; the numeric knobs are '
                    + ", ".join(sorted(k for k, kind in (knobs or {}).items() if kind in NUMERIC))
                )
            if isinstance(value, int | float) and not isinstance(value, bool):
                numeric = True  # a number is held to the bound wherever it stands
            if numeric and not _number(value):
                which = f' for "{knob}"' if knobs is not None else ""
                return f'"{name}" must give a finite number of magnitude at most {LARGEST}{which}'
    for name, problem_of in (("violations", _violation_problem), ("faults", _fault_problem)):
        if name in config:
            if not isinstance(config[name], list):
                return f'"{name}" must be a list'
            for index, entry in enumerate(config[name]):
                problem = problem_of(entry)
                if problem:
                    return f'"{name}" entry {index}: {problem}'
    return _domain_problem(config, manifest) if manifest is not None else None


class SimWorker:
    name = "sim"

    def __init__(
        self,
        root: Path | str,
        manifest: Mapping[str, Any],
        config: Mapping[str, Any] | None = None,
    ) -> None:
        # Checked first: a worker that cannot be used creates nothing.
        problem = settings_problem(config, manifest)
        if problem:
            raise SettingsError(problem)
        self.root = Path(root)
        self.root.mkdir(parents=True, exist_ok=True)
        self.manifest = manifest
        self.config = dict(config or {})
        self.submissions: list[str] = []

    # -- the Worker interface ---------------------------------------------

    def environment(self) -> dict[str, Any]:
        effective = dict(self.manifest["execution"])
        effective.update(self.config.get("environment", {}))
        effective["recorded"] = "effective"
        return effective

    def lookup(self, lease: str) -> JobStatus | None:
        job = self._load(lease)
        if job is None or (self._usable(job) and self._forgotten(job)):
            return None
        return self._status(job, "lookup")

    def submit(self, lease: str, spec: JobSpec) -> JobStatus:
        wanted = spec.digest()
        job = self._load(lease)
        if job is not None:
            if job["spec"] != wanted:
                raise LeaseConflict(lease)
            return self._status(job)
        fault = self._fault(spec.attempt)
        job = {
            "job": f"job-{lease}",
            "lease": lease,
            "spec": wanted,
            "record": spec.record(),
            "polls": 0,
            "state": "running",
            "fault": fault,
        }
        if fault and fault["kind"] == "corrupt":
            job["spec"] = ANOTHER
        self._save(job)
        self.submissions.append(lease)
        if fault and fault["kind"] == "submit_error":
            raise WorkerError("the reply to submit was lost", transient=True)
        return self._status(job, "submit")

    def poll(self, job: str) -> JobStatus:
        held = self._by_job(job)
        if self._usable(held) and held["state"] == "running":
            held["polls"] += 1
            self._advance(held)
            self._save(held)
        return self._status(held, "poll")

    def cancel(self, job: str) -> JobStatus:
        held = self._by_job(job)
        if not self._usable(held):
            return self._status(held, "cancel")
        fault = held["fault"] or {}
        kind = fault.get("kind")
        if kind == "cancel_error" and self._count(held, "cancel_errors", fault.get("times", 1)):
            raise WorkerError("the worker could not be reached to cancel", transient=True)
        if held["state"] == "running":
            if kind == "cancel_slow":
                held.setdefault("stopping", fault.get("polls", 2))
            elif kind != "cancel_ignored":
                held["state"] = "cancelled"
            held["cancel_requested"] = True
            self._save(held)
        return self._status(held, "cancel")

    def read(self, attempt: str, target: str) -> str:
        for path in sorted(self.root.glob("*.json")):
            try:
                job = _job_of(path.read_text(encoding="utf-8"))
                kept = job is not None and path == self._path(job["lease"])
            except (OSError, *UNJUDGEABLE):
                kept = False
            if not kept:
                continue  # not a job, or not the file the worker keeps that job in
            if job["record"]["attempt"] != attempt:
                continue  # another attempt's
            if not self._usable(job):
                continue  # answered for as failed: it has no report to read
            if job["state"] == "succeeded":
                fault = job["fault"] or {}
                if fault.get("kind") == "read_error" and self._count(
                    job, "read_errors", fault.get("times", -1)
                ):
                    raise WorkerError(
                        f"cannot read {target}", transient=bool(fault.get("transient", False))
                    )
                try:
                    reports = self._report(job)["reports"]
                except _Uncomputable:
                    break
                if target not in reports:
                    break
                return f"simulated report {target} for {attempt}\n"
        raise WorkerError(f"no report {target} for {attempt}", transient=False)

    def artifact(self, digest: str) -> bytes | None:
        """The simulation keeps no file: its reports name artifacts it never wrote."""
        return None

    # -- simulation --------------------------------------------------------

    @staticmethod
    def _usable(job: Mapping[str, Any]) -> bool:
        """Whether a saved job is one this worker can act on: see ``_saved_problem``.

        A job that is not is never advanced, changed or measured. ``_status``
        says what is answered for it.
        """
        return _judged(_saved_problem, job) is None

    @staticmethod
    def _forgotten(job: Mapping[str, Any]) -> bool:
        return (job["fault"] or {}).get("kind") == "forget" and job["polls"] > 0

    def _fault(self, attempt: str) -> dict[str, Any] | None:
        for fault in self.config.get("faults", []):
            if fault.get("attempt") == attempt:
                return dict(fault)
        return None

    def _count(self, job: dict[str, Any], counter: str, times: int) -> bool:
        """Whether a fault limited to ``times`` occurrences happens once more."""
        seen = job.get(counter, 0)
        if 0 <= times <= seen:
            return False
        job[counter] = seen + 1
        self._save(job)
        return True

    def _advance(self, job: dict[str, Any]) -> None:
        fault = job["fault"] or {}
        kind = fault.get("kind")
        if "stopping" in job:
            job["stopping"] -= 1
            if job["stopping"] <= 0:
                job["state"] = "cancelled"
            return
        if (
            kind == "hang"
            or fault.get("hang")
            or (kind == "cancel_ignored" and job.get("cancel_requested"))
        ):
            return
        if job["polls"] < self.config.get("duration_polls", 1):
            return
        job["state"] = "failed" if kind == "fail" else "succeeded"
        job.update(_ending(job["state"], fault))

    def _status(self, job: Mapping[str, Any], where: str = "") -> JobStatus:
        """What the worker answers for a job. It never raises.

        Two kinds of job cannot be answered for from what is saved, and both
        are answered as failed with ``infrastructure.tool_error``, not
        transient, with no report and no exit status:

        * a job the worker cannot act on as it is saved (``_usable``): its
          fault is one this version refuses, or the file is not evidence of
          the job that was started. One whose only fault is that fault and
          that already ended as failed or cancelled is answered as it was
          saved (``_ended_as_saved``). No other file decides how its job
          ended;
        * a job that ended well and whose report cannot be made: its costs
          have no finite value, or what is saved of it cannot be computed
          with (``_Uncomputable``).

        The answer is a function of the job file, the settings and the
        manifest, so it is the same on every call and in every later
        process. The job file is not changed by it: it stays the evidence of
        what was started, under the job and lease it was started with.
        """
        usable = self._usable(job)
        fault = (job["fault"] or {}) if usable else {}
        named = {"job": job["job"], "lease": job["lease"]}
        if fault.get("kind") == "wrong_identity" and fault.get("where", "poll") == where:
            named = {"job": "job-of-another-attempt", "lease": "lease-of-another-attempt"}
        state, report = job.get("state"), None
        if not usable and not _ended_as_saved(job):
            state = "unusable"
        elif state == "succeeded":
            try:
                report = self._report(job)
            except _Uncomputable:
                state = "unusable"
        ended = {"code": job.get("code"), "transient": job.get("transient", False)}
        ended["exit_code"] = job.get("exit_code")
        if state == "unusable":
            state = "failed"
            ended = {"code": "infrastructure.tool_error", "transient": False, "exit_code": None}
        fraction = 1.0 if state != "running" else 0.0
        unreported = fault.get("times", ()) if fault.get("kind") == "unmetered" else ()
        if report is not None and fault.get("kind") == "bad_report":
            report = {"run": report["run"]}
        return JobStatus(
            job=named["job"],
            lease=named["lease"],
            spec=job["spec"],
            state=state,
            report=report,
            costs={
                name: used for name, used in self._times(fraction).items() if name not in unreported
            },
            **ended,
        )

    def _times(self, fraction: float) -> dict[str, float]:
        """The times a job has used. One that has no finite value is left out."""
        times = {}
        for name, default in (("cpu_seconds", 12.0), ("wall_seconds", 4.0)):
            try:
                used = self.config.get(name, default) * max(fraction, 0.25)
                sound = math.isfinite(used)
            except (ArithmeticError, TypeError, ValueError):
                sound = False
            if sound:
                times[name] = used
        return times

    def _report(self, job: Mapping[str, Any]) -> dict[str, Any]:
        """The report of a job that ended well, or ``_Uncomputable``.

        Nothing else leaves it. Whatever in the saved job or in the settings
        cannot be computed with makes a job without a report, which
        ``_status`` answers for as failed, and not an error of the call.
        """
        try:
            return self._written(job)
        except (ArithmeticError, LookupError, TypeError, ValueError):
            raise _Uncomputable from None

    def _written(self, job: Mapping[str, Any]) -> dict[str, Any]:
        record = _canonical(job["record"])
        fault = job["fault"] or {}
        config = record["config"]
        attempt = record["attempt"]
        netlist = canonical_bytes(
            {"simulated": "netlist", "config": config, "seed": record["seed"]}
        )
        failed = {
            rule["check"]
            for rule in self.config.get("violations", [])
            if self._violates(rule, config)
        }
        if fault.get("kind") == "check_fail":
            failed.add(fault["check"])
        checks = [
            {"name": check["name"], "status": "fail" if check["name"] in failed else "pass"}
            for check in self.manifest["task"]["checks"]
        ]
        measurements = self._measure(config, record["seed"])
        if fault.get("kind") == "measure":
            for metric in measurements:
                if metric["name"] == fault["metric"]:
                    metric.update(value=fault["value"], unit=fault["unit"])
        report = {
            "schema": REPORT,
            "run": f"run-{record['seed']}",
            "graph": f"g-{attempt}",
            "promoted": fault.get("kind") != "no_promotion",
            "checks": checks,
            "measurements": measurements,
            "artifacts": [
                {"role": "netlist", "digest": digest_bytes(netlist), "bytes": len(netlist)}
            ],
            "reports": [f"{attempt}/sta/setup", f"{attempt}/place/density"],
        }
        if fault.get("kind") == "patch_report":
            report.update(fault["patch"])
        return report

    @staticmethod
    def _violates(rule: Mapping[str, Any], config: Mapping[str, Any]) -> bool:
        value = config.get(rule["knob"])
        if isinstance(value, bool) or not isinstance(value, int | float):
            return False
        return ("above" in rule and value > rule["above"]) or (
            "below" in rule and value < rule["below"]
        )

    def _measure(self, config: Mapping[str, Any], seed: int) -> list[dict[str, Any]]:
        """The simulated costs of a configuration, or ``_Uncomputable``.

        The settings check keeps the costs finite for every configuration
        the platform allows. This is the second line, for whatever reaches
        the worker all the same: a configuration outside the platform's
        ranges, or settings changed after the worker was made. Arithmetic
        that fails, or that gives a value that is not finite, is not an
        error of the call that asked. It is a job without costs, and
        ``_status`` answers for it as failed.
        """
        try:
            measured = self._costs(config, seed)
            sound = all(math.isfinite(metric["value"]) for metric in measured)
        except (ArithmeticError, TypeError, ValueError):
            sound = False
        if not sound:
            raise _Uncomputable
        return measured

    def _costs(self, config: Mapping[str, Any], seed: int) -> list[dict[str, Any]]:
        """A smooth bowl around ``optimum`` per numeric knob, plus seeded noise."""
        knobs = {knob["name"]: knob for knob in self.manifest["platform"]["knobs"]}
        optimum = self.config.get("optimum", {})
        defaults = self.config.get("defaults", {})
        distance = 0.0
        for name, knob in sorted(knobs.items()):
            if knob["type"] not in NUMERIC:
                continue
            value = config.get(name, defaults.get(name, knob["min"]))
            best, span = _bowl(knob, optimum)
            distance += ((value - best) / span) ** 2
        noise = self.config.get("noise", 0.0)
        period = self.manifest["task"]["constraints"]["clocks"][0]["period_ns"]

        def jitter(label: str) -> float:
            if not noise:
                return 1.0
            seedling = canonical_bytes({"seed": seed, "label": label, "config": dict(config)})
            unit = int.from_bytes(hashlib.sha256(seedling).digest()[:8], "big") / 2**64
            return 1.0 + noise * (2 * unit - 1)

        slack = period * (0.08 - 0.6 * distance) * jitter("slack")
        area = 1000.0 * (1.0 + 0.3 * distance) * jitter("area")
        energy = 2.5 * (1.0 + 0.4 * distance) * jitter("energy")
        corner = self.manifest["platform"]["corners"][0]["name"]
        mode = self.manifest["task"]["constraints"]["modes"][0]
        at = {"corner": corner, "mode": mode}
        return [
            {"name": "setup_slack", "value": _round(slack), "unit": "ns", **at},
            {"name": "effective_period", "value": _round(period - slack), "unit": "ns", **at},
            {"name": "cell_area", "value": _round(area), "unit": "um^2"},
            {"name": "energy_per_op", "value": _round(energy), "unit": "pJ", **at},
        ]

    # -- persistence -------------------------------------------------------

    def _path(self, lease: str) -> Path:
        safe = hashlib.sha256(lease.encode("utf-8")).hexdigest()[:24]
        return self.root / f"{safe}.json"

    def _load(self, lease: str) -> dict[str, Any] | None:
        """The job saved for a lease. None if there is none.

        A file that is there and names no job of this lease is not guessed
        at: the worker says that it cannot tell what it holds, and the
        controller stops, as for a worker it cannot reach.
        """
        try:
            job = _job_of(self._path(lease).read_text(encoding="utf-8"), lease)
        except FileNotFoundError:
            return None
        except (OSError, ValueError):
            job = None
        if job is None:
            raise WorkerError("the job saved for this lease cannot be read", transient=False)
        return job

    def _by_job(self, job: str) -> dict[str, Any]:
        lease = job.removeprefix("job-")
        held = self._load(lease)
        if held is None or held["job"] != job:
            raise WorkerError(f"unknown job {job}", transient=False)
        fault = (held["fault"] or {}) if self._usable(held) else {}
        if fault.get("kind") == "forget":
            held["polls"] += 1
            self._save(held)
            raise WorkerError("the worker no longer knows this job", transient=False)
        return held

    def _save(self, job: Mapping[str, Any]) -> None:
        path = self._path(job["lease"])
        handle, temporary = tempfile.mkstemp(dir=self.root, prefix=".tmp-")
        with os.fdopen(handle, "w", encoding="utf-8") as out:
            json.dump(job, out)
        os.replace(temporary, path)


def _round(value: float) -> float:
    return float(f"{value:.6g}") if math.isfinite(value) else value
