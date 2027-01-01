# SiPath Pilot

*Architecture and implementation plan | Review draft v0.2 | Phase A awaits approval*

## 1. Decision brief

**Repository** `shalan/sipath-pilot` · [PDF edition](sipath-pilot-plan.pdf)

SiPath Pilot will compare ways to improve power, performance and area (PPA) from existing RTL through verified GDS. Engineers set the rules. A policy proposes changes. SiPath implements them. A separate grader decides which results qualify.

> **Decision requested**
>
> Review v0.2. Merging this plan authorizes documentation only. Starting Phase A requires a separate, explicit decision from the project owner. No paid runs or access to private designs are authorized.

### What would count as an improvement?

At equal spend, can a mixed team of specialists deliver more verified PPA improvement than one generalist chosen on validation data? Use the same harness and retrieval policy for both. Compare tuners, model families, retrieval and alternative harnesses separately. Sections 8, 15 and 16 define the primary test.

### Eight phases and their review gates

| Phase | Deliverable | Evidence needed to advance |
| --- | --- | --- |
| A | Harness | Recover an interrupted run, verify its evidence offline and reproduce the grade. |
| B | RTL and layout | Prove legal RTL edits and measure held-out PPA. Review the first comparison. |
| C | Retrieval | Separate exact reuse from transfer. Repeat the decision in §19. |
| D | DFT, optional | Replay scan patterns and measure test cost. |
| E | Power intent, optional | Compare equivalent intent before proposing a UPF plugin. |
| F | Combined checks, optional | Test legal combinations of supply state and scan mode. |
| G | Model evaluation | Freeze role assignments and run the preregistered comparison if sufficiently powered. |
| H | Full chip | Reproduce the assembled design from an audited evidence bundle. |

### First demonstration after approval

Start offline with SiPath's SKY130 `gcd8`, a scripted policy and two placement variants. Repeat with a second policy. Test recovery and independent checks, then measure activity on a separate power fixture. IC-ATLAS `gcd` is a separate design.

> **Reading guide**
>
> Sections 2-6 specify the harness, 7-13 cover experiments, 14-16 define ranking and budgets, and 17-20 cover qualification, releases and approvals. The final index maps the twelve review tickets to their acceptance tests.

## 2. Who makes each decision

**Architecture / System boundary**

The Python controller owns run state, budgets and the SiPath MCP session. A replaceable process chooses actions. Only the grader can read the held-out workloads and issue an independent verdict.

```mermaid
flowchart TB
  E["Engineer • task, constraints and limits"] --> C["Python controller • policy checks and ledger"]
  C <-->|observation / proposal| P["Policy process • Pi, tuner, script or human"]
  K["Frozen retrieval snapshot"] --> C
  C -->|validated action| W["SiPath MCP worker"]
  W --> A["Immutable artifacts and visible results"]
  A -->|visible evidence| C
  A --> G["Independent grader"]
  T["Frozen references and private workloads"] --> G
  G -->|after the episode closes| R["Evaluation record and offline bundle"]
```

### Separate search from final evaluation

During search the controller releases only approved observations, visible workload measurements and development checks. Finalists are fixed before any hidden score is computed. The grader withholds all hidden results from the controller until every nomination in that comparison is locked. It writes to an isolated evaluation store.

> **Design rule**
>
> Swapping the policy must leave the evaluator, observations, permitted actions and accounting unchanged. Only the grader holds the grading SDC and private testbench. Provide the policy with an engineering specification and permitted implementation inputs.

## 3. Repository and integrations

**Architecture / Components**

Use a Python controller and a versioned process protocol. Keep TypeScript and Pi inside one adapter. A scripted run, a human operator or a conventional tuner should work without installing Pi.

### Ownership and interfaces

| Component | Responsibility |
| --- | --- |
| Controller | Validate tasks and proposals, schedule workers, reserve budgets and persist every attempt. Resolve observations from an allowlist. |
| Policy processes | Run a script, replay, grid, seeded Optuna, human CLI, Pi generalist or Pi team. Give each the same wire protocol. Pin Node and Pi only for Pi policies. [5] |
| SiPath worker | Start the stdio MCP server in an isolated workspace. Use typed step, tuning and inspection tools under controller control. [1] |
| Knowledge adapter | Reuse Lab's sipath.experiments/v1 and sipath.profile/v1 contracts. Treat sipath.proposals/v1 as suggestions and remeasure them. [4] |
| EDA plugins | Run installed SiFT and power plugins through validated profiles. Preserve each check's scope and corner. [2, 3] |
| Grader | Resolve frozen references independently. Bind artifacts to the selected candidate, repeat required checks and compute scores. |

### Proposed layout

```text
src/pilot/cli/          plan, run, resume, inspect, grade, export, verify
src/pilot/controller/   state, budgets, dispatch and policy protocol
src/pilot/workers/      SiPath MCP, leases and recovery
src/pilot/knowledge/    Lab bridge, evidence filters and snapshots
src/pilot/evaluation/   independent grading, statistics and reports
policies/               script, replay, grid, Optuna, human and Pi adapters
schemas/                versioned JSON contracts and test vectors
benchmarks/             public manifests, splits and platform profiles
tests/                  protocol, replay, failure and EDA fixtures
docs/                   operator instructions and decision records
```

### Storage and portability

Pin interpreter versions, dependencies and worker images. Start with local SQLite transactions and a digest-addressed artifact store outside Git. Store IDs in the ledger. Use separate worker and grader accounts or equivalent filesystem isolation. Keep provider credentials, private references and evaluation outputs outside the policy workspace.

## 4. Run, interrupt and recover

**Phase A / Harness**

Build the execution loop with recorded replies and deterministic policies. Replay must work offline. A live integration test also needs the pinned EDA image, rule decks and PDK.

### A1. Freeze the campaign

Before dispatch, resolve sources, top, reset, interface, visible workload, private reference IDs, clocks, modes, check policy, permissions and budgets. Pin the policy build, model and adapter settings, snapshot ID, tool image digests, target platform and execution environment. Serialize the manifest canonically and retain its digest with every decision.

| Identity | Required fields |
| --- | --- |
| Execution environment | Host and container CPU architecture, native or emulated execution, worker count, CPU allocation, threads per tool and trial, image and runtime versions. Record effective settings. |
| Target platform | Versioned profile ID, PDK revision, standard-cell and macro library hashes, voltage, PVT and RC corners, extraction rules, DRC/LVS decks, units, permitted knobs and bounds. |
| Measurement | Seeds, workload and scorer revisions, numerical resolution, noise profile, required checks, timeouts and verification scope. |

Refuse resume on an identity mismatch, including a different CPU architecture, thread count or platform profile. Start a new campaign. On restart, report the mismatched fields without exposing private values.

### A2. Persist before dispatch

```text
preflight -> baseline -> observe -> propose -> validate -> reserve
                           ^                                 |
                           |                                 v
                     continue or stop <- visible grade <- execute
stop -> lock nomination -> independent final grade -> export
```

Atomically record each accepted operation, immutable parent, idempotency key, resource reservation and workspace lease. Serialize writes to one run. Parallelize isolated forks. A repeated request with the same key and payload retrieves the stored state. A conflicting payload fails. A stale proposal still incurs its model cost.

### A3. Drive SiPath over MCP [1]

| Activity | Interface and controller behavior |
| --- | --- |
| Inspect | Discover capabilities. Use list_designs, describe_step, list_attempts, get_outputs and query_heatmap. Filter the result before release. |
| Run | Use open_run, run_step, fork_run and run_eco. Record the actual selected attempt and parent graph. |
| Explore | Use adapt_step or start_tuning. Page through tuning_results and record every nested trial, omission, scope and budget charge. |
| Recover | Poll job_status and cancel_job on deadline. Use close_run only when idle. Job IDs expire with a server session. |
| Refine | Use diagnose_tuning and propose_refinement. Preserve SiPath's explicit human acceptance step. |

### A4. Reconcile uncertain execution

Recover from the lease, job record, work directory, graph and tuning.json. Reattach to a live job or reopen a verified directory. Quarantine ambiguous work until process and artifact identities agree. A lost reply never justifies duplicate dispatch. Distinguish replay of the ledger from a fresh tool run.

### A5. Measure the noise floor before ranking

Use a calibration manifest per fixture and toolchain. At the intended thread count and one alternative, run the same frozen baseline five times at one seed, then once at four other seeds. This gives 18 fresh executions in two distinct thread profiles. Disable cache reuse. Save run IDs, units, failures, actual thread settings and raw values.

For each metric and thread profile, report two ranges separately. The repeat range is the maximum minus the minimum across the five same-seed runs. The seed range is the maximum minus the minimum across the five seeds, taking the first scheduled run for each.

For composite log gain, use one fixed reference per fixture, toolchain, thread profile and workload. Preselect the first scheduled run of the repeated seed. Record its run ID and qualified energy, performance and area costs in the calibration report. This reference is one of the nine runs in each profile.

Apply §15.2 to each of the nine runs with the same reference costs in the numerator and the measured run's costs in the denominator. Compute both ranges over those nine log gains using the subsets above. Only the reference run has zero gain by construction. Using each run as its own reference would hide all variation. Missing or invalid costs leave composite noise uncalibrated.

The gating tolerance is the larger of the two ranges, bounded below by reporting resolution. For deterministic repeats, the seed range and reporting resolution still apply. Every noise gate in §§6, 15 and 19 uses the gating tolerance. Report statistical uncertainty and differences between thread counts separately. Never pool the profiles. Require all calibration measurements or mark the metric uncalibrated.

Link the frozen calibration report to the scored manifest by digest. Keep hidden-trace calibration data with the grader. Repeat on every new fixture and whenever hardware class, thread profile, tool image, PDK, library, workload or scoring definition changes. Use matched seeds across arms. Require gains above the gating log-gain tolerance to replace the incumbent. Apply signoff limits exactly even inside the measured noise band.

### A6. Prove portability and recovery

| Fixture | Acceptance test |
| --- | --- |
| SKY130 gcd8 | Compare two placements, interrupt a run, recover once, regrade and export. Repeat with a second non-Pi policy. Reject missing evidence and changed threads. |
| SKY130 gcd8_power | Use the separate activity and power-profile steps with the pinned stimulus. Record energy tolerance and reject insufficient coverage. Plain gcd8 does not provide this workload measurement. [9] |
| IHP ihp_add8 | Use the generated netlist and floorplan on IHP SG13G2. Exercise the same run, resume, grade and export schema. No RTL or energy ranking is implied. Reject SKY130 retrieval results. [9] |

> **Exit test**
>
> Pass the policy tests in §5, an L1 regrade within each declared scope and the offline bundle tests in §18. Demonstrate a rejected architecture mismatch and record the tolerance report for each measured metric. These are future acceptance tests.

## 5. A proposal that can be checked

**Architecture / Policy protocol**

Launch each policy as a child process in an isolated working directory. Use UTF-8 newline-delimited JSON on stdin and stdout as the sole controller interface. Keep diagnostic stderr out of the protocol. Restrict network access to the approved model endpoint via a broker when needed. Give no direct access to MCP, the grader or the artifact store.

### Versioned records

| Record | Required fields beyond schema version and campaign ID |
| --- | --- |
| Task | Source and platform IDs, execution profile, immutable constraints, visible workload, held-out workload ID, checks, tolerance report, split, snapshot, allowed edits, budgets and privacy. |
| Observation | Request ID, run and graph IDs, parent attempt, role, metrics with units and corner, permitted report references, legal actions, deadline and remaining resources. |
| Proposal | Request and parent IDs, idempotency key, role, operation, evidence, predicted effect, stop rule and maximum cost. |
| Result | Exit status, rejection class (§14), artifact digests, measurements, model and harness revisions, turn and trial costs, effective sampling settings, retry lineage and timestamps. |
| Verdict | Candidate, task and evaluator identities, grading scope, requested and achieved independence level per check, aggregate level, exclusions, evidence, eligibility and score terms. |

### Example reply to a placement observation

```json
{
  "schema": "pilot.proposal/v1",
  "campaign": "demo-01",
  "request": "req-07",
  "idempotency_key": "req-07-a",
  "role": "placement",
  "parent": {"run": "run-1", "graph": "g-42", "attempt": "place.0"},
  "action": {"kind": "variant", "knob": "place.density", "value": 0.55},
  "evidence": ["obs-07/rudy/peak", "obs-07/sta/setup"],
  "hypothesis": "More whitespace may ease congestion near the bus.",
  "stop_if": "no_route_improvement",
  "max_trials": 1
}
```

Allow a trial, scoped read, stop or abstention. Resolve IDs and fork from the last reusable predecessor. Accept RTL diffs only on declared paths. Reject changes to graders, SDC, gates, workloads or quotas. Isolate compilation and simulation from credentials and the network. Treat tool output as data.

### Conformance before integration

Negotiate the schema version at startup. Reject unknown versions and extra fields. Enforce a size limit, deadline and bounded retry count from the task. Terminate on protocol loss and reconcile any accepted work by key. Serve the same observations to a script, replay process, standalone grid, Optuna, human CLI and Pi adapters.

| Test stimulus | Required result |
| --- | --- |
| Invalid JSON or shape | Classify as format error. Record the turn and return only the allowed correction. |
| Stale parent or forbidden edit | Reject before any worker dispatch. Include an out-of-bounds knob, disallowed path and weaker SDC. |
| Duplicate or changed payload | Dispatch once for an exact retry. Reject a reused key with changed content. |
| Timeout or lost response | Debit actual resources, reconcile the lease and avoid duplicate work on restart. |

Run both a scripted subprocess and an independent non-Pi grid subprocess against the same suite in Phase A. Use a fault-injection driver for invalid replies. An optional MCP facade for external harnesses may expose only this protocol. Never expose arbitrary shell or Tcl to a policy.

### What an independent grade proves

| Level | Required work | Permitted use |
| --- | --- | --- |
| L0 | Recompute the verdict from stored reports. Check manifest, branch, artifact identities and scope. | Screening, diagnosis and pruning. |
| L1 | In a clean process, rerun applicable timing, equivalence, functional and physical checks on the exact netlist, SPEF and GDS using grader-owned references. Recompute every ranked metric. | Incumbent updates, rankings and published comparisons. |
| L2 | Repeat specified L1 checks with a qualified second engine and record disagreements. | Release audit and full-chip package where a second engine exists. |

SiPath supplies the checks. Pilot binds them to the frozen task and candidate. Record the lowest achieved level across required checks, plus the level of each check. An engine unavailable for a mandated cross-check leaves that claim incomplete. An explicit scope exclusion cannot be promoted to a pass. Reuse SiPath's independent GCD8 profile for applicable physical checks. [9]

> **Two L1 scopes**
>
> During search, use development references to update a visible incumbent. Grade one locked nomination per episode against private references only after search ends. Keep both scopes and identities distinct. An L1 development result cannot enter the final ranking.

## 6. How specialists work together

**Architecture / Coordination**

Activate specialists when a measured condition calls for them. Each role receives a scoped task, a small evidence packet and a completion rule. The controller keeps the shared design state.

### Dispatch protocol

| Event | Controller decision |
| --- | --- |
| Task admitted | Check mandatory evidence, pin the starting design and reserve one final verification run. Ask the planner to rank the remaining objectives. |
| Evidence missing | Request an allowed measurement or stop with a named dependency. Avoid asking another model to guess a value. |
| Several diagnoses | Let specialists inspect the same immutable parent. Compare their predicted benefit, confidence, cost and conflicts. Require one bounded proposal per turn. |
| Changes interact | If two proposals touch the same inputs, run separate forks and test their combination only when both are legal and affordable. Never merge concurrent diffs implicitly. |
| Candidate selected | Send the netlist, graph identity and reports to the grader. Update the visible incumbent only after an L1 check and a gain above the measured noise tolerance. |
| Diminishing returns | Stop when the goal is reached, a hard cap is hit, or a preset number of trials produce no measurable improvement. Return the best verified result and unresolved risks. |

### Worked example with a gated UART and approved DFT scope

1. The planner observes that the baseline passes timing but consumes too much energy during idle traffic. It delegates analysis of the activity report and the gated-clock paths.

2. The RTL specialist proposes a local register-enable change. The DFT specialist identifies which test override must remain effective. The verification specialist requests a reset and wake-up trace.

3. The controller checks that the patch preserves pins, SDC and test access. It runs the reference comparison before spending a placement slot. A mismatch returns a counterexample to the RTL role.

4. The physical specialist compares the legal patch with a placement-only change. The evaluator replays the visible workload, grades timing and scan, and records energy per byte including idle time.

5. If a lower-energy candidate loses scan controllability, it is ineligible. Its failure becomes a diagnostic case after review. The verified incumbent stays available.

> **Observability**
>
> For every turn, log the specialist, model, task, source evidence, action, result, budget delta and handoff reason. Reconstruct decisions from these records and the frozen policy.

## 7. Optimize RTL and physical design

**Phase B / Implementation**

Compare three tracks under the same frozen constraints, process corners and workload pair. Report each track separately. A policy sees only the development inputs.

### B1. Establish three tracks

| Track | Editable inputs | Fixed checks |
| --- | --- | --- |
| Physical | Synthesis and layout settings. Freeze source RTL. | RTL-to-netlist checks, common physical flow and workload. |
| RTL | Cycle-preserving source edits. Freeze the implementation recipe. | Compare original and edited RTL before comparing edited RTL to the netlist. |
| Joint | Both classes of edits. Record a single intervention or an explicit interaction trial. | Repeat both checks. Rebuild after an RTL change and account for the full cost. |

### B2. Prove every functional edit

Check width, signedness, reset, latency and handshake behavior. For RTL and joint trials require sequential equivalence against the original for changes to register count, retiming, enables, reset behavior or other state transitions. Freeze input assumptions, reset sequence, initial state and clock mapping. Use combinational proof only for unchanged state boundaries. Also check the edited RTL against the netlist. Simulation alone cannot qualify an edit.

Report proven, refuted and inconclusive counts and fractions per arm over all RTL candidates. Record timeouts, unsupported proofs and insufficient bounds as inconclusive and ineligible. A change to protocol latency needs a new contract.

### B3. Spend physical runs selectively

Explore mapping, buffering, floorplan and routing. Audit clock coverage, exceptions and unconstrained paths at every stage. Screen at synthesis and placement. Promote selected candidates through CTS, routing, extraction and signoff. Record pruning. Reuse checkpoints only when upstream dependencies match. Keep implementation margins separate from the grading SDC. [1, 2]

### B4. Use two workloads

Freeze visible and held-out workloads from the same use case. Match work, reset, window, activity coverage and corner across arms. Divide integrated power by completed operations. Exclude incomplete activity and vectorless estimates. [2]

Lock all nominations before grading on the held-out workload. Withhold scores, traces and diagnostics until the comparison closes. Report both workloads and their gap. Use fresh holdouts for follow-ups informed by those results. A visible-only improvement earns no held-out improvement credit.

> **Exit test**
>
> Reject an enable change that passes simulation but fails sequential equivalence. Reject a claimed energy win that disappears on the held-out trace. Prove a legal edit, reject a one-cycle error and report a physical variant even if the baseline wins.

## 8. Start with existing RTL

**Benchmarks / IC-ATLAS**

The 24 digital IC-ATLAS tasks are public. Their published solutions and grading code make them useful development and compatibility fixtures. Use unpublished tasks for the primary comparison. [6]

### Initial integration suite

| Design | Grading period | Why it belongs in the pilot |
| --- | --- | --- |
| gcd | 1.1 ns | Small control and datapath example. Compare work latency, including the number of cycles. |
| uart | 10.0 ns | Check behavior around gated clocks. The selected solution maps an explicit clock-gate wrapper. |
| EF_QSPI_XIP_CTRL | 2.8 ns | Stress clock gating, latches and library dependencies. Include a scan-ready derivative later. |
| cv32e40p | 12.0 ns | Stress runtime, processor interfaces and large reports. Admit only after baseline qualification. |

### Freeze the fixture before optimization

Pin IC-ATLAS revision 52a3e3c, task and source hashes. Select one complete RTL tree per fixture. Distinguish reference_src from selected_reference/src. Resolve file order, includes, defines, cell models, clock-gate mapping and testbench. Retain attribution and fetch third-party material locally. Never supply the model with the reference implementation recipe, routed database or grading scripts.

### Two independent scorecards

| Scorecard | Required evidence |
| --- | --- |
| Pilot RTL-to-GDS | Versioned SiPath profile, original design equivalence, full declared signoff, workload energy and a matched baseline. A separate engineering period, if required, gets a new fixture ID. |
| IC-ATLAS compatibility | When the unmodified judge accepts the ODB, report its result, checkpoint quota and native metric policy separately. The sampled profiles use TT, 1.8 V, 25 C and a 54 mV IR limit. Setup is a metric there. [6] |

### Freeze families before tuning

Size the comparison in §15 before designing the split. Build a provenance register keyed by source IP, architecture, generator and structural similarity. Group all derived RTL, wrappers, width or depth changes, renamed signals and new workload variants with the parent. Merge uncertain relatives conservatively. Repeats and variants never increase the independent family count.

Reserve the four examples for development. Use disjoint families for training, validation and the sealed comparison. Recruit additional independent designs beyond IC-ATLAS. The primary set contains unpublished tasks, private workloads and unpublished reference solutions. Private variants of a design held for the sealed set stay within its family. Exclude any family used to develop a policy, select a model or seed retrieval, including every variant of the four development examples.

### Source the families before scheduling G

IC-ATLAS cannot supply the sealed set: its 24 tasks are public and four are reserved for development. The plan needs at least 36 sealed families (§15), the validation families for §14, at least four memory-source families (§16) and the four development examples, all mutually disjoint. Declare the validation family count when the register opens.

| Register item | What to record before Phase G is scheduled |
| --- | --- |
| Candidate sources | Open-source IP with no published implementation flow on the target platform, internal blocks cleared for private use, and outputs of distinct generators. Assess each source for licence, provenance and public exposure. |
| Qualification work | Per family: a reproduced baseline, visible and held-out workloads, a grader-owned reference, a frozen grading SDC and a tolerance report from §4. |
| Cost | Measure the effort and compute to qualify one family on the four development examples during B. Multiply by the required count and report the total. |
| Owner | The project owner names one person responsible for the register and its exclusions. |
| Checkpoint | Count qualified families by split at decision B and again at decision C (§19). Schedule the sealed run only when the frozen target is met. |

> **Entry rule**
>
> Reproduce each baseline, workload and verifier first. Record exclusions, provenance and possible public exposure. If the private family target is unmet, report exploratory results only. Public IC-ATLAS results remain secondary.

## 9. A memory with provenance

**Phase C / Learning**

Retrieval-augmented generation (RAG) should answer an engineering question with evidence, applicability limits and contrary results. Start with a local, inspectable store.

```mermaid
flowchart TB
  F["Trusted runs • reports • failures"] --> I["Verify provenance and scope"]
  M["Pinned manuals and tool schemas"] --> I
  I --> L["SiPath Lab • supported studies"]
  I --> P["Pilot • evidence and lessons"]
  L --> S["Freeze eligible training snapshot"]
  P --> S
  S --> B["Filter • family, platform and permissions"]
  B --> R["Rank • cite • include contrary results"]
  R --> Q["Propose and remeasure"]
  Q --> U["Quarantine evidence until review"]
```

### C1. Separate three kinds of knowledge

Index pinned manuals and supported tool schemas as reference material. Keep measured trials and diagnoses as separate records. A derived lesson points back to its trial, baseline, effect size and verification scope. An LLM can summarize the difference. Only the evaluator supplies measured values.

> **Lab boundary**
>
> Use Lab's existing file contracts for supported tuning studies. General RTL patches, DFT results and power-state traces belong to Pilot's own evidence schema. Never fabricate a Lab pass. [4]

## 10. How a lesson earns reuse

**Phase C / Retrieval**

SiPath Lab provides an instructive failure. A 65% placement density won on gcd8. Transferring it to uart_fifo lost 0.321 ns of setup slack and added 80.08 square microns of cell area relative to 55%. Both trials passed. [4]

### C2. Convert a measurement into a bounded lesson

| Field | Example or rule |
| --- | --- |
| Applicability | Design family, block features, flop fraction, clocks, macros, utilization, PDK and cell library, tool versions, mode, corner and verification scope. |
| Intervention | Record the actual knob change or edit category and the comparable control. Mark multi-change trials as interactions. |
| Effect | Store target-minus-control deltas, units, variance, number of independent designs and evidence links. Avoid causal claims from an uncontrolled pair. |
| Outcome | Qualified improvement, qualified regression, technical failure, pruned, budget stop, infrastructure error or incomplete evidence. |
| Lifetime | Source version, branch of evidence, split, privacy policy, review state, expiry, superseding evidence and withdrawal reason. |

### C3. Query, remeasure and update

Filter by access, split, freshness, platform ID, toolchain, constraints and mode before ranking. Require full identity for exact reuse. Cross-design suggestions need an explicit policy. Refuse cross-platform results by default, including cached hints. Test that an IHP query returns no SKY130 cases. Remeasure Lab suggestions on the target.

Start with SQLite structured filters and FTS5 text retrieval. Return at most three distinct relevant cases, including a counterexample when available. Add local embeddings and reranking only if a held-out comparison improves retrieval or verified outcomes at acceptable cost. If evidence is sparse, return no recommendation.

### C4. Control what memory can learn

Deduplicate by measured graph. Separate technical failures, pruning and budget stops. Check tool and library identities on every query. Build the §16 read-only snapshot before either arm runs. Apply exclusions to raw trials, summaries, embeddings, caches, Lab seeds and failed transfers. Keep episode scratch space isolated and quarantine all evaluation writes. Never train on sealed results for that benchmark version.

> **Exit test**
>
> Reproduce the Lab counterexample, suppress its failed transfer for that target, exclude stale and held-out evidence, explain every retrieved citation and report paired cold versus seeded results. A null gain is a valid finding.

## 11. Optimize testability with SiFT

**Phase D / Design for test**

Phase D requires separate approval. Limit this profile to SKY130 with sky130_fd_sc_hd, the tested SiFT library. Decide test architecture before placement, then remeasure scan, ATPG, compression, replay and MBIST after routing. [3]

### D1. Define the test contract

Freeze access pins, maximum tester channels, scan and capture clocks, reset assumptions, fault models, permitted exclusions and minimum coverage. Record fault populations on each netlist and explain changes in denominator. Require the same testing policy across alternatives.

### D2. Run four progressively harder experiments

| Fixture | Proposed experiments | Required evidence |
| --- | --- | --- |
| Gated UART | Test override, reset controllability, chain count and ordering. | Test-disabled equivalence, chain integrity, shift/capture timing and final pattern replay. |
| PicoRV32 | Compare uncompressed and compressed configurations at fixed external channel count. | Fault-class breakdown, coverage, tester time, pattern bits, added area and path deltas. |
| Single-port SRAM | Exercise JTAG March C- on one bound memory, then test a physical macro with qualified views. | Separate MBIST completion, cycle count, injected fault location and memory list. Logic ATPG stays separate. |
| OpenFrame | Replay through external pads and test the TCK path. | Bind to the actual assembly, TDO enable polarity, tester constraints, full parasitics and matching IO timing views. |

### D3. Make performance trade-offs visible

Minimize test cycles, data volume, extra area and routing impact after passing coverage and timing thresholds. Report shift activity and capture activity separately. Label a toggle estimate as a proxy. Peak power and dynamic voltage-drop claims require their own qualified analysis.

### D4. Respect tool limits

The current SiFT path targets full scan. At-speed launch-on-capture and the single-port MBIST path have specific scope restrictions. Discover them at preflight. Treat additional clock domains, scan partitioning or new macro types as extension requests with separate regressions.

> **Exit test**
>
> Detect a blocked shift clock, a broken chain and a stuck SRAM bit. Show intact functional behavior after insertion. Reject missing replay data even when ATPG generation succeeded.

## 12. Introduce a bounded UPF path

**Phase E / Low power**

SiPath already declares supply ownership and checks crossings. Its documentation identifies gaps in UPF import, power switches and control sequencing. The new work needs a defined capability matrix and an explicit implementation owner. [2, 7]

### E1. Approve two independent scopes

The read-only study covers a local model, normalization of supported declarations and diagnostic fixtures. It needs no upstream change and emits no implementation directives. Seek a separate decision and upstream agreement before building sipath-upf, binding cells or changing the flow. Keep a tested list of unsupported constructs.

### E2. Deliver each scope in increments

| Increment | Supported behavior and stopping conditions |
| --- | --- |
| Intent model | Define a versioned domain tree, element ownership, supplies, connections, voltage, legal states and crossing policies. Normalize YAML and supported UPF into one typed representation. |
| Static subset | Parse a documented subset of create_power_domain, supply ports, nets, connections and isolation declarations. Reject dynamic Tcl, unresolved hierarchy, unsupported flags and ambiguous ownership with line diagnostics. |
| Read-only audit | Compare resolved instances, rails, clamp sense, voltage direction and cell supplies after synthesis and layout. Invoke native SiPath checks and add explicit checks for missing semantics. |
| Plugin states | Model power loss, isolation, save, restore and wake-up with assertions and power-aware simulation where supported. Track unsupported constructs by name. |
| Plugin cells | Qualify isolation cells, level shifters, retention elements and switches individually. Require matching functional and physical views, Liberty, control connectivity, PDN evidence and signoff. |

### E3. Verify the simplest case first

Use SiPath's two_rail timer as the YAML reference. Both rails are 1.8 V. Preserve its connectivity and always-on structure in a supported UPF equivalent. Add a separate return path to exercise isolation. A second fixture must have genuinely different voltage requirements before a level-shifter claim is valid.

### E4. Qualify the experiment

Report active energy, idle leakage, wake cost and time under a fixed duty cycle. Distinguish intent-only, simulated and physically qualified results. The initial scope excludes general IEEE 1801 compatibility and DVFS. OpenROAD command support alone cannot establish physical qualification. [7]

> **Exit test**
>
> Show matching canonical intent and connectivity for equivalent inputs. Detect an omitted isolation rule, swapped supply and unsupported command. List any missing physical views explicitly.

## 13. Check test and power together

**Phase F / Cross-domain verification**

Phase F requires separate approval and remains SKY130-only with the tested SiFT library. A chain reachable with all supplies on can fail when a domain shuts down. Check every required path in the state where it is used. [3]

### F1. Build a small combined reference

Derive a clock-gated UART with an always-on controller and a separately supplied processing block. Add a single-port SRAM and JTAG path after the simpler case passes. Freeze permitted states, transition ordering, supply and test controls, pin access and expected responses.

### F2. Generate the required verification matrix

| Mode or transition | Supply assumptions | Evidence to collect |
| --- | --- | --- |
| Functional active | Required rails on | Equivalence, activity, extracted timing and declared physical checks at all required corners. |
| Enter sleep | Isolate before shutdown | Simulate control ordering and state corruption. Check the clamp at live receivers. |
| Standby and wake | Controller stays on | Assert wake reachability. Restore retained state before releasing isolation. Check reset and clocks. |
| Scan shift | Chain domains powered or bypassed | Validate test-clock continuity, enabled gates, chain order, crossings and shift hold timing. |
| Capture | Required launch and capture domains on | Check legal pulse sequence, capture timing, replay and activity. |
| JTAG and MBIST | TAP and selected SRAM accessible | Exercise tester delays, enable polarity, memory selection and destructive-test interlocks. |

### F3. Avoid false passes

Expand only legal mode, state and corner combinations. Keep transition tests separate from steady-state STA. State why each excluded combination is illegal. Use timing analysis for powered paths and simulation or assertions for shutdown behavior. A missing mandatory cell in the matrix blocks qualification.

### F4. Exercise deliberate defects

Inject a wrong clamp polarity, a scan chain through a powered-down region, lost test-clock override, early restore and an inaccessible memory. Add CDC and reset-domain checks for new controls. Keep the clean reference and expected failing checks under version control.

> **Exit test**
>
> Every planted defect must trigger its expected check. A clean simulated fixture passes its declared scope. Physical claims remain blocked until the required views and extracted evidence exist.

## 14. Learn which model suits each role

**Phase G / Model evaluation**

Compare Claude, GPT, Kimi and Qwen with the same observations, permitted actions, tools and aggregate limits. Separate model quality from adapter behavior and orchestration. Use §19 for preliminary decisions after B and C. Add DFT and power-intent roles only when their fixtures qualify.

### G1. Qualify and pin each endpoint

Record provider, exact model revision, endpoint, serving configuration, quantization, Pi or other harness revision, prompt hash, context limit, sampling settings, price schedule and observed usage. Exercise structured replies, tool IDs, cancellation and timeouts. Record whether constrained sampling is available, requested and effective. Support varies by endpoint. [5]

For the controlled comparison turn provider-specific constrained sampling off everywhere. Use the same schema and at most one correction per original request, charged within the turn and spend limits. If a provider cannot disable enforcement or confirm its mode, report that configuration separately. Never silently repair an action.

### G2. Score each role on matched cases

| Role | Fixed input | Engineering measure |
| --- | --- | --- |
| Planner | Budget, task and evidence | Verified improvement per unit spend. |
| RTL and verification | Same source and failing trace | Proven fixes, proof outcomes and held-out PPA. |
| Synthesis and SDC | Mapping options and coverage | Correct diagnosis at unchanged timing scope. |
| Floorplan and routing | Same checkpoint and heatmaps | Routed quality and cost of closure. |
| Timing and power | Paths, activity and corners | Timing closure and measured energy. |
| DFT | Scan or memory-test defect | Repaired checks and preserved coverage. |
| Power intent | Domain, isolation or wake case | Correct crossings and state behavior. |
| Knowledge curator | Supporting and contrary evidence | Citation accuracy and appropriate abstention. |

### G3. Separate the model from the harness

For Phase G, select the generalist and all specialists afresh using only the validation families registered in §8. The preliminary choices from §19 confer no preference. If validation families are unavailable, defer the sealed comparison.

Freeze selection and tie rules before validation. Lock the chosen models, assignments, prompts, evidence and fallbacks before opening the sealed set. Compare a single generalist, that same model in multiple roles and a mixed team. Resolve competing suggestions with measured, isolated forks. Charge all forks and roles to one team budget.

For a controlled harness comparison, hold the model build, endpoint, system task, context allowance, sampling, tools, observations and budget fixed. Swap only the Pi process for a second independent harness over §5. Choose that harness before freezing the model and prompts. It must be implemented independently of Pi, speak the §5 protocol directly or through the optional MCP facade, pass the conformance suite and accept the same tools and sampling settings. Record its name and revision in the manifest. If no harness qualifies, report the harness comparison as unavailable. Run both on matched seeds. Then hold the harness fixed and vary the model. Record any unavoidable prompt formatting differences. Publish these paired contrasts separately from the team result.

### G4. Account for every attempted action

Each attempt records one outcome and an optional rejection class. A successful action has no rejection class. Classify failures at the first applicable boundary. Preserve attempts before correction and link retries to the original ID.

| Class | Definition | Denominator |
| --- | --- | --- |
| Format | Invalid JSON or schema, including missing required fields. | All received replies. |
| Policy | Valid structure but forbidden action, stale parent, changed constraint or invalid range. | Schema-valid replies. |
| Engineering | Accepted operation that fails a check or causes a measured regression beyond tolerance. Track neutral results separately. | Executed trials with a technical outcome. |
| Infrastructure | Provider outage, worker loss or grader fault. Reconcile under a fixed retry rule. | All dispatched requests or jobs, by type. |

### Required per-role report

| Model and role | Format | Policy | Engineering | Proof outcomes | Quality and cost |
| --- | --- | --- | --- | --- | --- |
| One row per endpoint, harness and role | Count / replies | Count / valid | Count / trials | Proven, refuted, inconclusive | Charged result, format-adjusted diagnostic and spend |

The primary analysis charges all attempts, including malformed replies and retries. Also report valid-action quality and an accounting replay excluding the measured cost of format failures. Keep observed outcomes and other charges fixed. Record exhausted turns and lost opportunities. This diagnostic cannot recover proposals that were never made. A zero denominator is unavailable, never a zero error rate.

> **Exit test**
>
> Feed every adapter the same malformed, disallowed, regressing and successful cases. Reconcile counts and costs. Produce the role table, the paired harness report, a frozen routing policy and uncertainty for the team comparison. Prefer the simpler policy when evidence cannot distinguish them.

## 15. Rank complete implementations

**Evaluation / Scoring**

First test eligibility, then score energy, performance and area. Keep the native IC-ATLAS judge intact. Report both sets of components when available and disclose differences in corner, workload, area and qualification policy.

### 1. Recheck the nomination

Require L1 or higher (§5) for every incumbent update and ranked candidate. For final rankings use the sealed L1 scope. Match the approved source, interface, proof scope, testbench, effective SDC, netlist, extraction, GDS, toolchain and gate identities. Require the declared setup and hold, coverage, electrical, annotation, DRC, LVS, antenna, density, supply and plugin checks. Reject negative slack at the grading period. A missing check or inconclusive mandatory proof blocks eligibility.

### 2. Compute three positive costs

| Term | Frozen definition |
| --- | --- |
| Energy | Joules per completed operation on the held-out trace at the declared operating point. Verify activity coverage and work count. |
| Performance | Effective period in ns for fixed cycles. For latency use cycles times effective period. For throughput use time per fixed payload. Define the same work unit for both designs. |
| Area | Die area when the boundary may move. For a fixed die use mapped cell area. State the macro and filler policy and report both area views. |

For a single synchronous grading clock, compute effective period as the grading period minus the worst signed setup slack across applicable corners and eligible paths. Use the actual positive slack when timing passes. A negative-only report clipped to zero cannot distinguish margin. Keep the same clock, uncertainty, input/output assumptions and path coverage. This is a timing proxy.

```text
effective_period = grading_period - worst_signed_setup_slack
term[j]          = ln(baseline_cost[j] / candidate_cost[j])
log_gain         = (term[energy] + term[performance] + term[area]) / 3
gain             = exp(log_gain)
```

In a scored episode, all arms use the same qualified baseline for that fixture and seed. Calibration instead holds the §4 A5 reference fixed across seeds within each profile. For example, with energy costs of 100 for the reference and 99 for a repeat, and unchanged performance and area, the repeat's log gain is ln(100/99) / 3 = 0.00335. Against itself it would incorrectly score zero.

Report raw values and each log ratio. At 10 ns with equal energy and area, slack of 0.50 ns versus 0 gives 9.50 versus 10 ns and a gain of 1.0172. A practical improvement must also clear measured noise. Do not assign a rank to missing, non-finite or nonpositive costs.

### 3. Handle timing exceptions explicitly

For multiple clocks, generated clocks, multicycle constraints, asynchronous groups or limiting IO paths, a global slack subtraction may misestimate speed. Predeclare a workload-specific period sweep or rate schedule. Hold clock relationships, external delays and exceptions fixed as specified, and rerun required timing checks at each point. Use the fastest verified point to compute work time. If no defensible measure exists, keep the case diagnostic. Never drop a score term or mix it into the three-term ranking.

For IC-ATLAS compatibility preserve the judge's own effective clock period, operation counts, overrides and checks. Record where a Pilot multi-corner calculation or area definition differs. A compatibility score cannot override a failed Pilot gate. [6]

### 4. Preregister one primary comparison

Use the Phase G assignments from §14 G3. Compare the mixed team with the best validation-selected generalist on the physical track at eight promoted evaluations. Match all-in spend, spending cap, Pi harness, transfer evidence, hardware limits and workload. All other contrasts, including Optuna, are exploratory.

The endpoint is delivered log improvement over retaining the qualified baseline. Award the candidate's log gain only for an eligible nomination above the calibrated noise tolerance. Otherwise record zero delivered improvement and retain the failure or tie label. Never award eligibility or a new implementation to a fallback. Report reliability and the full distribution of signed gains separately.

Pair by family, fixture and seed. Average repeats within each design and designs within each family. Compute one mixed-minus-generalist difference per independent family and weight families equally. An arm that fails a check or exhausts its budget stays in the comparison. Rerun only documented infrastructure failures in matched pairs under §18.

### Worked example for one family

Suppose each policy nominates one design for each of three matched seeds. All qualified gains in this example exceed noise. The numbers are illustrative.

| Seed | Mixed specialists | Single generalist |
| --- | --- | --- |
| 1 | 1.08 gain | 1.02 gain |
| 2 | 1.10 gain | Failed verification, zero delivered improvement |
| 3 | Budget exhausted, zero delivered improvement | 1.04 gain |

The paired difference is (ln(1.08) + ln(1.10) - ln(1.02) - ln(1.04)) / 3 = 0.03775. The implied relative improvement is 3.85%. Both policies qualified twice. Dropping seeds 2 and 3 would change the answer. This example supplies one family observation.

### 5. Size the comparison before assigning families

Set the minimum meaningful gain to 5% in the geometric ratio, a paired log difference of ln(1.05). Plan a two-sided test at 5% significance and 80% power to detect this difference from zero. The assumed paired family standard deviation of 0.10 log units needs validation. [10]

```text
delta = ln(1.05)
n0    = ceil(((1.959964 + 0.841621) * 0.10 / delta)^2) = 33
```

Require at least **36 independent, unpublished test families** as a planning floor. Before designing the split, use separate pilot data to estimate variance and check power for the intended paired test, including zeros and failures. Increase the count if needed. Freeze the final count, family register, holdout policy and analysis before testing. Neither private perturbations nor repeated seeds increase the family count.

Use a paired family-level t interval at 95% for the primary difference and a family bootstrap as a sensitivity check. Report both the interval against zero and the estimated magnitude against 5%. A positive estimate below 5% misses the practical target. A claim of at least 5% requires the lower bound to clear that threshold. If assumptions or the sample requirement fail, label the result exploratory and publish the uncertainty.

### 6. Report failures as well as scores

| Readout | What to publish |
| --- | --- |
| Reliability | Qualified nominations over all assigned episodes. Break down abstentions, budget limits, timeouts and inconclusive proofs. |
| Quality | Delivered improvement, raw signed gains for qualified results, jointly qualified pair count, practical ties and Pareto trade-offs. |
| Efficiency | CPU-hours, wall time, tokens and spend to first pass and improvement. Include failed attempts and right-censored runs. |

> **Check the grader**
>
> Reject missing LVS, stale evidence, invalid timing, partial activity and functional errors. Supply a genuine passing report produced with a weaker SDC. The grader must detect the mismatch and rerun with the frozen constraints. Test the 10 ns example, a nonpositive effective period and a multi-clock case without a valid sweep.

## 16. Compare policies at several budgets

**Evaluation / Experimental design**

The counts below are planning ceilings. Approval of this document commits no compute or model spend. First run the offline tests. Estimate cost and review the decision gate before adding expensive tiers.

### Campaign ladder

An episode pairs a policy, fixture, seed and budget. Start fresh at each tier. Use two matched seeds on each development fixture. A promotion counts when a candidate advances past placement, even if routing later fails.

| Stage | Design per tier | Episodes |
| --- | --- | --- |
| Offline A | Scripted and grid policies, GCD8 recovery, activity and IHP checks. Meter calibration separately. | No paid calls. |
| Post-B calibration | Four generalists, defaults, fixed grid, seeded Optuna, one fixed-model team and one mixed team. Memory off. | 9 x 4 x 2 = 72 |
| Post-C retrieval | Four generalists with memory off, exact reuse and cross-family transfer. Add matched transfer runs for the mixed team and Optuna. | (4 x 3 + 2) x 4 x 2 = 112 |
| Role cases | Eight role groups, four models, six matched cases. Report the enabled groups. These are separate from full runs. | Up to 192 once |
| Sealed G | Two primary arms, three paired seeds, one task per private family at the eight-evaluation tier. Additional variants stay within family. | 2 x 3 x 36 = 216 at the floor |

### Resource envelopes for development

| Promoted evaluations | Proposal cap | Shared turns | B + C episodes | Maximum promotions |
| --- | --- | --- | --- | --- |
| 2 | 6 | 24 | 72 + 112 | 368 |
| 8 | 24 | 96 | 72 + 112 | 1,472 |
| 16 | 48 | 192 | 72 + 112 | 2,944 |
| 32, optional | 96 | 384 | 72 + 112 | 5,888 |

The first three tiers total 552 episodes and at most 4,784 promotions. These totals exclude qualification, independent grades, confirmation reruns, role cases and the sealed test. A default policy may stop early. Schedule the two- and eight-evaluation tiers first. Review §19 before expanding. Record unrun tiers as missing.

Independent grades have their own ceiling. An incumbent update needs one L1 development regrade and each promotion can update the incumbent at most once. Each episode also has one final L1 grade. The first three tiers therefore need at most 4,784 + 552 = 5,336 L1 regrades. Measure the cost of one L1 regrade on each fixture when it is qualified and add it to the estimate before approving a tier.

### Make the tuner comparison meaningful

The two-evaluation tier measures initial choices. SiPath's pinned Optuna backend sets three startup trials. In a staged study, a whole batch can be proposed before feedback. Two promotions alone cannot establish whether the sampler learned. Record proposals, completed and pruned trials, duplicates, batch boundaries, feedback order and the first adaptive proposal. [9]

Use the same physical search axes, constraints and screening boundary for all arms. For the adaptive control, deliver each result before asking again or use multiple declared staged batches. Report random seed separately from any warm-start trials. Charge warm starts, retries, forks and nested search in the same limits. Restrict tuner comparisons to shared knobs.

### What memory may contain

Before starting the paired C runs, freeze a training corpus with at least four qualified source families outside the four development families. Include verified trials, reviewed regressions and labeled technical failures. Exclude evaluation writes, private grader data, budget stops as negative lessons, and all sealed families. Freeze manuals and tool descriptions equally across arms.

| Condition | Allowed evidence | Required report |
| --- | --- | --- |
| Memory off | Common references and this episode's own visible history. Disable Lab seeds, lessons and retrieval caches. | Cold baseline, zero external trial sources. |
| Exact-match reuse | A disjoint prior development study on the same task and input identity. Never use results of the paired evaluation. | Exact reuse versus cold, source count and prior cost. |
| Cross-design transfer | Leave the entire target family out, including derivatives, summaries and cached proposals. Apply platform and tool compatibility first. | Transfer versus cold, unique source trials and families, retrieval latency and harmful transfers. |

Store the snapshot digest, cutoff, index and filter versions, source IDs, per-target exclusions and actual retrieved IDs in the manifest or its linked audit log. Rebuild any learned index after exclusion. Test with a known forbidden source. Abort on a leak. If the pool is insufficient, report unavailable. Never pool exact reuse and transfer.

### Cost and crossover report

Reserve an all-in budget for each arm, including grading and the locked final nomination. Meter CPU-hours, memory, wall time, storage, tokens, retries, retrieval and provider costs. Split shared fixed costs by a declared rule. Freeze prices and maximum spend before dispatch. Stop at the first exhausted limit. Missing pricing blocks paid use.

Run equal-compute and equal-spend comparisons separately. The table gives counts for one regime. A second regime needs its own estimate and approval. Plot verified quality and success rate against actual consumption for every arm. Show uncertainty and the first supported crossover, or state that none was observed. Use only locked outcomes on the held-out workload.

Use twelve arms for exploratory public comparisons. Its arms are defaults, Optuna, four generalists each run twice (cold and transfer), one fixed-model team and one mixed team with transfer. Report the same-model harness swap separately. Spending on either extension requires its own allocation.

## 17. From a wrapper to Horizon32

**Phase H / Full chip**

Scale through an observable OpenFrame reference before attempting the larger SoC. Require a separate evidence package at the block, wrapper and assembled-chip boundaries.

### H1. OpenFrame GCD8

Reproduce the sealed assembly, inspect GPIO routing, verify the powered top and compare extracted paths against the pinned reference. Capture external test access and IO constraints. Current quiet-neighbor extraction is a diagnostic. Its completion cannot qualify full-chip timing. [8]

### H2. Add a memory subsystem

Integrate a processor or controller, a qualified SRAM and JTAG MBIST. Require matching LEF, GDS, functional model, pin mapping, LVS views, power pins and corner-specific Liberty. Check macro orientation, pin access, PDN, obstruction handling, routing and the test path. A behavioral SRAM can support a functional experiment only.

### H3. Apply the private Horizon32 profile

Horizon32 is a private design. Its operating conditions are defined in the profile kept in its own repository and are not reproduced in this plan. Pilot reads that profile on the authorized host and freezes it in the campaign manifest.

| Requirement | Proposed frozen operating condition |
| --- | --- |
| Scope | Local-only integration of the private SoC and its on-chip SRAM. Validate firmware, peripheral traffic and memory contention before physical changes. |
| Clock | Take the target period, derate and uncertainty from the private profile unchanged. Record early and late policy explicitly. |
| Slew | Take the implementation data and clock slew targets from the private profile. Apply the library limit at signoff. List any allowed excess explicitly. |
| Boundaries | Check macro placement, power grid, IO and package mapping, external clocks, resets, CDC/RDC, test modes and any declared power states. |
| Privacy | Keep sources, the profile's values, reports, local learning and design-specific prompts on the authorized host. Use a local model or a scripted policy unless explicitly cleared. |

### H4. Export an auditable qualification bundle

Use §18's bundle at each boundary. Include input identities, selected lineage, changes, netlist, DEF, GDS, per-corner SPEF, effective SDC, proof scope, physical and test results and any waivers. Require L1 for all mandatory checks and L2 where an independent engine exists. External timing needs matching IO views and the actual extracted assembly. Qualify IR and electromigration separately where supported.

> **Exit test**
>
> A second authorized operator can verify and reconstruct the full local result. A redacted export proves only the disclosed record. Missing mandatory evidence keeps the corresponding release gate open.

## 18. Test, recover and control cost

**Delivery / Operating model**

Keep offline tests available without EDA tools or subscriptions. Schedule the physical and provider suites on authorized workers. Use the same evaluator and versioned evidence contract for release review.

### Test and release layers

| Layer | Tests and required evidence |
| --- | --- |
| Every pull request | Check schemas, policy subprocesses, score arithmetic, retries, quotas, replay, stale parents, snapshot isolation and evidence verification. |
| EDA integration | Run SKY130 gcd8, the distinct gcd8_power profile and IHP ihp_add8. Check cancellation, recovery, independent grading and schema reuse. |
| Extended regression | Rotate UART, QSPI and approved plugin cases. Recalibrate and regrade after platform changes. Reject cross-platform retrieval by default. |
| Provider qualification | Run synthetic profiles to check protocol, sampling and cost reconciliation before any authorized campaign. |
| Release audit | Rebuild the winner, verify its bundle and repeat L1 checks with L2 where available. Report tolerances, exclusions and unresolved disagreements. |

### Failure classification and recovery

| Failure | Controller action |
| --- | --- |
| Invalid action | Apply §14's common correction policy. Keep the original cause and cost. |
| Tool or infrastructure loss | Save diagnostics. Retry once for a confirmed transient failure. For an affected comparison, repeat the matched pair once with the same settings. Preserve both histories. |
| No eligible candidate | Keep the original baseline for the engineer. Report no new verified design and include the episode in the denominator. |
| Missing evidence | Mark incomplete. Identify the missing item and block promotion to trusted memory. |
| Exhausted resource | Stop dispatch, cancel remaining jobs, meter work already started and retain partial results. |

If infrastructure still prevents grading a pair, record the missing outcome, stop the affected comparison and investigate. Any change to a fixture, platform, policy, budget, split, proof scope or grader creates a new comparison version.

### Privacy and retention

Classify campaigns as public, restricted or local-only. Send only approved context to remote providers. Keep credentials outside run directories. Pin accepted designs and their reproducibility artifacts before clearing temporary files. Require deliberate export of reports. Treat even a digest or identifier as potentially identifying.

### Offline evidence bundle

Use the same versioned bundle for a single candidate, a Phase H package and a release audit. Verification must work on another machine without the Pilot database or local artifact store.

| Entry | Required contents |
| --- | --- |
| Manifest | Canonical frozen task, its digest, platform, split and budgets. Include the bundle version, export scope, inventory, ledger bounds and selected candidate ID. |
| Ledger | Ordered transitions, sequence numbers, predecessor digests, parent attempts, reservations, charges and the nomination. Include a contiguous interval and identify the selected lineage within it. |
| Verdict | Evaluator revision, L0/L1/L2 per check and overall, visible or final scope, gates, metric values, units, proof details and references to evidence. |
| Artifacts | Digest, length and role for every cited object. Include shareable files. Mark withheld objects and the reason explicitly. |

Use canonical JSON (RFC 8785) and SHA-256. Start with a defined genesis value of 32 zero bytes. For each event hash the previous 32-byte digest followed by the canonical event payload, including sequence, campaign and event IDs. Store the resulting digest alongside the event. Commit the new event and ledger head atomically. [11]

Retain the manifest digest, ledger head, event count and export inventory digest outside the mutable bundle in a separately controlled review record. For a segment, retain the starting predecessor and ending head with its bounds. A chain alone cannot detect a complete rewrite with a new head. Include the full campaign interval for claims about total cost, discarded attempts or winner selection.

### Verification contract

Run `pilot verify BUNDLE` against the independent review record when available. Validate versions, canonical identities, sequence, links, bounds, lineage, referenced evidence and all included file lengths and digests. Compare the inventory and head to the external record. Fail on a mismatch and name the first offending event, field or path.

Report integrity, anchor match and evidence completeness separately. Without an external record, report internal consistency only. A restricted export replaces private fields and artifacts with approved opaque references or digests. Bind it to the original through a separately recorded redaction manifest. A withheld object is unverified and cannot satisfy a full offline audit. Verification alone cannot establish that tools ran honestly.

> **Exit test**
>
> Verify a complete Phase A gcd8 export offline. Change an event or one artifact byte and require a named failure. Also test truncation, reordered events, a rewritten chain against the retained head, an unresolved reference and a correctly declared private omission.

## 19. Sequence the eight milestones

**Delivery / Work breakdown**

Implement the smallest complete experiment first. Preserve DFT and power intent as independently useful engineering projects. The gate controls investment in specialist orchestration, while each optional branch needs its own scope decision.

| Phase | Prerequisite | Reviewable deliverable |
| --- | --- | --- |
| A | Explicit owner approval | Contracts, two subprocess policies, ledger, worker recovery, calibration, L1 grading and offline verification. |
| B | A exit and approval | Qualified fixtures, optimization tracks, equivalence, workload pair, model controls and decision B. |
| C | B decision | Lab bridge, frozen snapshots, transfer and reuse experiments, decision C. |
| D | B and separate approval | SKY130 scan profiles, compression, MBIST and JTAG checks. |
| E | B and separate approval | Read-only fixtures first. The plugin requires an independent upstream decision. |
| F | D, required E capabilities and separate approval | Combined state and test matrix with failure regressions. |
| G | A-C for core roles | Crossed harness trials, role selection and a locked comparison. Include optional roles only when qualified. |
| H | Qualified profiles, independent views and private access approval | OpenFrame, memory integration and a local-only system report. |

### First review sequence after Phase A approval

1. Define the manifest, policy protocol, observation, proposal, result, verdict and export schemas. Publish valid and rejected examples.

2. Implement the transactional ledger, budgets, scripted and grid policies and conformance tests. Exercise retry and lease conflicts.

3. Connect the SiPath worker. Demonstrate the SKY130 loop, interruption, replay and architecture mismatch. Measure noise and activity in the right fixtures.

4. Repeat the physical loop on IHP. Present a clean-host verification report, fault tests, resource measurements and a revised estimate.

The earlier 20-36 engineer-week estimate predates these controls. Re-estimate after the offline demonstration and again after B. Quote compute separately. Pilot owns orchestration, comparisons and bundles. SiPath, SiFT and Lab retain their implementation, DFT and reusable evidence contracts.

### Decision after B, repeated after C

The project owner records a go/no-go or rescope decision with results, cost, coverage, noise, the qualified family count from §8 and unresolved defects. Use the four development fixtures, two matched seeds and the eight-promotion equal-spend tier. The two-promotion runs are diagnostic only.

For these preliminary decisions, freeze the gate, selection and tie rules, and seed roles before the post-B runs. Choose the generalist with the highest mean delivered log improvement across the four fixtures on one seed. Score that choice against its comparator on the other seed. Swap seeds, repeat and average the two scored differences for each fixture.

The generalist chosen on both seeds together may guide subsequent development only. Neither that choice nor the preliminary team assignments carry into the sealed comparison. Phase G repeats selection on disjoint validation families under §14 G3.

Freeze the preliminary mixed team before the first post-B full run using separate development cases for the core roles in §14. If those cases have not run, declare assignments in advance and label the comparison provisional.

| Decision question | Comparison | Evidence for expansion |
| --- | --- | --- |
| Does a learned policy help? | Generalist selected on the other seed versus a seeded Optuna control on shared physical knobs. | A repeatable gain above the declared tolerance under the rule below. |
| Do specialists help? | Mixed team versus that generalist, with the same harness and memory condition. | The same rule with no lower qualification rate or extra budget. |
| Does memory help? | Post-C transfer versus cold on matched generalists. Repeat the first two comparisons with matched access to transfer evidence. | Gains on new families. Exact reuse alone cannot justify a transfer claim. |

For each comparison require all four qualified fixtures and a matched, usable control. Require a higher mean delivered log improvement than the comparator by more than the gating tolerance from §4 on at least three of four fixtures, a positive equal-fixture mean difference and no lower overall qualification rate. Apply the more conservative matched tolerance. Check actual spend against the common cap. These are engineering decisions on development data, with no claim of statistical significance.

### What changes after the decision?

If both B comparisons pass, propose C and the wider budget sweep. If only the generalist passes, keep the simpler policy and limit follow-up to core roles. If neither passes, pause expansion and investigate the controls, cost and failure mix. A team-only win or insufficient evidence calls for a targeted repeat before expansion. The owner may limit C to a diagnostic run.

Repeat the gate after C. Expand the mixed team only if its advantage persists. If transfer fails, disable retrieval and revisit the primary protocol before any sealed run. Stop a campaign on systematic grader failure, contamination or unbounded cost. D, E and F may proceed for standalone engineering value with their separate approvals, regardless of the model result.

> **Approval boundary**
>
> No phase starts automatically. Approving this design, merging its documentation or accepting an issue resolution does not authorize Phase A, paid campaigns, access to private designs or work in another repository.

## 20. Decisions and technical sources

**Reference / Approval**

Version 0.2 specifies behavior and tests. It contains no implementation or measured Pilot results. The decisions below separate the scope of this review from future engineering work.

### Decisions requested

| Item | Decision and status |
| --- | --- |
| Repository | shalan/sipath-pilot exists under Apache-2.0. Review the public Markdown and companion PDF together. |
| Architecture | Proposed Python controller, versioned process protocol, isolated Pi or other policies, SiPath MCP, local evidence and a separately operated grader. |
| Phase A | Pending explicit owner approval. The proposed scope is the offline harness and local integration tests in §§4-5 and 18. |
| B, C and G | Review A evidence first. Approve experiments, endpoint access and budgets separately. Apply the gates in §19. |
| D | Separate approval for SKY130 SiFT integration and its fixture scope. |
| E | Separate approval for the read-only study. The plugin also requires an upstream decision. |
| F | Separate approval for combined DFT and power-state checks after prerequisites qualify. |
| H and private data | No private profile values are published. Authorize local work and any sanitized release independently. |

### How to review this revision

Start with the process and grading boundaries in §§2-5. Review the split and score before choosing a model in §§8 and 14-16. Check whether the cost ceilings and decision thresholds in §§16 and 19 are appropriate. The implementation must demonstrate the listed tests before making any claims about achieved performance.

> **Status**
>
> Phase A has not started. Proposed sample sizes, tolerances, operating rules and budgets are design choices for review. Any paid dispatch requires a separately approved cap.

### Ownership of the next decision

The project owner records approval, scope and any resource limits before implementation work begins. The first review after approval covers the policy protocol, calibration plan, grader boundaries and evidence format. Decisions on running models follow evidence from local EDA trials.

### Engineering references

These references pin the interfaces reviewed for v0.2. Recheck them when freezing the campaign. The dependency manifest must capture exact installed versions and tool image digests.

**[1] SiPath 5d7c2aa**

MCP tools, run scope, tuning, confirmation and verification status. [Agents](https://github.com/shalan/sipath/blob/5d7c2aa8ce5a036eebf5262ee31ac2356ca4a794/docs/agents.md) · [Tuning](https://github.com/shalan/sipath/blob/5d7c2aa8ce5a036eebf5262ee31ac2356ca4a794/docs/tuning.md) · [Signoff](https://github.com/shalan/sipath/blob/5d7c2aa8ce5a036eebf5262ee31ac2356ca4a794/docs/signoff.md)

**[2] SiPath implementation**

Constraint coverage, power domains and measured activity limits. [Constraints](https://github.com/shalan/sipath/blob/5d7c2aa8ce5a036eebf5262ee31ac2356ca4a794/docs/constraint-coverage.md) · [Power domains](https://github.com/shalan/sipath/blob/5d7c2aa8ce5a036eebf5262ee31ac2356ca4a794/docs/power-domains.md) · [Power plugin](https://github.com/shalan/sipath/blob/5d7c2aa8ce5a036eebf5262ee31ac2356ca4a794/plugins/power/README.md)

**[3] SiFT d07a45a**

Scan insertion, timing, ATPG, replay and single-port memory test. [Scan and JTAG](https://github.com/shalan/sift-dft/blob/d07a45a6a0dfdaf7dece17088e1d5961294c3417/docs/sift.md) · [MBIST](https://github.com/shalan/sift-dft/blob/d07a45a6a0dfdaf7dece17088e1d5961294c3417/docs/mbist.md)

**[4] SiPath Lab adc4c27**

Trusted records, transfer rules and the measured UART regression. [Contracts](https://github.com/shalan/sipath-lab/blob/adc4c272a0582c49afc9b28df17d3aaef139d8bf/docs/contracts.md) · [Transfer study](https://github.com/shalan/sipath-lab/blob/adc4c272a0582c49afc9b28df17d3aaef139d8bf/docs/transfer.md)

**[5] Pi b128625**

Agent loop, provider abstraction and compatibility options. [Agent Core](https://github.com/earendil-works/pi/blob/b1286258801cdb75e6e37b75948c72bc393a8514/packages/agent/README.md) · [Model API](https://github.com/earendil-works/pi/blob/b1286258801cdb75e6e37b75948c72bc393a8514/packages/ai/README.md)

**[6] IC-ATLAS 52a3e3c**

Digital tasks, scoring conditions, clock-gate mapping and attribution. [Designs](https://github.com/UniPat-AI/IC-ATLAS/blob/52a3e3cee4b299d294073cf09f48b10e34560f0b/tasks/spec2gds/digital/README.md) · [UART](https://github.com/UniPat-AI/IC-ATLAS/blob/52a3e3cee4b299d294073cf09f48b10e34560f0b/tasks/spec2gds/digital/uart/solution/selected_reference/flow/synth.tcl) · [Profile](https://github.com/UniPat-AI/IC-ATLAS/blob/52a3e3cee4b299d294073cf09f48b10e34560f0b/tasks/spec2gds/digital/gcd/tests/measure/backend_profile.json) · [Notices](https://github.com/UniPat-AI/IC-ATLAS/blob/52a3e3cee4b299d294073cf09f48b10e34560f0b/THIRD_PARTY_NOTICES.md)

**[7] OpenROAD UPF**

Supported commands and implementation limits to verify per release. [UPF reference](https://openroad.readthedocs.io/en/latest/main/openroad/upf/README.html)

**[8] OpenFrame on SiPath**

What the hierarchical and quiet-neighbor experiments can establish. [Timing](https://github.com/shalan/sipath/blob/5d7c2aa8ce5a036eebf5262ee31ac2356ca4a794/docs/hierarchical-timing.md) · [Coupling](https://github.com/shalan/sipath/blob/5d7c2aa8ce5a036eebf5262ee31ac2356ca4a794/docs/openframe-coupling.md)

**[9] Qualification fixtures and sampler**

Platform limits, activity steps, independent signoff and startup settings. [IHP](https://github.com/shalan/sipath/blob/5d7c2aa8ce5a036eebf5262ee31ac2356ca4a794/sipath/examples/ihp_add8.yaml) · [GCD8](https://github.com/shalan/sipath/blob/5d7c2aa8ce5a036eebf5262ee31ac2356ca4a794/sipath/examples/gcd8.yaml) · [Power](https://github.com/shalan/sipath/blob/5d7c2aa8ce5a036eebf5262ee31ac2356ca4a794/plugins/power/examples/gcd8_power.yaml) · [Checks](https://github.com/shalan/sipath/blob/5d7c2aa8ce5a036eebf5262ee31ac2356ca4a794/docs/independent-signoff.md) · [TPE](https://github.com/shalan/sipath/blob/5d7c2aa8ce5a036eebf5262ee31ac2356ca4a794/plugins/optuna/sipath_optuna/__init__.py#L19)

**[10] Experimental design**

Planning approximation for a paired difference and sampler feedback rules. [NIST sample size](https://www.itl.nist.gov/div898/handbook/prc/section2/prc222.htm) · [Optuna](https://optuna.readthedocs.io/en/stable/reference/samplers/generated/optuna.samplers.TPESampler.html)

**[11] Portable records**

Canonical JSON serialization and digest standard for evidence verification. [RFC 8785](https://www.rfc-editor.org/rfc/rfc8785) · [FIPS 180-4](https://csrc.nist.gov/pubs/fips/180-4/upd1/final)

### Ticket and acceptance index

The rows describe design decisions and the evidence still to collect. Only the planning requirements can be reviewed in this document. Implementation and experiments remain pending.

| Ticket | Plan sections | Review or acceptance evidence |
| --- | --- | --- |
| [#1](https://github.com/shalan/sipath-pilot/issues/1) | 8, 15, 16 | One paired contrast, a 5% target and at least 36 private families. Confirm power before the split. |
| [#2](https://github.com/shalan/sipath-pilot/issues/2) | 4, 5, 18 | Record calibrated tolerances, activity and run IDs. Reject changed architectures or thread counts. |
| [#3](https://github.com/shalan/sipath-pilot/issues/3) | 5, 15, 17 | Record the check levels. Reject a passing report from a weaker grading SDC. |
| [#4](https://github.com/shalan/sipath-pilot/issues/4) | 5, 7, 15 | Prove state edits and reject a visible-only win. Keep hidden feedback out of search. |
| [#5](https://github.com/shalan/sipath-pilot/issues/5) | 15 | Three positive costs, signed margin example and an explicit rule for complex timing. |
| [#6](https://github.com/shalan/sipath-pilot/issues/6) | 10, 16 | Audit exclusions and report exact reuse separately from independent transfer. |
| [#7](https://github.com/shalan/sipath-pilot/issues/7) | 12, 19, 20 | Owner decides after B and C. D, E and F are optional. The read-only study is independent of the plugin. |
| [#8](https://github.com/shalan/sipath-pilot/issues/8) | 16, 19 | Show budget curves and feedback opportunities, including the low-budget control. |
| [#9](https://github.com/shalan/sipath-pilot/issues/9) | 2-5, 14 | Two subprocess policies pass conformance. Compare one fixed model across harnesses. |
| [#10](https://github.com/shalan/sipath-pilot/issues/10) | 5, 14 | Publish error counts with denominators and both charged and adjusted diagnostics. |
| [#11](https://github.com/shalan/sipath-pilot/issues/11) | 4, 10-13, 18 | Run the IHP physical loop and test platform exclusion. Limit SiFT fixtures to SKY130. |
| [#12](https://github.com/shalan/sipath-pilot/issues/12) | 17, 18 | Verify a complete bundle offline, check the external head and distinguish partial evidence. |

> **Review status**
> Planning decisions are ready for review. Verification of a proposed test remains pending until its phase runs. Track implementation evidence on the corresponding issue.
