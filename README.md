# SiPath Pilot

SiPath Pilot compares ways to improve power, performance and area from existing RTL through verified GDS. Engineers set the rules, a policy proposes changes, [SiPath](https://github.com/shalan/sipath) implements them, and a separate grader decides which results qualify.

The design is in the [architecture and implementation plan](sipath-pilot-plan.md) ([PDF](sipath-pilot-plan.pdf)).

## Status

Phase A (the harness) is complete with the fourth of its four pull requests. [The acceptance report](docs/phase-a-acceptance.md) says what each delivered, what was measured and what is not done. Phase B is approved with no paid call and no model for now, so its offline part comes first; the record contracts stay provisional through it.

| PR | Scope | State |
| --- | --- | --- |
| A1 | Repository structure, schemas and contracts | Merged |
| A2 | Execution engine and policy framework | Merged |
| A3 | SiPath MCP integration and SKY130 demonstration | Merged |
| A4 | IHP SG13G2, independent grading, offline bundles and acceptance | This increment |

Nothing in Phase A needs a model or a paid API. There are two workers: a simulation that runs no tool, and one that runs SiPath. A campaign on the simulation exercises the harness and says nothing about any design.

## What A1 provides

- Versioned record contracts as JSON Schema files in [`schemas/v1`](schemas/v1), covering the campaign manifest, the policy wire protocol, results, verdicts and the evidence bundle.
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

## What A3 adds

- A worker that runs a job with SiPath through SiPath's own MCP server, behind the same interface as the simulation. SiPath is used as it is; nothing in it was changed.
- Jobs that outlive the controller: each runs under a detached process, and a restarted controller adopts or collects it instead of starting it again.
- Three checks of the worker's own beside SiPath's signoff verdict: the flow completed, the run used the parameters that were asked for, and a workload covered enough of the design.
- An execution environment taken from what SiPath recorded, checked at preflight and again on every job.
- `pilot calibrate`, which measures a fixture's noise floor over 18 fresh runs in two thread profiles, and a calibration report that a manifest is bound to by digest.
- Two more contracts, for the job report and the calibration report (contract revision 6).
- A manifest builder for the SKY130 GCD8 fixtures, with and without a workload-driven power profile, and the recorded runs under [`benchmarks/evidence`](benchmarks/evidence).

[`docs/sipath-worker.md`](docs/sipath-worker.md) describes the worker, what a job is, recovery, calibration, the decisions made, what SiPath lacks and the known limitations.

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

## What A4 adds

- `pilot grade`, the independent final grade of a campaign's locked nomination. At level L0 it opens the stored reports and holds every artifact to its digest. At level L1 it has the worker run the nominated attempt's checks again, in new processes, on the layout the attempt left.
- `pilot export`, which writes a campaign's evidence as a bundle with an index and a review record that anchors it, and `pilot verify`, which checks a bundle with nothing but the bundle: its integrity, its anchor and that every reference resolves.
- A check that the platform, the design source and the environment SiPath resolved are the manifest's, made before a campaign directory exists.
- A second platform: a manifest builder for SiPath's `ihp_add8` example on IHP SG13G2, calibrated, run and graded like the SKY130 fixtures.
- Contract revision 7, with the ledger events of a final grade and of an export.
- The recorded runs of all three fixtures under [`benchmarks/evidence`](benchmarks/evidence), made again under revision 7, and [the acceptance report](docs/phase-a-acceptance.md).

[`docs/grader.md`](docs/grader.md) describes the grade and its levels, [`docs/bundle.md`](docs/bundle.md) the bundle and its verification, and [`docs/ihp-fixture.md`](docs/ihp-fixture.md) the IHP fixture.

## Run a campaign on SiPath

This needs SiPath installed in a Python environment of its own, Docker, SiPath's pinned tool image and the SKY130 PDK release SiPath locks. `sipath toolchain --check` reports whether they are in place. A GCD8 job takes about a minute.

Build the manifest from what is installed. This runs one synthesis to learn the execution environment.

```bash
.venv/bin/python benchmarks/sky130.py gcd8 --sipath-python /path/to/sipath-venv/bin/python --threads 12 --out build/gcd8
```

Measure the noise floor: 18 runs, in the manifest's thread profile and one alternative.

```bash
.venv/bin/pilot calibrate build/gcd8/campaign.json --dir build/gcd8-noise --worker sipath --worker-config build/gcd8/worker.json --alternative 6
```

Build the manifest again, now bound to the calibration report.

```bash
.venv/bin/python benchmarks/sky130.py gcd8 --sipath-python /path/to/sipath-venv/bin/python --threads 12 --calibration build/gcd8-noise/calibration.json --out build/gcd8-scored
```

Run it. The grid policy compares five placement densities with the baseline.

```bash
.venv/bin/pilot run build/gcd8-scored/campaign.json --dir build/run --worker sipath --worker-config build/gcd8-scored/worker.json --calibration build/gcd8-noise/calibration.json -- .venv/bin/python policies/grid/policy.py --name grid-density --build 0.1.0a1 --points 5
```

Grade its nomination. On SKY130 the checks are run again on the stored layout.

```bash
.venv/bin/pilot grade build/run
```

Export the evidence, and verify it from the bundle and its review record alone.

```bash
.venv/bin/pilot export --dir build/run --out build/bundle
```

```bash
.venv/bin/pilot verify build/bundle --review build/bundle.review.json
```

[`benchmarks/README.md`](benchmarks/README.md) has the power fixture, the IHP fixture and the interruption demonstration.

## Test

```bash
.venv/bin/pytest
```

```bash
.venv/bin/ruff check . && .venv/bin/ruff format --check .
```

The suite needs no EDA tool: the SiPath worker is tested against a stand-in MCP server. The same behaviour is tested against real SiPath when an interpreter that imports it is named. Nine tests, about ten minutes; the last needs the IHP tree.

```bash
PILOT_SIPATH_PYTHON=/path/to/sipath-venv/bin/python .venv/bin/pytest tests/test_sipath_live.py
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
src/pilot/bundle/        the offline evidence bundle: export and verification
src/pilot/conformance.py probes for a policy's side of the protocol
src/pilot/mcp.py         a minimal MCP client over stdio
src/pilot/workers/       worker interface, the simulated worker and the SiPath worker
src/pilot/evaluation/    noise-floor calibration; independent grading and reports (A4)
src/pilot/knowledge/     retrieval                                  (Phase C, not approved)
schemas/v1/              versioned JSON contracts
schemas/examples/        valid and invalid records, and their generator
policies/                the scripted and grid policies, which import nothing from pilot
benchmarks/              manifest builders for the SKY130 and IHP fixtures, the recovery demonstration, recorded runs
tests/                   contract, protocol, engine, fault-injection, recovery, worker, grading and bundle tests
docs/                    contract reference, engine description, the SiPath worker, the final grade,
                         the evidence bundle, the IHP fixture and the Phase A acceptance report
```

## Licence

Apache-2.0. See [LICENSE](LICENSE).
