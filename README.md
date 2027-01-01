# SiPath Pilot

SiPath Pilot compares ways to improve power, performance and area from existing RTL through verified GDS. Engineers set the rules, a policy proposes changes, [SiPath](https://github.com/shalan/sipath) implements them, and a separate grader decides which results qualify.

The design is in the [architecture and implementation plan](sipath-pilot-plan.md) ([PDF](sipath-pilot-plan.pdf)).

## Status

Phase A (the harness) is in progress. It is delivered in four pull requests:

| PR | Scope | State |
| --- | --- | --- |
| A1 | Repository structure, schemas and contracts | This increment |
| A2 | Execution engine and policy framework | Not started |
| A3 | SiPath MCP integration and SKY130 demonstration | Not started |
| A4 | Portability, independent grading and qualification | Not started |

A1 contains no controller, no EDA integration and no model. It defines the records every later component exchanges and the rules that make them checkable. Nothing in Phase A needs a model or a paid API.

## What A1 provides

- Sixteen versioned record contracts as JSON Schema files in [`schemas/v1`](schemas/v1), covering the campaign manifest, the policy wire protocol, results, verdicts and the evidence bundle.
- Strict parsing, RFC 8785 canonical serialization and SHA-256 digests, so a record has exactly one identity.
- Cross-field rules a schema cannot express, such as the independence level of a verdict and the arithmetic of a score.
- Qualification of a verdict against the campaign it claims to grade: identity, permitted scope, coverage of the required checks, minimum levels and calibration.
- The definition of the ledger hash chain and of the bundle anchor.
- Valid and invalid example records in [`schemas/examples`](schemas/examples), each invalid one labelled with the reason it must be refused.
- A revision number and digest for the schema set, so a stored record states which schemas it was written under while v1 is provisional.
- An offline `pilot` command to validate records and qualify verdicts.

[`docs/contracts.md`](docs/contracts.md) describes each contract, the versioning rules and the known limitations. [`CONTRIBUTING.md`](CONTRIBUTING.md) describes how a change is reviewed and merged.

## Install

Python 3.11 or later.

```bash
python -m venv .venv
```

```bash
.venv/bin/pip install -e ".[dev]"
```

## Use

Validate records. A directory is searched for `*.json` files.

```bash
.venv/bin/pilot validate schemas/examples/valid
```

An invalid record is reported with the stage that refused it, a code and a JSON Pointer. The exit status is 1.

```bash
.venv/bin/pilot validate schemas/examples/invalid/verdict-ranked-at-l0.json
```

Validation looks at one record at a time. A verdict can be valid on its own and still not cover what its campaign requires. Qualify it against the frozen manifest:

```bash
.venv/bin/pilot qualify schemas/examples/valid/verdict-ranked-l1.json --campaign schemas/examples/valid/campaign.json
```

List the contracts this build understands, with the digest of each schema.

```bash
.venv/bin/pilot schemas
```

Print the revision of the schema set and its digest. The exit status is 1 if a schema changed without a new revision entry.

```bash
.venv/bin/pilot schemas --revision
```

Print the canonical digest of a JSON file. The campaign manifest's digest is the campaign's identity.

```bash
.venv/bin/pilot digest schemas/examples/valid/campaign.json
```

## Test

```bash
.venv/bin/pytest
```

```bash
.venv/bin/ruff check . && .venv/bin/ruff format --check .
```

The examples are generated so that their digests stay consistent. After changing a schema or an example, regenerate them and rerun the tests.

```bash
.venv/bin/python schemas/examples/build.py
```

## Layout

```text
src/pilot/canonical.py   strict JSON, canonical form and digests
src/pilot/contracts/     schema registry, semantic rules, protocol framing, evidence digests
src/pilot/cli/           the pilot command
src/pilot/controller/    run state, budgets and dispatch            (A2)
src/pilot/workers/       SiPath MCP worker, leases and recovery     (A3)
src/pilot/evaluation/    independent grading and reports            (A4)
src/pilot/knowledge/     retrieval                                  (Phase C, not approved)
schemas/v1/              versioned JSON contracts
schemas/examples/        valid and invalid records, and their generator
policies/                out-of-process policies                    (A2)
benchmarks/              public manifests and platform profiles     (A3)
tests/                   contract, protocol and evidence tests
docs/                    contract reference
```

## Licence

Apache-2.0. See [LICENSE](LICENSE).
