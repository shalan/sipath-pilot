# The evidence bundle

A campaign directory holds a database, an object store and a worker's files, on the machine that ran it. A bundle is what leaves that machine: one directory that carries the campaign's ledger and everything it cites, so that someone else can check it (plan §18). `pilot export` writes it and `pilot verify` checks it. This page covers what a bundle holds, how an export is recorded, what verification reports, and what neither command does.

```bash
pilot grade build/run
pilot export --dir build/run --out build/run-bundle
pilot verify build/run-bundle --review build/run-bundle.review.json
```

A campaign directory is taken to be what this program wrote. A bundle is not: it is evidence, it travels, and `pilot verify` is where a change to it has to be found and named.

## What a bundle holds

```
bundle.json                 the index, a pilot.bundle/v1
manifest.json               the frozen campaign manifest
ledger.ndjson               the events of the interval, one to a line
verdicts/<hex>.json         each verdict a final grade cites
objects/sha256/<hex>        every other object the bundle cites and includes
```

The manifest, each verdict and each object is canonical JSON or the bytes as they were kept, so the SHA-256 of the file is the digest it is cited by. The ledger is bound by its chain, and the index by its `inventory`.

| Part | Contents |
| --- | --- |
| Ledger | Every event from the first to the last one that is not itself an export. The interval is always `full`: claims about total cost, discarded attempts and the choice of the winner need all of it. |
| Candidate | The nominated attempt and its lineage: the sequence numbers of its events and of the events of every attempt it descends from, as the reservations state. |
| Verdicts | The verdict each `final_grade` event cites. |
| Objects | Everything else an event cites by digest, listed under `artifacts` with its role, digest and length. |

An event cites an object in these members of its payload, and the index lists the object under this role:

| Member | Role | What it is |
| --- | --- | --- |
| `execution` | `execution` | The effective execution environment of the preflight. |
| `report` | `job_report` | A worker's report of a job. |
| `result` | `result` | The result record of an attempt or a reply. |
| `observation` | `observation` | What a policy was shown. |
| `reply` | `reply` | The line a policy answered with, as it was received. |
| `proposal` | `proposal` | The proposal read from that line. |
| `content` | `read_content` | A report a policy asked to read, as delivered. |
| `redaction` | `redaction` | The redaction record of an earlier restricted export. |

A job report and a result name artifacts: a netlist, a layout, a parasitics file. Each is listed under the role its report gives it. So is everything a verdict cites, under the role `evidence` if no event or report named it first. An object is listed once, under the role of its first citation.

The other digests of a payload are identities, not objects: `spec` of a job, `policy_command`, the `inventory` of an export.

### Included or withheld

An object is either included, with its `path`, or `withheld`, with a reason. A withheld object is listed with its digest and length, so every reference to it resolves, but its bytes are not there to check.

- The exporter asks the worker for the bytes of each artifact (`Worker.artifact(digest)`) and checks them against the digest. The SiPath worker hands out what its jobs kept under `artifacts/`.
- **The simulated worker keeps no file.** Its reports name a netlist by the digest of bytes it never wrote. The exporter declares every such artifact `withheld` with the reason `other`. A bundle of a simulated campaign is therefore complete in its records and never a full audit.
- A restricted export withholds more, by role. See below.

## An export is recorded

A bundle is a function of the campaign and of nothing else. Its index states as `created` the time of the last event it carries, not the time the command ran. Exporting the same campaign twice gives the same files and the same `inventory`.

That is what makes the command repeatable. It does three things, and each can be done again:

1. It writes the bundle beside its final place, in a staging directory of its own, and renames it into place whole.
2. It appends an `export` event to the ledger: the inventory of the index and the interval of events, as [`docs/contracts.md`](contracts.md#after-the-nomination-revision-7) defines it. When the export ran is the `at` of this event.
3. It writes the review record, `OUT.review.json` or the file `--review` names.

| Interrupted | The same command then |
| --- | --- |
| while writing | clears the staging directory the interrupted export left and writes the bundle again. |
| after the bundle, before the event | finds the bundle in place, compares it with what it would write, and appends the event. |
| after the event, before the review record | finds the event by its inventory and writes the record. |
| not at all | writes nothing and appends nothing. |

The command refuses, and changes nothing, when the campaign has no final grade yet. It refuses as well when the campaign's store no longer holds an object an event cites, and names the event.

Two more refusals leave the campaign and the destination untouched, with exit status 1. The ledger was frozen under another contract revision or digest than this build implements: an export appends an event, and a ledger is extended under its own revision only ([`docs/engine.md`](engine.md)), which is compared before the ledger is replayed. And an artifact is kept by the worker and could not be read: a bundle that declared it withheld would say so for good, so nothing is written and the command can be run again. An artifact the worker does not keep is declared withheld as before.

### Nothing the export did not write is written over

Where the command is told to write is checked before it reads the campaign, and what is already there is checked before it writes anything. Each refusal leaves every file as it was and appends nothing; the exit status is 2.

| Refused | Why |
| --- | --- |
| An `OUT` with no name of its own: `.`, `..` | The review record is written beside the bundle under its name. |
| An `OUT` in the campaign directory | A bundle is what leaves the campaign. |
| A `--review` file in `OUT`, or `OUT` itself, also by way of a link | The review record anchors the bundle and is kept outside it. Written into the bundle it would replace the index or add a file the index does not list. |
| A `--review` file at `OUT.redaction.json` | That is where the redaction record goes. |
| An `OUT` that holds anything other than this bundle | A bundle in place is taken for this one only if it holds the same index, the same files with the same bytes and nothing more. A copy that was cut, changed, added to or holds a link is named by the file that differs. It is not finished, recorded or given a review record. |
| A review file that holds anything but the review record of this bundle | |
| An `OUT.redaction.json` that holds anything but the redaction record of this restricted export | |

The staging directory is `.OUT.staging-<random>` beside `OUT`. The export makes it, under a name nothing had, and writes a mark into it first that names the campaign and its directory. An export that fails removes its own staging directory. One that is killed leaves it, and the next export of the same campaign to the same place clears it. **Only a directory with that mark is ever removed.** A directory beside `OUT` of any name, `OUT.partial` included, is left alone. The review record and the redaction record are written by way of a temporary file of a random name as well. The mark is removed just before the rename, so an export killed between those two steps leaves a whole, unmarked staging directory that nothing clears.

### One command at a time

`pilot export` and `pilot grade` hold the campaign directory from before they read the ledger until they have written the last thing: for an export, the review record; for a grade, the event of the last scope it grades, so a grade of two scopes is one hold. A second export or grade of the same campaign is refused at once with exit status 4. It reads nothing and writes nothing, in the campaign or beside the bundle, and the first command is not disturbed. Run it again when the first has ended.

The hold is an advisory lock (`flock`) on the campaign directory itself. It ends with the process that has it, so nothing is left to clear after a crash. It excludes commands on one machine that see the same directory; it is not a lock across machines on a shared file system that does not carry `flock`.

A grade in another scope may follow an export. The next export then carries the longer ledger, the first `export` event included, and is recorded as a second one.

### The review record

The review record (`pilot.review-record/v1`) retains the manifest digest, the bounds and head of the interval, and the inventory. It is the anchor: a bundle whose chain was rewritten from some event on still verifies on its own, and only the retained head shows the difference.

The command writes the record beside the bundle because it has nowhere better to put it. **Keep it where the holder of the bundle cannot change it.** The campaign's own ledger holds the same values in the `export` event.

## A restricted export

```bash
pilot export --dir build/run --out build/run-public --withhold gds --withhold spef
pilot verify build/run-public --review build/run-public.review.json \
    --redaction build/run-public.redaction.json
```

`--withhold ROLE` keeps back every included object of that role. Each is declared `withheld` with the reason `private`, and a redaction record (`pilot.redaction/v1`) lists them. The record names two inventories: the restricted bundle's, and the one of the full bundle of the same interval, which is what the command writes without `--withhold`. Because a bundle is a function of the campaign, whoever holds the campaign can write that full bundle again and find the inventory the record names.

The redaction record is written to `OUT.redaction.json` and kept in the campaign's object store. The `export` event and the review record cite it by digest. The bundle index does not: the record is detached, as the contract requires.

Withholding a role nothing included has is refused. That includes the artifacts of a simulated campaign, which are withheld already.

## Verifying a bundle

```text
pilot verify BUNDLE [--review RECORD] [--redaction RECORD] [--format text|json]
```

Verification reads the bundle directory and the records named on the command line, and nothing else: no campaign database, no worker, no network. It writes nothing. It reports three results separately, and each one that fails names the first thing that is wrong.

```text
bundle     build/run-bundle  (campaign demo-01)
integrity  ok           23 events and 21 files are what the index states
anchor     ok           the manifest, the interval, its head and the inventory are the ones retained
evidence   ok           every reference resolves; 3 objects are declared as withheld and unverified: not a full offline audit
verified; 3 objects are withheld, so this is not a full offline audit
```

### Integrity: the bundle agrees with itself

Checked in this order, stopping at the first fault:

| Check | A fault is named as |
| --- | --- |
| The index is a valid `pilot.bundle/v1` of the contract revision this build holds, and its `inventory` is the digest of the rest of it. | `bundle.json` and the member, such as `/inventory` or `/contracts` |
| The manifest is a valid campaign manifest with the digest the index names. | `manifest.json` |
| Every line of the ledger file is an event; the events chain from the genesis value, in sequence, each with the digest of its content. | `ledger.ndjson line N (event S)` |
| The file holds exactly the number of events the index states, and ends in the head it states. | `ledger.ndjson`, or `bundle.json /ledger/head` |
| Each event is a valid event of this campaign and this manifest. | the event and the member |
| The events are a history a controller writes: they replay. | the event that cannot follow the ones before it |
| The candidate is the attempt the ledger nominates, with its lineage. | `bundle.json /candidate/...` |
| Each verdict has the digest the index names, qualifies against the manifest, grades the candidate and is cited by a final grade. The grade states the scope, level and eligibility the verdict states. | the verdict's path, `bundle.json /verdicts/N`, or the event's `/payload/level` |
| Each verdict names the run, the attempt graph and the artifacts that the carried job report of the nominated attempt states, one for one. Where that report is withheld, they are not compared. | the verdict's path and `/candidate/run`, `/candidate/graph` or `/candidate/artifacts/N` |
| Every included file is there, inside the bundle, with the length and the SHA-256 the index states. A link that leads outside the bundle, to itself or nowhere is a fault like any other. | the file's path |
| Each cost a final grade states is the one the carried job reports give for it. For a grade whose verdict asks every check at L0, those are the stored reports of the baseline and of the candidate. For a grade asked above L0, the candidate's side is what a report of the rerun gives: a job report that one of the verdict's checks cites **and that check reached above L0**. A verdict that asks a check above L0 and cites no such report has no measurement of a rerun, and a cost its grade states is refused: a request alone does not change what the costs are held to. The baseline's side is its stored report's at every level. A grade may leave a cost out. Where a report the comparison needs is withheld, the costs are not compared. | the event's `/payload/costs/N` |
| Each term of a verdict's score is a cost its final grade states: same baseline, candidate and unit. | the verdict's path and `/score/<term>` |
| The directory holds no file the index does not list. | the file's path |

### Anchor: the bundle is the one that was exported

With `--review`, the index is compared with the review record: campaign, manifest digest, the bounds, count, start and head of the interval, and the inventory. A mismatch is named by the member of the record, such as `review record /ledger/head`.

This is the only check that finds a rewritten chain. Whoever holds a bundle can change an event, seal it and every later event again, and write an index with the new head and a new inventory. That bundle is consistent with itself and passes the integrity check. It fails against the head that was retained.

Without `--review` the anchor is `not checked`. The command then ends with `consistent with itself; not anchored to a review record` and exit status 0. That is internal consistency only.

A review record that cites a redaction record anchors a restricted export, and `--redaction` must give that record. It is checked to be the record the review record cites, to name this bundle's inventory, and to list only objects the index declares as withheld.

### Evidence: every reference resolves

Checked only when integrity holds.

| Reference | Resolves when | A fault is named as |
| --- | --- | --- |
| An object an event cites (the members in the table above). | The index lists it, included or withheld. Where it is included, it is a valid record of the kind that member cites: a job report for `report`, a result for `result`, and so for `execution`, `observation`, `proposal` and `redaction`. A `reply` and a `content` are bytes as they came and have no form to hold them to. | `ledger.ndjson line N (event S) /payload/<member>` |
| The verdict a `final_grade` cites. | The bundle carries it. | `... /payload/verdict` |
| An artifact a carried job report or result names. | The index lists it with that length. | the record's path and `/artifacts/N` |
| An artifact a verdict graded, and the evidence each of its checks cites. | The index lists it. | the verdict's path and the pointer into it |

A withheld object resolves: it is declared, with its digest, its length and the reason. It is also unverified, and the result says how many there are. **A bundle with a withheld object verifies and is not a full offline audit** (§18). The command says `verified: a full offline audit` only when all three results are `ok` and nothing is withheld.

### Exit status

| Status | Meaning |
| --- | --- |
| 0 | Nothing that was checked failed. Read the last line: it says whether the bundle was anchored and whether anything is withheld. |
| 1 | A check failed. |
| 2 | `BUNDLE` is not a directory, a record given on the command line cannot be read, or `--redaction` was given without `--review`. |

A directory with no `bundle.json` is an invalid bundle, status 1. A review record that is not valid is a failed anchor, status 1.

### The exit test of §18

`tests/test_verify.py` holds each case of the plan's exit test. Each does to a copy of an exported bundle what a holder could do.

| Case | Result |
| --- | --- |
| One changed event | integrity fails at `ledger.ndjson line 8 (event 7)`: changed after it was sealed |
| One changed artifact byte | integrity fails at the artifact's path: its bytes do not have the digest the index states |
| Truncation | integrity fails at `ledger.ndjson`: holds 21 events where the index states 23. A file cut mid-event is named by its line, a cut artifact by its path and length. A ledger cut and indexed again fails against the retained bounds. |
| Reordered events | integrity fails at the first event out of place: its sequence number is not the one that line has |
| A rewritten chain against the retained head | integrity and evidence hold; the anchor fails at `review record /ledger/head` |
| An unresolved reference | integrity holds; evidence fails at the event and member, the report and artifact, or the verdict and pointer that cites it |
| A correctly declared private omission | verifies, anchored, with the object counted as withheld and the bundle reported as not a full audit |

The round trip is there as well: a campaign is run, graded and exported through the command, the campaign directory is deleted, and a fresh process verifies the bundle from another directory.

## Limitations

- **Verification cannot show that the tools ran honestly.** It shows that the bundle is the one exported and that it is complete. Whether a report says what the tool did is the grader's question, and beyond that the worker's.
- **A withheld object is taken on its declaration.** Its digest and length are listed; its bytes are not there to hash.
- **One contract revision.** A bundle is verified by a build that holds the revision it was written under. While v1 is provisional, a bundle of another revision is refused at `bundle.json /contracts`.
- **Full intervals only.** The contract allows a `segment`; the exporter writes none and the verifier refuses one.
- **A replaced field is not checked.** A redaction record with a `field` entry fails the anchor. Nothing writes one.
- **A reply and a read are checked by digest only.** Every other record an event cites is held to the contract of the member that cites it. That a record of the right kind says the right thing is not checked here, beyond the costs of a grade and the identity of its candidate.

- **A grade is recomputed, not repeated.** An export needs a `final_grade` event and the verdict it cites, which `pilot grade` writes at L0 or at L1 ([`docs/grader.md`](grader.md)). Verification recomputes the costs of the grade from the carried reports, and for an L1 grade from the carried report of the rerun. It runs no tool, and it does not decide the checks again: that a verdict's statuses follow from its evidence is the grader's statement. The files of a rerun that a verdict cites are carried as `evidence` and held to their digests; what SiPath wrote in them is not interpreted here.
- **Only artifacts are withheld.** A restricted export replaces no field of a record. The redaction contract allows field entries; nothing writes one.
- **One scope.** Every bundle has the scope `candidate`. `phase` and `release` bundles belong to later phases.
- **Artifacts are read whole into memory.** That is adequate for the Phase A fixtures and not for a large layout.
- **The exporter reads the worker the campaign ran on.** It needs `run.json` and the worker's directory. A campaign directory moved without them cannot be exported.
