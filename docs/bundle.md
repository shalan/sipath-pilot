# The evidence bundle

A campaign directory holds a database, an object store and a worker's files, on the machine that ran it. A bundle is what leaves that machine: one directory that carries the campaign's ledger and everything it cites, so that someone else can check it (plan §18). `pilot export` writes it. This page covers what a bundle holds, how an export is recorded, and what the exporter does not do.

```bash
pilot export --dir build/run --out build/run-bundle
```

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

1. It writes the bundle beside its final place, in `OUT.partial`, and renames it into place whole.
2. It appends an `export` event to the ledger: the inventory of the index and the interval of events, as [`docs/contracts.md`](contracts.md#after-the-nomination-revision-7) defines it. When the export ran is the `at` of this event.
3. It writes the review record, `OUT.review.json` or the file `--review` names.

| Interrupted | The same command then |
| --- | --- |
| while writing | removes `OUT.partial` and writes the bundle again. |
| after the bundle, before the event | finds the bundle in place by its inventory and appends the event. |
| after the event, before the review record | finds the event by its inventory and writes the record. |
| not at all | writes nothing and appends nothing. |

The command refuses, and changes nothing, when the campaign has no final grade yet, when `OUT` holds anything other than this bundle, and when the review file holds the record of another bundle. It refuses as well when the campaign's store no longer holds an object an event cites, and names the event.

A grade in another scope may follow an export. The next export then carries the longer ledger, the first `export` event included, and is recorded as a second one.

### The review record

The review record (`pilot.review-record/v1`) retains the manifest digest, the bounds and head of the interval, and the inventory. It is the anchor: a bundle whose chain was rewritten from some event on still verifies on its own, and only the retained head shows the difference.

The command writes the record beside the bundle because it has nowhere better to put it. **Keep it where the holder of the bundle cannot change it.** The campaign's own ledger holds the same values in the `export` event.

## A restricted export

```bash
pilot export --dir build/run --out build/run-public --withhold gds --withhold spef
```

`--withhold ROLE` keeps back every included object of that role. Each is declared `withheld` with the reason `private`, and a redaction record (`pilot.redaction/v1`) lists them. The record names two inventories: the restricted bundle's, and the one of the full bundle of the same interval, which is what the command writes without `--withhold`. Because a bundle is a function of the campaign, whoever holds the campaign can write that full bundle again and find the inventory the record names.

The redaction record is written to `OUT.redaction.json` and kept in the campaign's object store. The `export` event and the review record cite it by digest. The bundle index does not: the record is detached, as the contract requires.

Withholding a role nothing included has is refused. That includes the artifacts of a simulated campaign, which are withheld already.

## Limitations

- **There is no grader yet.** An export needs a `final_grade` event and the verdict it cites in the campaign's store. Until the grader of this PR writes them, only a test does.
- **Only artifacts are withheld.** A restricted export replaces no field of a record. The redaction contract allows field entries; nothing writes one.
- **One scope.** Every bundle has the scope `candidate`. `phase` and `release` bundles belong to later phases.
- **Artifacts are read whole into memory.** That is adequate for the Phase A fixtures and not for a large layout.
- **The exporter reads the worker the campaign ran on.** It needs `run.json` and the worker's directory. A campaign directory moved without them cannot be exported.
