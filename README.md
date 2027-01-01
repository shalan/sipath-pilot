# SiPath Pilot

SiPath Pilot compares ways to improve power, performance and area from existing RTL through verified GDS. Engineers set the rules, a policy proposes changes, [SiPath](https://github.com/shalan/sipath) implements them, and a separate grader decides which results qualify.

The design is in the [architecture and implementation plan](sipath-pilot-plan.md) ([PDF](sipath-pilot-plan.pdf)).

## Status

Phase A (the harness) is in progress. It is delivered in four pull requests:

| PR | Scope | State |
| --- | --- | --- |
| A1 | Repository structure, schemas and contracts | In review |
| A2 | Execution engine and policy framework | This increment |
| A3 | SiPath MCP integration and SKY130 demonstration | Not started |
| A4 | Portability, independent grading and qualification | Not started |

Nothing in Phase A needs a model or a paid API. Nothing in this increment runs an EDA tool: the only worker is a simulation, so a campaign run here exercises the harness and says nothing about any design.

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

## What A2 adds

- An execution loop that records every step in a hash-chained ledger before it acts, and chooses its next step from the ledger alone.
- Budgets for turns, proposals, promotions, trials and time, with every charge attributed to one attempt.
- A runner that starts a policy as an isolated child process, and the checks that decide whether a proposal may act.
- Two policies that share no code with the controller: a scripted one and a grid search.
- A conformance suite any policy command can be run against.
- Retry, cancellation and recovery, tested by interrupting a campaign at every step.
- A simulated worker with fault injection, so all of this runs offline.

[`docs/engine.md`](docs/engine.md) describes the loop, the accounting, recovery, the decisions made and the known limitations.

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

## Run a simulated campaign

This runs the example manifest against the simulated worker with the grid policy. It takes about a second and needs nothing installed beyond the package.

```bash
.venv/bin/pilot run schemas/examples/valid/campaign.json --dir /tmp/pilot-demo -- .venv/bin/python policies/grid/policy.py --name grid-density --build 0.1.0a1
```

The example allows two promotions, so the episode ends with reason `budget` after three trials: the baseline and two promoted variants. It records 19 events and nominates `var.2`. Inspect the ledger it wrote; this also verifies the hash chain.

```bash
.venv/bin/pilot inspect /tmp/pilot-demo --events
```

Continue a campaign that was interrupted. On a finished one this changes nothing.

```bash
.venv/bin/pilot resume /tmp/pilot-demo
```

Check that a policy command speaks the protocol, before integrating it.

```bash
.venv/bin/pilot conformance -- .venv/bin/python policies/grid/policy.py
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
src/pilot/controller/    ledger store, state, budgets, policy session and the engine
src/pilot/conformance.py probes for a policy's side of the protocol
src/pilot/workers/       worker interface and the simulated worker; SiPath MCP in A3
src/pilot/evaluation/    independent grading and reports            (A4)
src/pilot/knowledge/     retrieval                                  (Phase C, not approved)
schemas/v1/              versioned JSON contracts
schemas/examples/        valid and invalid records, and their generator
policies/                the scripted and grid policies, which import nothing from pilot
benchmarks/              public manifests and platform profiles     (A3)
tests/                   contract, protocol, engine, fault-injection and recovery tests
docs/                    contract reference and engine description
```

## Licence

Apache-2.0. See [LICENSE](LICENSE).
