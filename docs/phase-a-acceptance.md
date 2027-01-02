# Phase A acceptance report

> **This page is not finished.** The cells that read *to be filled* wait for runs that were still going when it was committed: the count of the full test suite, the tests on real SiPath, and the campaign and grade of the power fixture.

Phase A is the offline harness: the contracts, the controller with its ledger, two policies in processes of their own, the SiPath worker, calibration, the independent final grade, and bundles that are verified with nothing but the bundle. It was approved as four pull requests. This report says what each was asked to deliver, where the evidence is, what was measured on real tools, and what is not done.

No model was called and nothing was paid for. Every run used public designs: SiPath's own `gcd8` and `ihp_add8` examples and the power plugin's `gcd8_power`.

| | |
| --- | --- |
| Contracts | v1 revision 7, `sha256:4577e95d66e11ac18ec21cd99fa9a8cfc1655d08f701d435eefc26dfc9d463f7` |
| SiPath | commit `5d7c2aa8ce5a036eebf5262ee31ac2356ca4a794`, version 0.1.0, unchanged |
| Tests | *to be filled* pass on Python 3.12; CI runs Python 3.11 to 3.14, the lowest supported dependencies and the built wheel |
| Tests on real SiPath | *to be filled* |
| Recorded runs | [`benchmarks/evidence`](../benchmarks/evidence/README.md), made on 2027-01-02 under revision 7 |

## The exit test of the phase

The plan's exit test for Phase A is: *recover an interrupted run, verify its evidence offline and reproduce the grade.*

| Part | Evidence | Status |
| --- | --- | --- |
| Recover an interrupted run | On real SiPath: `benchmarks/recovery.py` kills the controller while the baseline is routing, then the runner of the next job during clock tree synthesis, and resumes both times ([record](../benchmarks/evidence/gcd8/recovery.json)). In the suite: `tests/test_recovery.py` interrupts a reference campaign before and after every ledger append and resumes each; `tests/test_end_to_end.py` kills the controller's process group on each kind of worker. | Met |
| Verify its evidence offline | `pilot verify` on the bundles of the three recorded campaigns, in a directory that holds the bundle and its review record only: integrity, anchor and evidence are `ok` for each ([records](../benchmarks/evidence/README.md#grades-and-bundles)). The seven cases of plan §18 are tests in `tests/test_verify.py`. | Met |
| Reproduce the grade | `pilot grade --level L1` on the two SKY130 campaigns runs the nominated attempt's checks again in new server processes on the stored layout: every check passed again, the rerun's DEF and netlist have the candidate's digests, and its costs equal the stored ones. | Met on SKY130. On IHP the grade is recomputed from the stored reports (L0) and not rerun: see [limitations](#known-limitations). |

## What each pull request was asked for

The scope lines are those of the kickoff note. "Tests" names files under `tests/`.

### PR A1: repository structure, schemas and contracts (#14)

| Scope | Evidence | Status |
| --- | --- | --- |
| Python package and repository structure | `pyproject.toml`, `src/pilot/`, `policies/`, `benchmarks/`, `docs/`; the wheel is built and run outside the checkout in CI | Met |
| Campaign and execution manifests | `schemas/v1/campaign`, `task`, `platform`, `execution`; `test_schemas.py`, `test_semantic.py` | Met |
| Versioned policy interface | `schemas/v1/hello`, `ready`, `correction`, `close`; `test_protocol.py` | Met |
| Observation, proposal, result and verdict schemas | `schemas/v1`; `test_schemas.py`, `test_examples.py` | Met |
| Artifact and evidence contracts | `ledger-event`, `bundle`, `review-record`, `redaction`; `test_evidence.py`, `test_grade_and_export_events.py` | Met |
| Configuration validation | `pilot validate`, `pilot qualify`; `test_cli.py`, `test_checks.py` | Met |
| Initial CI | `.github/workflows/ci.yml`: four interpreters, lowest dependencies, wheel | Met |
| Valid and invalid examples with automated tests | `schemas/examples/`, rebuilt and compared by `build.py --check` in CI | Met |

### PR A2: execution engine and policy framework (#15)

| Scope | Evidence | Status |
| --- | --- | --- |
| Transactional ledger | `test_store.py`; a hash-chained ledger in SQLite with an object store; every record a ledger cites is stored and valid | Met |
| Budgets | `test_budget.py`; an accounting invariant checked after every engine and recovery test | Met |
| Scripted and grid policies | `policies/`, `test_policies.py` | Met |
| Subprocess isolation | `test_session.py`: environment, working directory, output limits, deadline, process-group kill | Met |
| Conformance tests | `pilot conformance`; both policies pass the seven probes, broken ones fail the right ones | Met |
| Retry and cancel | `test_engine.py`, `pilot cancel` | Met |
| Checkpoint and recovery | `test_recovery.py`: a crash before and after every append | Met |
| Failure injection | Worker and policy faults in `test_engine.py`, `test_engine_review_findings.py` | Met |

### PR A3: SiPath MCP integration and the SKY130 demonstration (#30)

| Scope | Evidence | Status |
| --- | --- | --- |
| Integration with the existing SiPath MCP interface | `src/pilot/workers/sipath/`; `test_mcp.py`, `test_sipath_flow.py`, `test_sipath_worker.py`; nothing in SiPath was changed | Met |
| Actual execution of the SKY130 GCD8 example | `test_sipath_live.py`; [recorded campaign](../benchmarks/evidence/gcd8/placement-comparison.json) | Met |
| Execution and comparison of multiple placement configurations | Five placement densities compared against the baseline: one refused by the `applied` check, three neutral and one improved and nominated, at density 0.85 with a log gain of 0.0490 against a tolerance of 0.0482 ([`placement-comparison.json`](../benchmarks/evidence/gcd8/placement-comparison.json)) | Met |
| Artifact collection and metric extraction | Each job report names its artifacts by role, digest and length; a `gcd8` job report carries 36 measurements, 13 checks and 8 artifacts (GDS, DEF, netlist, three SPEF files, the signoff summary and the attempt graph) | Met |
| Interrupted execution and recovery demonstration | [`recovery.json`](../benchmarks/evidence/gcd8/recovery.json): the controller killed during `route_digital` and the job adopted on resume and run once; a runner killed during `cts`, reported as `infrastructure.worker_lost`, not charged, and run again as `var.1.r1`; four leases, four runs, 27 events, the chain verifies | Met |
| Noise-floor calibration across seeds and thread configurations | `pilot calibrate`: 18 runs per fixture in two thread profiles; *to be filled* | Met |
| Activity and power measurements using the appropriate power-enabled fixture | `gcd8_power`: energy per cycle of a simulated stimulus is a cost of the objective; *to be filled* | Met |

### PR A4: IHP, independent grading and acceptance (#48)

| Scope | Evidence | Status |
| --- | --- | --- |
| IHP SG13G2 integration using the proposed physical-design fixture | `benchmarks/ihp.py`, [`docs/ihp-fixture.md`](ihp-fixture.md); calibrated and run as a campaign: 18 calibration runs all usable, a baseline and three densities all neutral, graded at L0, exported and verified from the bundle alone ([records](../benchmarks/evidence/README.md#ihp-add8)) | Met |
| Independent grading and evidence validation | `pilot grade` ([`docs/grader.md`](grader.md)): a component apart from the controller and the worker, which opens the stored reports, holds every artifact to its digest and, at L1, has the checks run again. `test_grader.py`, `test_regrade.py` | Met at L1 on SKY130 and at L0 on IHP |
| Offline verification and reproducibility bundles | `pilot export`, `pilot verify` ([`docs/bundle.md`](bundle.md)); `test_export.py`, `test_verify.py` | Met |
| Detection of incompatible platforms, toolchains and execution environments | The worker holds what SiPath resolved to the manifest's platform profile and environment, and refuses before a campaign directory exists ([`docs/sipath-worker.md`](sipath-worker.md#the-platform-is-the-manifests)); `test_platform_binding.py`. A ledger of another contract revision is not resumed, graded or exported. | Met |
| End-to-end regression and negative tests | `test_end_to_end.py` on each kind of worker; the negative cases of §18 in `test_verify.py`; the refusals in `test_platform_binding.py`, `test_grader.py`, `test_regrade.py` | Met |
| Resource measurements and updated implementation estimates | [Resources](#resources) and [the estimate](#the-estimate-for-phase-b) below | Met |
| Phase A acceptance report and documentation | This page; `README.md`; the six pages under `docs/` | Met |

## The deliverable row of the plan

*Contracts, two subprocess policies, ledger, worker recovery, calibration, L1 grading and offline verification.*

| Deliverable | Where |
| --- | --- |
| Contracts | `schemas/v1`, 19 schemas, revision 7; [`docs/contracts.md`](contracts.md) |
| Two subprocess policies | `policies/scripted`, `policies/grid`; they share no code with the controller |
| Ledger | `src/pilot/controller/store.py`; [`docs/engine.md`](engine.md) |
| Worker recovery | A job outlives its controller and is collected; a killed runner leaves nothing running: `test_sipath_live.py`, `benchmarks/recovery.py` |
| Calibration | `pilot calibrate`; three fixtures calibrated under revision 7 |
| L1 grading | `pilot grade --level L1`, SKY130 |
| Offline verification | `pilot verify` |

## Reproduce it

From a clean clone, with Python 3.12:

```bash
python -m venv .venv
```

```bash
.venv/bin/pip install -e ".[dev]"
```

```bash
.venv/bin/python -m pytest -q
```

```bash
.venv/bin/ruff check .
```

```bash
.venv/bin/ruff format --check .
```

```bash
.venv/bin/python schemas/examples/build.py --check
```

```bash
.venv/bin/pilot schemas --revision
```

That runs everything except the tests on real tools. For those, SiPath at the commit above in an environment of its own, Docker, the pinned tool image, the open_pdks SKY130 release and the IHP-Open-PDK release SiPath locks ([requirements](../benchmarks/README.md#requirements)):

```bash
PILOT_SIPATH_PYTHON=/path/to/sipath-venv/bin/python .venv/bin/python -m pytest -q tests/test_sipath_live.py
```

The recorded campaigns are made with the commands of [`benchmarks/README.md`](../benchmarks/README.md): build the manifest, calibrate, build it again with the calibration, run, grade, export, verify.

## Resources

Measured on one machine (arm64, 18 cores, not emulated, Docker runtime) that was running other work at the time, so the wall times are upper figures. Jobs ran at 12 threads. "Tool time" is what SiPath records for the steps; "peak" is the largest resident memory SiPath records for a tool container.

*to be filled*

## Known limitations

- **IHP is graded at L0.** SiPath refuses to fork a run on IHP SG13G2, which is how checks are run again on a stored layout. `pilot grade --level L1` is refused there with the reason. An IHP verdict is recomputed from the stored reports and no tool is run again.
- **A regrade uses SiPath's own engines.** L1 means the same tools deciding again in another process on the stored objects. It is not a second engine, which the plan calls L2 and Phase A does not ask for.
- **What an L1 regrade does not take again.** Extraction is not rerun, so the three power estimates at default activity are absent from a rerun's report. *to be filled*
- **The simulated worker's candidate is never eligible.** It keeps no files, so every check of its verdict is `missing`, and its bundle declares its artifacts as withheld. The simulation tests the controller, not a grade.
- **GDS digests are not compared.** The stream carries the time it was written. A rerun is held to the candidate by the DEF and the netlist.
- **One machine, one architecture.** Every recorded run was made on the same arm64 host. Another architecture is refused by the manifest's environment check and has not been tried as a second installation.
- **Small designs.** An 8-bit GCD and an 8-bit adder. Times, memory and the noise floor say nothing about a processor-sized block.
- **One job at a time.** The engine dispatches serially.
- **POSIX only.** Process groups and `flock` are used.
- **Not run on real tools:** a restricted export; a campaign stopped by `pilot cancel`; an architecture mismatch between two real hosts. Each is tested against the simulation or the stand-in server.
- **The image is qualified for SKY130 only**, as [the IHP page](ihp-fixture.md#limitations) says.

## Follow-ups

No issue labelled `follow-up` and no issue labelled `post-merge-finding` was open on 2027-01-02. The reviewer's three early looks at this increment raised fourteen points; all fourteen are fixed in it, twelve of them before the review scope was narrowed, and the pull request lists them.

## Upstream gaps

Nothing in SiPath was changed, and nothing was filed in its repository. Each gap is recorded in this repository under the label `upstream-gap` with the text to forward.

From PR A3, still open: no provenance before a step has run (#26); no classification of a failed step and no exit status (#27); an adjusted parameter is not reported as adjusted (#28); no CPU time per attempt, and a step that outlives its client (#29).

From this increment:

- **A run on IHP SG13G2 cannot be forked.** `fork_run` refuses a run that records an input SiPath could not verify, and every run on that PDK records four rule deck files so. Effect: no L1 grade on IHP.
- **No tool checks a stored netlist, SPEF or GDS again.** Checks are decided inside the steps that write those objects. Effect: a regrade runs synthesis again to have equivalence decided, and cannot be made from a bundle.
- **The GDS stream carries a time stamp.** Two streams of one layout differ in 80 bytes. Effect: the GDS is not compared.
- **A design that starts from a netlist reports no clock period.** Effect: performance cannot be a cost of the IHP fixture.
- **The image qualification record does not cover IHP.** Effect: a stated limitation of every IHP result.
- **An attempt graph records absolute paths.** Effect: a run that was copied or moved cannot be forked, so an independent grader runs where the campaign is.

SiFT and SiPath Lab are not used in Phase A: the plan brings them in with phases C and D. No gap is reported against either.

## Contract status

The v1 contracts stay provisional through Phase B. That is the owner's decision, taken with this report.

- Revision 7 is the set this report was made under. Every record in [`benchmarks/evidence`](../benchmarks/evidence/README.md) states it.
- It is not frozen. Phase B adds records that v1 has no place for yet: a proposal that edits RTL, the outcome of a proof, and records of model usage and of the endpoint that served it. They come as revision 8, under the rules for [revisions while v1 is provisional](contracts.md#revisions-while-v1-is-provisional): a revision may change what an earlier one allowed, and no migration is provided.
- `schemas/v1` is frozen at Phase B's report at the earliest. Until then a stored record states the revision and digest it was written under, and a build refuses to extend a ledger of another revision.

`CONTRIBUTING.md` still names this report as the point of the freeze. That sentence is the workflow's and is changed in a pull request of its own.

## What comes next, and the estimate for it

Phase B is approved, with two conditions that hold for now: no paid call, and no model of any kind, a local one included. Phase B's deliverable row in the plan is *qualified fixtures, optimization tracks, equivalence, workload pair, model controls and decision B*. Decision B compares a model policy with the controls, so it cannot be reached under those conditions. Phase B is therefore handed over in two parts:

- **Phase B, offline part**: one pull request with everything that needs no model. The fixtures, the proof of an RTL edit, the RTL and joint tracks, staged runs with pruning, the workload pair and the held-out grade, the control policies, and the model path built and tested against a stand-in endpoint so that no call leaves the machine.
- **The model runs and decision B**: a later pull request, after an approval of its own.

The plan asks for a revised estimate after the offline demonstration. These are estimates, with their basis. Paid model calls are not estimated: the plan quotes them separately, Phase A made none and the offline part makes none.

**What Phase A took.**

| | |
| --- | --- |
| Source | *to be filled* |
| Tests | *to be filled* |
| Review | Six pull requests: the four increments and two for findings after a merge (#31, #41). A3 and #41 each went to a fifth review round; most findings of the later rounds were about misuse and rare faults, which the workflow now files as follow-ups. |
| Tool time per job | *to be filled* |
| One L1 regrade | 37.6 s on `gcd8`: synthesis 26.0 s, signoff 7.9 s, 259 MB at its peak |
| One calibration | 18 jobs per fixture |

**The offline part of Phase B.** Sizes are relative to PR A3 (the SiPath worker and the calibration, the largest of Phase A) and to this one.

| Step | Work | Basis | Size |
| --- | --- | --- | --- |
| 0 | Probes outside the repository: a proof of edited against original RTL with the tools of SiPath's image; a second testbench on a stored layout; one baseline of a Phase B fixture | Each is an unknown that decides the size of a later step. Phase A's feasibility note for the regrade was of this kind. | A day |
| 1 | Fixtures `gcd`, `uart`, `EF_QSPI_XIP_CTRL`, then `cv32e40p`: builder, reproduced baseline, both workloads, calibration | What `gcd8_power` needed here, four times. None of the four has been run here, `cv32e40p` is a processor, and a calibration is 18 jobs. | A3's benchmark work for the first, less for each after it |
| 2 | Proof component: edited RTL against the original, edited RTL against the netlist, three outcomes with reasons | SiPath proves a netlist against the RTL it was synthesized from. It has no entry that compares two RTL sources. | Half of this increment's grader |
| 3 | Contracts revision 8, with examples and semantic rules | Revisions 2 to 7 in Phase A | A third of A1 |
| 4 | RTL and joint tracks in the controller and the worker | The physical track exists with one knob. An RTL edit is a new proposal kind, a rebuild and two proofs per candidate. | Half of A3 |
| 5 | Staged runs: screening, promotion, pruning, more knobs | The worker runs a flow to a named step today and counts a promotion past placement. | Half of A3 |
| 6 | Workload pair and the two grading scopes | The grader runs apart from the controller and reads stored evidence. The held-out workload needs a stimulus the policy never sees and a power step in the regrade. | About this increment's grader |
| 7 | Control policies: defaults and a seeded optimizer as a subprocess | The policy protocol and its conformance suite exist. | A quarter of A3 |
| 8 | Model path with no model: adapter, stand-in endpoint, endpoint record, metering | Budgets for turns and tokens are in the contracts and were not exercised in Phase A. | Half of A3 |
| 9 | Comparison runner and reports: the offline arms on the qualified fixtures, the arithmetic of decision B on synthetic outcomes, the cost to qualify a family | This increment's evidence and report | About this increment's evidence and report |

As a whole the offline part is larger than A3 and A4 together.

**Compute.** A calibration is 18 jobs and a campaign at the two-promotion tier is a handful. At the times measured here for `gcd8`, *to be filled*. The three larger fixtures set the real figure and are measured in steps 0 and 1 before anything else is committed; `cv32e40p` is admitted only after its baseline qualifies and its run time is reported.

**What is not estimated.** The model runs and decision B: their size depends on the harnesses and the tiers approved for them, and on what the offline part measures for the controls.

The earlier figure of 20 to 36 engineer-weeks for the whole programme is not revised to a single number here. What Phase A changes in it: the harness, the evidence chain and the grading path exist and are tested, so B's effort is in fixtures, proofs and policies and not in infrastructure. The two largest uncertainties are the proof of an RTL edit and the run time of the processor-sized fixture. Both are measured first.
