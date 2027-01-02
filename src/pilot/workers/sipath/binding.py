# SPDX-License-Identifier: Apache-2.0
"""Hold the manifest's platform profile to what SiPath resolved for a run.

A campaign manifest freezes a platform profile: the PDK and its release, the
digest of each library, of the extraction rules and of each signoff deck. A
worker pointed at a design is pointed at whatever PDK that design names, and
nothing in the job says which. So before a worker admits a campaign, and
again whenever a controller resumes one, the profile is compared with the
record SiPath keeps of the run it just made: the PDK's name, the release
SiPath states, and the content of every input file it read.

Nothing here names a platform. Every member compared is data of the profile.

What can be compared, and how:

``pdk.name``
    The PDK SiPath resolved the design for.

``pdk.revision``
    Must name the release SiPath states of the installed tree: the release
    is the revision, or one of its words.

``decks.*``
    Each is the sha256 of one file, the deck of one check. A digest that is
    found among the files the run read does not say which check's deck it
    is, so the worker's settings name the file of each (``platform_files``,
    member ``decks``), and the digest must be the content of that file as
    the run read it. Two checks may name one file. SiPath keeps the leading
    digits of a file's sha256, and the comparison is over the digits it
    kept, never fewer than sixteen.

``extraction.rules`` and ``libraries[].digest``
    Each is the digest of a set of files (``files_digest``). A digest does
    not say which files it is of, so the worker's settings name them
    (``platform_files``), by their paths below the PDK tree. A named file
    the run read is hashed where SiPath read it and held to the digits SiPath
    kept, so a file exchanged since is found. One the run did not read, such
    as a view of a corner the flow does not use, is hashed in the tree SiPath
    states it ran on. The digest of the set must then be the one the profile
    states. A set the settings name no files for, or none that the run read,
    cannot be held to anything and is refused as that.

A refusal names the member of the manifest and what is wrong with it. It
repeats no path, no digest and nothing else that was supplied.

What this does not show: that the profile lists every file a result depends
on. It shows that what the profile does state is what the run was made from.
"""

from __future__ import annotations

import hashlib
import posixpath
from collections.abc import Callable, Mapping, Sequence
from typing import Any

from pilot.canonical import DIGEST_PREFIX, digest

KEPT_DIGITS = 16
"""The fewest digits of a sha256 a comparison with SiPath's record is made over."""


def files_digest(files: Mapping[str, str]) -> str:
    """One digest for a set of files: the digest of their names and sha256 digests.

    ``files`` maps the path of each file below the PDK tree to its
    ``sha256:`` digest. A profile builder and the worker that checks the
    profile both use this, with the same names.
    """
    return digest(dict(files))


def sha256_file(path: str) -> str:
    sha = hashlib.sha256()
    with open(path, "rb") as source:
        while block := source.read(1 << 20):
            sha.update(block)
    return DIGEST_PREFIX + sha.hexdigest()


def _same_content(stated: Any, kept: Any) -> bool:
    """Whether a sha256 digest is the content SiPath recorded under its leading digits."""
    digits = stated.partition(":")[2] if isinstance(stated, str) else ""
    return isinstance(kept, str) and len(kept) >= KEPT_DIGITS and digits.startswith(kept)


def _set_problem(
    stated: Any,
    names: Any,
    recorded: Mapping[str, Any],
    tree: Any,
    read: Callable[[str], str],
) -> str | None:
    """Why a set digest of the profile is not that of the installed files. None if it is."""
    if not isinstance(names, Sequence) or isinstance(names, str) or not names:
        return (
            "cannot be held to the run: the worker's 'platform_files' names no files for it, "
            "and a digest does not say which files it is of"
        )
    found, among = {}, 0
    for number, name in enumerate(names):
        which = f"file {number} that 'platform_files' names for it"
        paths = [
            path
            for path in recorded
            if isinstance(path, str) and (path == name or path.endswith("/" + name))
        ]
        if len(paths) > 1:
            return f"cannot be held to the run: {which} is more than one file the run read"
        if paths:
            path, kept = paths[0], recorded[paths[0]]
        elif isinstance(tree, str) and tree:
            path, kept = posixpath.join(tree, name), None
        else:
            return f"cannot be held to the run: {which} is not a file the run read"
        try:
            content = read(path)
        except OSError:
            return f"cannot be held to the run: {which} cannot be read in the installed PDK"
        if kept is not None:
            if not _same_content(content, kept):
                return f"cannot be held to the run: {which} was changed after SiPath read it"
            among += 1
        found[name] = content
    if not among:
        return "cannot be held to the run: 'platform_files' names no file for it that the run read"
    if files_digest(found) != stated:
        return "is not the digest of the installed files that 'platform_files' names for it"
    return None


def _deck_problem(stated: Any, name: Any, recorded: Mapping[str, Any]) -> str | None:
    """Why a deck digest of the profile is not the deck the run read for that check."""
    if not relative_name(name):
        return (
            "cannot be held to the run: the worker's 'platform_files' names no file for it, "
            "and a digest does not say which check's deck it is"
        )
    paths = [
        path
        for path in recorded
        if isinstance(path, str) and (path == name or path.endswith("/" + name))
    ]
    if len(paths) > 1:
        return (
            "cannot be held to the run: the file 'platform_files' names for it is more than "
            "one file the run read"
        )
    if not paths:
        return "cannot be held to the run: the file 'platform_files' names for it was not read"
    if not _same_content(stated, recorded[paths[0]]):
        return "is not the content of the file the run read as that deck"
    return None


def platform_problems(
    profile: Mapping[str, Any],
    graph: Mapping[str, Any],
    named: Mapping[str, Any] | None = None,
    read: Callable[[str], str] = sha256_file,
) -> list[str]:
    """Why a run was not made on the platform the manifest freezes. Empty if it was.

    ``graph`` is the run's record as SiPath wrote it. ``named`` is the
    worker's ``platform_files`` setting: the files of each library and of the
    extraction rules, by their paths below the PDK tree, and the file of each
    deck. ``read`` gives the
    sha256 of a file by its path.
    """
    named = named if isinstance(named, Mapping) else {}
    provenance = graph.get("provenance")
    provenance = provenance if isinstance(provenance, Mapping) else {}
    installed = provenance.get("pdk_release")
    installed = installed if isinstance(installed, Mapping) else {}
    release, tree = installed.get("version"), installed.get("tree")
    inputs = graph.get("inputs")
    recorded = inputs.get("files") if isinstance(inputs, Mapping) else None
    recorded = recorded if isinstance(recorded, Mapping) else {}

    problems = []
    if graph.get("pdk") != profile["pdk"]["name"]:
        # A fixture of another platform: nothing else of the profile can hold either.
        return ["/platform/pdk/name is not the PDK SiPath resolves the design for"]
    revision = profile["pdk"]["revision"]
    if not isinstance(release, str) or not release or release not in (revision, *revision.split()):
        problems.append("/platform/pdk/revision does not name the PDK release SiPath states")
    if not recorded:
        problems.append(
            "/platform cannot be held to the run: SiPath recorded no input files for it"
        )
        return problems

    decks = named.get("decks")
    decks = decks if isinstance(decks, Mapping) else {}
    for deck, stated in sorted(profile["decks"].items()):
        fault = _deck_problem(stated, decks.get(deck), recorded)
        if fault:
            problems.append(f"/platform/decks/{deck} {fault}")
    rules = profile["extraction"]["rules"]
    fault = _set_problem(rules, named.get("rules"), recorded, tree, read)
    if fault:
        problems.append(f"/platform/extraction/rules {fault}")
    libraries = named.get("libraries")
    libraries = libraries if isinstance(libraries, Mapping) else {}
    for number, library in enumerate(profile["libraries"]):
        names = libraries.get(library["name"])
        fault = _set_problem(library["digest"], names, recorded, tree, read)
        if fault:
            problems.append(f"/platform/libraries/{number}/digest {fault}")
    return problems


def relative_name(name: Any) -> bool:
    """Whether a setting names a file by a path below a tree: relative, plain, no way out."""
    if not isinstance(name, str) or not name or "\0" in name or name.startswith("/"):
        return False
    return posixpath.normpath(name) == name and not name.startswith("..") and name != "."
