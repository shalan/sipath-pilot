# SPDX-License-Identifier: Apache-2.0
"""Verify an offline evidence bundle (plan section 18).

A bundle is evidence, and it travels: unlike a campaign directory it is not
taken to be what this program wrote. Verification needs the bundle directory
and nothing else. No campaign database, no worker and no network are used.

Three things are reported separately.

``integrity``
    The bundle agrees with itself. The index is a valid record of the
    contract revision this build holds and its inventory binds it. The
    manifest and each verdict have the digest the index names. The ledger
    file holds exactly the interval the index states, its events chain from
    the genesis value to the stated head, each is a valid event of this
    campaign, and together they are a history a controller writes. The
    candidate is the attempt that history nominates, with its lineage. Each
    verdict qualifies against the manifest and says what the final grade
    that cites it says. Every included file has the length and the digest the
    index states, and the directory holds no file the index does not list.
    Each cost a final grade states is the one the carried job reports give:
    at level L0 those of the baseline and of the candidate, above it that of
    the baseline and the report of the rerun the verdict cites. A score's
    terms are costs the grade states. Where a report that is needed is
    withheld, the costs are not compared.

``anchor``
    The bundle is the one that was exported. A review record, kept where the
    holder of the bundle cannot change it, retains the manifest digest, the
    bounds and head of the ledger interval and the inventory. A chain that
    was rewritten from some event on verifies on its own; only the retained
    head shows it. Without a review record this is not checked, and the
    bundle is consistent with itself and no more.

``evidence``
    Every reference resolves. An object an event cites is listed in the
    index and, where it is carried, is a record of the kind that member
    cites: a completion's report is a job report and not a result. A verdict
    a final grade cites is carried, and every artifact a
    carried job report, result or verdict names is listed with that length.
    An object listed as withheld resolves and is counted: it is declared, it
    is unverified, and a bundle with one is not a full offline audit.

Each result names the first thing that is wrong: a path in the bundle, an
event of the ledger or a member of a record.

What this cannot show: that the tools ran honestly, or that a withheld object
is what its digest says.
"""

from __future__ import annotations

import hashlib
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from pilot.bundle import CITING, INDEX, REFERENCES, lineage
from pilot.canonical import DIGEST_PREFIX, FormatError, digest, strict_loads
from pilot.contracts import Issue, check_record, qualify_verdict
from pilot.contracts.evidence import anchor_mismatch, bundle_gaps, verify_chain
from pilot.contracts.registry import contract_identity
from pilot.controller.grade import cost
from pilot.controller.state import LedgerError, State, replay

OK = "ok"
FAILED = "failed"
UNCHECKED = "not checked"

_RECORDS = {
    "execution": ("pilot.execution/v1", "an execution record"),
    "report": ("pilot.job-report/v1", "a job report"),
    "result": ("pilot.result/v1", "a result"),
    "observation": ("pilot.observation/v1", "an observation"),
    "proposal": ("pilot.proposal/v1", "a proposal"),
    "redaction": ("pilot.redaction/v1", "a redaction record"),
}
"""The record each member of a payload cites, where it cites a record of one kind.

A ``reply`` is the line a policy sent and a ``content`` is what a read
returned, as they came: neither has a form of its own.
"""
_CHAIN = {
    "sequence": "is out of order: its sequence number is not the one this place in the ledger has",
    "campaign": "belongs to another campaign than the events before it",
    "prev": "does not follow the event before it: it chains from another digest",
    "digest": "was changed after it was sealed: its digest is not that of its content",
}
_ANCHOR = {
    "/campaign": "the bundle is of another campaign than the one retained",
    "/manifest": "the bundle carries another manifest than the one retained",
    "/ledger/first_sequence": "the bundle's interval starts at another event than the one retained",
    "/ledger/last_sequence": "the bundle's interval ends at another event than the one retained",
    "/ledger/count": "the bundle carries another number of events than was retained",
    "/ledger/start_prev": "the bundle's interval chains from another digest than the one retained",
    "/ledger/head": "the bundle's chain ends in another head than the one retained: "
    "it was rewritten or cut after the export",
    "/inventory": "the bundle's index is not the one that was exported: its inventory differs",
}


@dataclass(frozen=True)
class Result:
    """One of the three answers: its status, what it covers and the first fault."""

    status: str
    detail: str
    where: str | None = None

    def as_dict(self) -> dict[str, Any]:
        return {"status": self.status, "detail": self.detail, "where": self.where}


@dataclass(frozen=True)
class Verification:
    bundle: str
    campaign: str | None
    integrity: Result
    anchor: Result
    evidence: Result
    #: Objects the index declares and does not include. None if that could not be told.
    withheld: int | None

    @property
    def verified(self) -> bool:
        """Nothing that was checked failed, and integrity and evidence were checked."""
        return (
            self.integrity.status == OK
            and self.evidence.status == OK
            and self.anchor.status != FAILED
        )

    @property
    def anchored(self) -> bool:
        return self.anchor.status == OK

    @property
    def full_audit(self) -> bool:
        return self.verified and self.anchored and self.withheld == 0

    def as_dict(self) -> dict[str, Any]:
        return {
            "bundle": self.bundle,
            "campaign": self.campaign,
            "verified": self.verified,
            "anchored": self.anchored,
            "full_audit": self.full_audit,
            "withheld": self.withheld,
            "integrity": self.integrity.as_dict(),
            "anchor": self.anchor.as_dict(),
            "evidence": self.evidence.as_dict(),
        }


def counted(objects: int) -> str:
    """``1 object is`` or ``3 objects are``, to begin what is said of them."""
    return "1 object is" if objects == 1 else f"{objects} objects are"


class _Bad(Exception):
    """The first fault of one of the three checks."""

    def __init__(self, where: str, reason: str) -> None:
        super().__init__(f"{where}: {reason}")
        self.where = where
        self.reason = reason


@dataclass
class _Held:
    """A bundle whose integrity holds, as read."""

    root: Path
    index: dict[str, Any]
    events: list[dict[str, Any]]
    #: Each carried verdict by digest: its path in the bundle and the record.
    verdicts: dict[str, tuple[str, dict[str, Any]]]
    files: int


def verify(
    bundle: Path | str, review: bytes | None = None, redaction: bytes | None = None
) -> Verification:
    """Check the bundle directory, against the bytes of its review record if given.

    ``redaction`` is the redaction record of a restricted export, which its
    review record cites.
    """
    root = Path(bundle)
    index = None
    held = None
    try:
        index = _index(root)
        held = _integrity(root, index)
        integrity = Result(
            OK, f"{len(held.events)} events and {held.files} files are what the index states"
        )
    except _Bad as bad:
        integrity = Result(FAILED, bad.reason, bad.where)

    if review is None:
        anchor = Result(
            UNCHECKED, "no review record was given: the bundle is only shown consistent with itself"
        )
    elif index is None:
        anchor = Result(UNCHECKED, "the index of the bundle cannot be used")
    else:
        try:
            anchor = _anchor(index, review, redaction)
        except _Bad as bad:
            anchor = Result(FAILED, bad.reason, bad.where)

    withheld = None if index is None else sum("withheld" in e for e in index["artifacts"])
    if held is None:
        evidence = Result(UNCHECKED, "the integrity of the bundle failed")
    else:
        try:
            _evidence(held)
            detail = "every reference resolves"
            if withheld:
                detail += (
                    f"; {counted(withheld)} declared as withheld and unverified: "
                    "not a full offline audit"
                )
            evidence = Result(OK, detail)
        except _Bad as bad:
            evidence = Result(FAILED, bad.reason, bad.where)
    campaign = None if index is None else index["campaign"]
    return Verification(str(root), campaign, integrity, anchor, evidence, withheld)


# -- reading ------------------------------------------------------------------------


def _file(root: Path, path: str) -> Path:
    """A regular file of the bundle. The index cannot lead anywhere else."""
    target = root / path
    try:
        inside = target.resolve().is_relative_to(root.resolve())
    except (OSError, RuntimeError):
        # A link that leads to itself: an error of the system up to Python 3.12's
        # RuntimeError, and the same fault either way.
        raise _Bad(path, "cannot be followed to a file: it is a link that leads nowhere") from None
    if not inside:
        raise _Bad(path, "leads outside the bundle")
    if target.is_symlink() or not target.is_file():
        raise _Bad(path, "is listed in the index and is not a file of the bundle")
    return target


def _read(root: Path, path: str) -> bytes:
    try:
        return _file(root, path).read_bytes()
    except OSError as exc:
        raise _Bad(path, f"cannot be read: {exc.strerror or exc}") from exc


def _parse(content: bytes, where: str) -> dict[str, Any]:
    try:
        record = strict_loads(content)
    except FormatError as exc:
        raise _Bad(where, f"is not a JSON record: {exc}") from exc
    if not isinstance(record, dict):
        raise _Bad(where, "is not a JSON object")
    return record


def _first(issues: list[Issue], where: str) -> None:
    if issues:
        issue = issues[0]
        raise _Bad(f"{where} {issue.pointer or '/'}", f"{issue.code}: {issue.message}")


def _sha256(path: Path) -> str:
    sha = hashlib.sha256()
    with open(path, "rb") as source:
        while block := source.read(1 << 20):
            sha.update(block)
    return DIGEST_PREFIX + sha.hexdigest()


# -- integrity ----------------------------------------------------------------------


def _index(root: Path) -> dict[str, Any]:
    if not (root / INDEX).is_file():
        raise _Bad(INDEX, "is missing: this is not a bundle")
    index = _parse(_read(root, INDEX), INDEX)
    ours = contract_identity()
    stated = index.get("contracts")
    if isinstance(stated, dict) and stated != ours:
        raise _Bad(
            f"{INDEX} /contracts",
            "the bundle was written under another contract revision than this build holds, "
            f"which is revision {ours['revision']} ({ours['digest']})",
        )
    _first(check_record(index, "pilot.bundle/v1"), INDEX)
    if index["ledger"]["interval"] != "full":
        raise _Bad(f"{INDEX} /ledger/interval", "this version verifies a full interval only")
    return index


def _integrity(root: Path, index: dict[str, Any]) -> _Held:
    path = index["manifest"]["path"]
    manifest = _parse(_read(root, path), path)
    if digest(manifest) != index["manifest"]["digest"]:
        raise _Bad(path, "is not the manifest the index names: its digest differs")
    _first(check_record(manifest, "pilot.campaign/v1"), path)
    if manifest["campaign"] != index["campaign"]:
        raise _Bad(f"{INDEX} /campaign", "is not the campaign of the manifest")

    events = _ledger(root, index)
    try:
        state = replay(events)
    except LedgerError as exc:
        where = _event(index, exc.sequence - index["ledger"]["first_sequence"], exc.sequence)
        raise _Bad(where, f"is not what a controller writes here: {exc.reason}") from exc
    except (KeyError, TypeError, ValueError, IndexError) as exc:
        raise _Bad(index["ledger"]["path"], "is not a history that can be replayed") from exc
    if state.contracts != index["contracts"]:
        raise _Bad(f"{INDEX} /contracts", "is not the revision the ledger was frozen under")
    nominated = None if state.nomination is None else state.nomination.get("attempt")
    if nominated is None or index["candidate"]["attempt"] != nominated:
        raise _Bad(f"{INDEX} /candidate/attempt", "is not the attempt the ledger nominates")
    if index["candidate"]["lineage"] != lineage(events, nominated):
        raise _Bad(f"{INDEX} /candidate/lineage", "is not the lineage of the candidate")

    verdicts = _verdicts(root, index, manifest, nominated)
    graded = set()
    for position, event in enumerate(events):
        if event["kind"] != "final_grade":
            continue
        name = event["payload"]["verdict"]
        graded.add(name)
        if name not in verdicts:
            continue  # An unresolved reference: the evidence check names it.
        for member in ("scope", "level", "eligible"):
            if event["payload"][member] != verdicts[name][1][member]:
                raise _Bad(
                    f"{_event(index, position, event['sequence'])} /payload/{member}",
                    "differs from the verdict the event cites",
                )
    for number, entry in enumerate(index["verdicts"]):
        if entry["digest"] not in graded:
            raise _Bad(f"{INDEX} /verdicts/{number}", "no final grade of the ledger cites it")

    listed = {INDEX, path, index["ledger"]["path"], *(e["path"] for e in index["verdicts"])}
    for entry in index["artifacts"]:
        if "path" not in entry:
            continue
        listed.add(entry["path"])
        target = _file(root, entry["path"])
        try:
            size = target.stat().st_size
            if size != entry["bytes"]:
                raise _Bad(
                    entry["path"],
                    f"is {size} bytes long where the index states {entry['bytes']}",
                )
            if _sha256(target) != entry["digest"]:
                raise _Bad(
                    entry["path"],
                    "was changed: its bytes do not have the digest the index states",
                )
        except OSError as exc:
            raise _Bad(entry["path"], f"cannot be read: {exc.strerror or exc}") from exc
    for found in sorted(root.rglob("*")):
        if found.is_dir() and not found.is_symlink():
            continue
        name = found.relative_to(root).as_posix()
        if name not in listed:
            raise _Bad(name, "is in the bundle and not listed in the index")
    _candidate(root, index, state, nominated, verdicts)
    _costs(root, index, manifest, state, events, verdicts)
    return _Held(root, index, events, verdicts, len(listed))


def _candidate(
    root: Path,
    index: dict[str, Any],
    state: State,
    nominated: str,
    verdicts: dict[str, tuple[str, dict[str, Any]]],
) -> None:
    """Hold what each verdict says its candidate is to the candidate's carried job report.

    A verdict names its candidate by attempt, run, attempt graph and
    artifacts. The grader takes the last three from the job report the ledger
    records for the nominated attempt, at every level, so a verdict that
    names another run, graph or artifact grades something else under the
    candidate's name.
    """
    name = state.attempts[nominated].report
    path = next(
        (e["path"] for e in index["artifacts"] if e["digest"] == name and "path" in e), None
    )
    if path is None:
        return  # The report is withheld: declared, unverified, and counted as such.
    report = _parse(_read(root, path), path)
    _first(check_record(report, "pilot.job-report/v1"), path)
    for where, verdict in verdicts.values():
        stated = verdict["candidate"]
        for member in ("run", "graph"):
            if stated[member] != report[member]:
                raise _Bad(
                    f"{where} /candidate/{member}",
                    f"is not the {member} the carried job report of the candidate states",
                )
        ours, theirs = stated["artifacts"], report["artifacts"]
        for number, item in enumerate(ours):
            if number >= len(theirs) or item != theirs[number]:
                raise _Bad(
                    f"{where} /candidate/artifacts/{number}",
                    "is not the artifact the carried job report of the candidate names there",
                )
        if len(ours) != len(theirs):
            raise _Bad(
                f"{where} /candidate/artifacts",
                f"names {len(ours)} artifacts where the carried job report of the candidate "
                f"names {len(theirs)}",
            )


def _costs(
    root: Path,
    index: dict[str, Any],
    manifest: dict[str, Any],
    state: State,
    events: list[dict[str, Any]],
    verdicts: dict[str, tuple[str, dict[str, Any]]],
) -> None:
    """Hold the costs of each final grade to the job reports the bundle carries.

    A grade asked at L0 recomputes from the stored reports: both sides of a
    cost are what the reports the ledger records for the baseline and for the
    candidate give. A grade asked above L0 ran the candidate's checks again:
    the candidate's side is what a report of the rerun gives, which is a job
    report one of the verdict's checks that reached above L0 cites, and the
    baseline's side is what the baseline's stored report gives, as at L0. A
    grade may leave a cost out; one it states must be so derived. A score is
    held to the costs: each of its terms is one of them.

    The rerun itself is not repeated here. What is shown is that the event
    and the verdict say what the carried report of the rerun says.
    """
    carried = {entry["digest"]: entry["path"] for entry in index["artifacts"] if "path" in entry}

    def report_at(name: str | None) -> dict[str, Any] | None:
        path = carried.get(name) if name is not None else None
        if path is None:
            return None
        report = _parse(_read(root, path), path)
        _first(check_record(report, "pilot.job-report/v1"), path)
        return report

    for position, event in enumerate(events):
        if event["kind"] != "final_grade" or event["payload"]["verdict"] not in verdicts:
            continue
        verdict = verdicts[event["payload"]["verdict"]][1]
        where = _event(index, position, event["sequence"])
        baseline = report_at(state.attempts[state.baseline].report)
        if baseline is None:
            continue  # A report is withheld: declared, unverified, and counted as such.
        if all(check["requested"] == "L0" for check in verdict["checks"]):
            candidate = report_at(state.attempts[event["attempt"]].report)
            if candidate is None:
                continue
            measured = [candidate]
            source = "the carried reports of the baseline and of the candidate"
        else:
            measured = _reruns(root, carried, verdict)
            source = (
                "the carried report of the baseline and a report of the rerun that the "
                "verdict cites"
            )
            if event["payload"]["costs"] and not measured:
                # Asked above L0, and no check reached above it on a report of a rerun:
                # nothing says these costs were measured again, and they are not taken
                # as if they had been.
                raise _Bad(
                    f"{where} /payload/costs/0",
                    "is a cost of a grade asked above L0 whose verdict cites no report of a "
                    "rerun for a check that reached above L0",
                )
        given = []
        for wanted in manifest["measurement"]["objective"]["costs"]:
            before = cost(baseline, wanted)
            for report in measured:
                after = cost(report, wanted)
                if before is not None and after is not None:
                    given.append({**wanted, "baseline": before, "candidate": after})
        stated_costs = event["payload"]["costs"]
        for number, stated in enumerate(stated_costs):
            if stated not in given:
                raise _Bad(
                    f"{where} /payload/costs/{number}", f"is not what {source} give for that cost"
                )
        score = verdict["score"]
        for term in ("energy", "performance", "area") if score is not None else ():
            sides = {member: score[term][member] for member in ("baseline", "candidate", "unit")}
            if not any(
                all(stated.get(member) == value for member, value in sides.items())
                for stated in stated_costs
            ):
                raise _Bad(
                    f"{verdicts[event['payload']['verdict']][0]} /score/{term}",
                    "is not a cost the final grade states for this verdict",
                )


def _reruns(root: Path, carried: Mapping[str, str], verdict: Mapping[str, Any]) -> list[Any]:
    """The job reports of a rerun that a verdict's checks above L0 cite and the bundle carries."""
    found: dict[str, Any] = {}
    for check in verdict["checks"]:
        if check["achieved"] in (None, "L0"):
            continue
        for name in check["evidence"]:
            path = carried.get(name)
            if path is None or name in found:
                continue
            try:
                record = strict_loads(_read(root, path))
            except FormatError:
                continue  # Evidence that is no record: a log, a tool's own file.
            if isinstance(record, dict) and record.get("schema") == "pilot.job-report/v1":
                _first(check_record(record, "pilot.job-report/v1"), path)
                found[name] = record
    return list(found.values())


def _event(index: Mapping[str, Any], position: int, sequence: Any = None) -> str:
    """How an event of the ledger file is named: by its sequence number and its line."""
    where = f"{index['ledger']['path']} line {position + 1}"
    return where if sequence is None else f"{where} (event {sequence})"


def _ledger(root: Path, index: dict[str, Any]) -> list[dict[str, Any]]:
    ledger = index["ledger"]
    path = ledger["path"]
    lines = _read(root, path).split(b"\n")
    if lines and lines[-1] == b"":
        lines.pop()
    events = [_parse(line, _event(index, position)) for position, line in enumerate(lines)]
    fault = verify_chain(events, ledger["start_prev"], ledger["first_sequence"])
    if fault is not None:
        raise _Bad(_event(index, fault.index, fault.sequence), _CHAIN[fault.reason])
    if len(events) != ledger["count"]:
        cut = "it was cut short" if len(events) < ledger["count"] else "events were added"
        raise _Bad(
            path,
            f"holds {len(events)} events where the index states {ledger['count']}: {cut}",
        )
    if events[-1]["digest"] != ledger["head"]:
        raise _Bad(f"{INDEX} /ledger/head", "is not the digest of the last event carried")
    for position, event in enumerate(events):
        where = _event(index, position, event["sequence"])
        _first(check_record(event, "pilot.ledger-event/v1"), where)
        if event["manifest"] != index["manifest"]["digest"]:
            raise _Bad(f"{where} /manifest", "names another manifest than the one carried")
        if event["campaign"] != index["campaign"]:
            raise _Bad(f"{where} /campaign", "names another campaign than the index")
    return events


def _verdicts(
    root: Path, index: dict[str, Any], manifest: dict[str, Any], nominated: str
) -> dict[str, tuple[str, dict[str, Any]]]:
    out = {}
    for entry in index["verdicts"]:
        path = entry["path"]
        verdict = _parse(_read(root, path), path)
        if digest(verdict) != entry["digest"]:
            raise _Bad(path, "is not the verdict the index names: its digest differs")
        _first(qualify_verdict(verdict, manifest), path)
        if verdict["candidate"]["attempt"] != nominated:
            raise _Bad(f"{path} /candidate/attempt", "grades another attempt than the candidate")
        out[entry["digest"]] = (path, verdict)
    return out


# -- anchor -------------------------------------------------------------------------


def _anchor(index: dict[str, Any], review: bytes, redaction: bytes | None) -> Result:
    name = "review record"
    record = _parse(review, name)
    _first(check_record(record, "pilot.review-record/v1"), name)
    differing = anchor_mismatch(index, record)
    if differing:
        raise _Bad(f"{name} {differing[0]}", _ANCHOR[differing[0]])
    detail = "the manifest, the interval, its head and the inventory are the ones retained"
    cited = record.get("redaction")
    if redaction is None:
        if cited is not None:
            raise _Bad(
                f"{name} /redaction",
                "the record anchors a restricted export: give its redaction record",
            )
        return Result(OK, detail)

    name = "redaction record"
    removed = _parse(redaction, name)
    _first(check_record(removed, "pilot.redaction/v1"), name)
    if digest(removed) != cited:
        raise _Bad(name, "is not the redaction record the review record cites")
    if removed["campaign"] != index["campaign"]:
        raise _Bad(f"{name} /campaign", "is of another campaign than the bundle")
    if removed["redacted_inventory"] != index["inventory"]:
        raise _Bad(f"{name} /redacted_inventory", "is not the inventory of this bundle")
    withheld = {entry["digest"] for entry in index["artifacts"] if "withheld" in entry}
    for number, entry in enumerate(removed["entries"]):
        where = f"{name} /entries/{number}"
        if entry["target"] != "artifact":
            raise _Bad(where, "replaces a field, which this version cannot check")
        if entry["digest"] not in withheld:
            raise _Bad(where, "names an object the bundle does not declare as withheld")
    return Result(OK, f"{detail}; the redaction record is the one cited and fits the index")


# -- evidence -----------------------------------------------------------------------


def _evidence(held: _Held) -> None:
    index = held.index
    listed = {entry["digest"]: entry for entry in index["artifacts"]}

    def named(item: Mapping[str, Any], where: str) -> None:
        """An artifact a carried record names with its length."""
        entry = listed.get(item["digest"])
        if entry is None:
            raise _Bad(where, "names an object the bundle does not list")
        if entry["bytes"] != item["bytes"]:
            raise _Bad(where, "states another length than the index does for that object")

    for position, event in enumerate(held.events):
        where = _event(index, position, event["sequence"])
        payload = event["payload"]
        if event["kind"] == "final_grade" and payload["verdict"] not in held.verdicts:
            raise _Bad(f"{where} /payload/verdict", "cites a verdict the bundle does not carry")
        for member in REFERENCES:
            name = payload.get(member)
            if not isinstance(name, str):
                continue
            entry = listed.get(name)
            if entry is None:
                raise _Bad(f"{where} /payload/{member}", "cites an object the bundle does not list")
            if member not in _RECORDS or "path" not in entry:
                continue
            schema, kind = _RECORDS[member]
            try:
                record = _parse(_read(held.root, entry["path"]), entry["path"])
            except _Bad as bad:
                record = None
                reason = bad.reason
            if record is not None:
                issues = check_record(record, schema)
                reason = f"{issues[0].code} at {issues[0].pointer or '/'}" if issues else None
            if reason is not None:
                raise _Bad(
                    f"{where} /payload/{member}",
                    f"cites {entry['path']}, which is not {kind}: {reason}",
                )
            if member in CITING:
                for number, item in enumerate(record.get("artifacts", [])):
                    named(item, f"{entry['path']} /artifacts/{number}")
    for path, verdict in held.verdicts.values():
        gaps = bundle_gaps(index, verdict)
        if gaps:
            raise _Bad(f"{path} {gaps[0]}", "cites an object the bundle does not list")
        for number, item in enumerate(verdict["candidate"]["artifacts"]):
            named(item, f"{path} /candidate/artifacts/{number}")
