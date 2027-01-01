# SiPath Pilot

*Architecture and implementation plan | Review draft 0.1 | Awaiting approval*

## 1. Decision brief

**Repository** `shalan/sipath-pilot`

A separate, model-independent workbench for taking existing RTL to verified GDS and measuring which engineering decisions improve power, performance and area.

> **Decision requested**  
> Approve the architecture and the first offline milestone for shalan/sipath-pilot. Keep publication, paid experiments and private-design access separately controlled.

### The engineering question

Can a team of specialized models find better implementations than a single model or a conventional tuner under the same engineering constraints and compute limits? A second experiment isolates how much prior evidence helps.

### Eight phases, each with a testable outcome

| Phase | Deliverable | Evidence needed to advance |
| --- | --- | --- |
| A | Agent harness | Recover a real SiPath run and reproduce its verdict. |
| B | RTL and layout optimization | Compare verified candidates against a fixed baseline. |
| C | Retrieval and learning | Trace each recommendation to eligible evidence. |
| D | Design for test | Replay scan patterns and report test cost separately. |
| E | Power intent | Translate a defined UPF subset and reject missing semantics. |
| F | Combined verification | Check legal power states, test modes and transitions. |
| G | Model evaluation | Rank Claude, GPT, Kimi and Qwen by role and as teams. |
| H | Full-chip demonstration | Assemble a reproducible evidence package for review. |

### The first demonstration

Run SiPath's gcd8 on SKY130 with a scripted agent. Compare two legal placement settings, recover from a stopped MCP session and independently regrade the selected design. No paid model is needed. The first external workload will be IC-ATLAS gcd, a different design.

> **Proposed default**  
> One repository for orchestration, evaluation and learning. SiPath retains physical implementation and its signoff checks. Pilot records whether the evidence satisfies the campaign.

## 2. Who makes each decision

**Architecture / System boundary**

An engineer freezes the task before a run. Specialists suggest a change. The controller decides whether it can run. A separate evaluator decides whether it qualifies.

```mermaid
flowchart TB
  E["Engineer • task, gates, budget"] --> C["Pilot controller • ledger and policy"]
  C <-->|observations and proposals| P["Pi • specialist roles"]
  K["Frozen knowledge • Lab + Pilot"] --> P
  C -->|approved operation| S["Worker • SiPath MCP"]
  S --> T["EDA tools • SiFT • power"]
  T --> A["Artifacts • immutable run data"]
  A --> V["Independent grader"]
  E -.-> V
  V -->|verdict and measurements| C
  V --> R["Review • retained evidence"]
```

### What crosses each boundary

The model receives a bounded observation, permitted actions, remaining budget and cited evidence. It returns a typed proposal. A trusted worker materializes it in a fresh directory and keeps the original inputs immutable. The evaluator reads artifacts independently of the conversation.

> **Design rule**  
> Keep the control loop usable with a scripted policy, one model or a routed team. Swapping the policy must leave the tools, evidence requirements and scoring unchanged.

## 3. Repository and integrations

**Architecture / Components**

Keep the orchestrator in TypeScript alongside the Pi agent libraries. Run SiPath as a separate Python MCP process. Start with one workstation and isolated local jobs.

### Ownership and interfaces

| Component | Proposed responsibility and interface |
| --- | --- |
| Pilot controller | Own a durable state machine, resource reservations, policy checks, proposal validation, role dispatch and the stop decision. |
| Pi adapter | Use Pi Agent Core and pi-ai for model/tool turns. Wrap the same JSON contracts behind provider adapters. Support a scripted provider and recorded replies first. [5] |
| SiPath | Use the stdio MCP server for runs, attempts, heatmaps, ECOs and tuning. Keep the existing step registry and toolchain. [1] |
| SiPath Lab | Exchange sipath.experiments/v1 and sipath.profile/v1 with Lab. Import sipath.proposals/v1 via the optional offline adapter. [4] |
| SiFT and power | Run installed plugins through validated profiles. Read final evidence in the worker. Propose upstream APIs for confirmed gaps. [2, 3] |
| Independent grader | In a separate process, resolve the immutable task, read primary outputs and recompute eligibility, scores and comparisons. |

### Proposed repository layout

```text
apps/cli/             plan, run, inspect, resume, replay, grade, compare
packages/controller/  scheduler, budgets, state, policy, campaign ledger
packages/agents/      Pi bridge, provider adapters and role definitions
packages/sipath/      MCP client, capability discovery, run recovery
packages/knowledge/   Lab bridge, evidence index, retrieval, snapshots
packages/eval/        task loaders, checks, metrics and paired reports
schemas/              versioned JSON Schema and compatibility fixtures
benchmarks/           manifests, split registry, workload checksums
tests/                replay, fault injection and integration fixtures
docs/                 architecture decisions, operator guides, results
```

### Storage and portability

Use a pinned Node LTS release, a lockfile and SQLite transactions. Keep large RTL snapshots, reports, ODB, SPEF and GDS in a local digest-addressed store outside Git. Store identifiers and links in SQLite. Put Python-only grading utilities in a pinned worker image. Add a remote scheduler only after local recovery tests pass.

## 4. Run, interrupt and recover

**Phase A / Harness**

Build the trusted loop before enabling optimization. The first two policies use recorded replies and a deterministic planner so the same decisions can be tested offline.

### A1. Freeze the campaign

Resolve design sources, top, interface, clocks, resets, workload, permissions, tool images, PDK and library hashes, corner list, verification profile and budgets. Compute the manifest identity before dispatch. Refuse a changed identity on resume. A changed task creates a new campaign.

### A2. Implement the state machine

```text
planned -> preflight -> baseline -> observe -> propose -> validate
                                      ^                     |
                                      |                     v
                           continue or stop <- grade <- execute
```

Persist each transition before external work. A proposal has one parent attempt and an idempotency key. Reserve credits and a workspace lease atomically. Serialize writes per run. Parallelize independent forks only. Reject a patch based on an obsolete parent and charge its model usage.

### A3. Drive SiPath over MCP [1]

| Activity | Existing interface and Pilot behavior |
| --- | --- |
| Inspect | Discover supported tools and schemas. Use list_designs, describe_step, list_attempts, get_outputs and query_heatmap. |
| Run | Use open_run, run_step, fork_run and run_eco with validated arguments. Track the actual selected attempt at each step. |
| Explore | Use adapt_step or start_tuning. Page through tuning_results. Record the verification scope, omissions and trial identities. |
| Recover | Poll job_status, cancel_job on deadline and close_run when idle. After restart, reconcile the workdir, graph and tuning.json. Session job IDs expire. |
| Refine | Send evidence through diagnose_tuning and propose_refinement. Preserve SiPath's explicit human acceptance step. |

### A4. Reconcile uncertain execution

After a crash, reattach to a known job or reopen the verified run directory. Quarantine ambiguous work until the lease, process and files agree. Never launch a duplicate job just because its reply was lost. Distinguish replay of saved events from an independent rerun of EDA tools.

> **Exit test**  
> A scripted gcd8 run produces GDS and a verification record. Interrupt a second run, recover without double spending, regrade saved artifacts and reject a deliberately incomplete winner.

## 5. A proposal that can be checked

**Architecture / Agent contracts**

Give each specialist only the observations and actions required for its role. The controller owns the campaign even when an LLM proposes the next specialist.

### Versioned records

| Record | Required fields in addition to schema version and campaign ID |
| --- | --- |
| Task | Source identity, interface and latency contract, immutable SDC, modes, workloads, allowed edit paths, gates, quotas, split and privacy class. |
| Observation | Parent graph and attempt, measured values with units, stage and corner, report references, missing evidence and remaining resources. |
| Proposal | Parent, role, bounded operation, evidence references, predicted effect, stop condition and requested budget. Store a concise engineering rationale. |
| Result | Exit class, artifact digests, check scope, measured deltas, resource usage, provider revision, prompt template ID and retry lineage. |
| Verdict | Independent check list, required and omitted evidence, eligibility, score components, evaluator version and source result IDs. |

### Example of a physical design proposal

```json
{
  "schema": "pilot.proposal/v1",
  "role": "placement",
  "campaign": "demo-01",
  "parent": "place.0",
  "action": {"kind": "variant", "knob": "place.density", "value": 0.55},
  "evidence": ["obs-07/rudy/peak", "obs-07/sta/setup"],
  "hypothesis": "More whitespace may ease congestion near the bus.",
  "stop_if": "no_route_improvement",
  "max_trials": 1
}
```

The controller resolves IDs to immutable inputs, checks the knob bounds and forks from the last reusable predecessor. The evaluator measures the predicted effect. A free-text hypothesis never authorizes an action.

### Operating limits

Expose typed reads and proposals. Exclude arbitrary Tcl, shell access, direct edits to graders and unrestricted filesystem tools. Accept RTL diffs only against declared source files. Isolate compilation and simulation from credentials and the network. Keep report text as data. Deny changes to budgets, test vectors, exceptions and signoff gates.

> **Failure test**  
> Replay malformed JSON, a stale parent, a disallowed path, a weaker timing constraint and two identical requests. Each must have a deterministic outcome in the ledger.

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
| Candidate selected | Send the netlist, graph identity and reports to the grader. Update the incumbent only on a verified gain above the declared noise tolerance. |
| Diminishing returns | Stop when the goal is reached, a hard cap is hit, or a preset number of trials produce no measurable improvement. Return the best verified result and unresolved risks. |

### Worked example with a gated UART

1. The planner observes that the baseline passes timing but consumes too much energy during idle traffic. It delegates analysis of the activity report and the gated-clock paths.

2. The RTL specialist proposes a local register-enable change. The DFT specialist identifies which test override must remain effective. The verification specialist requests a reset and wake-up trace.

3. The controller checks that the patch preserves pins, SDC and test access. It runs the reference comparison before spending a placement slot. A mismatch returns a counterexample to the RTL role.

4. The physical specialist compares the legal patch with a placement-only change. The evaluator replays the same UART work, grades timing and scan, and records energy per byte including idle time.

5. If a lower-energy candidate loses scan controllability, it is ineligible. Its failure becomes a diagnostic case after review. The verified incumbent stays available.

> **Observability**  
> For every turn, log the specialist, model, task, source evidence, action, result, budget delta and handoff reason. Reconstruct decisions from these records and the frozen policy.

## 7. Optimize RTL and physical design

**Phase B / Implementation**

Use separate tracks so we can attribute each improvement. Run every arm against the same workload, graded timing constraints, process corners and technology.

### B1. Establish three tracks

| Track | Editable inputs | Fixed checks |
| --- | --- | --- |
| Physical | Synthesis and layout settings. Freeze source RTL. | RTL-to-netlist checks, common physical flow and workload. |
| RTL | Cycle-preserving source edits. Freeze the implementation recipe. | Compare original and edited RTL before comparing edited RTL to the netlist. |
| Joint | Both classes of edits. Record a single intervention or an explicit interaction trial. | Repeat both checks. Rebuild after an RTL change and account for the full cost. |

### B2. Give each specialist a measurable job

The RTL specialist proposes local mux, datapath, enable or resource-sharing changes. Verify reset, signedness, width, latency and handshake behavior against the original. Use simulation plus a declared formal equivalence scope. A proof timeout is inconclusive. Protocol-preserving changes that alter latency need a later, separate workload contract.

The synthesis specialist explores mapping and buffering. The constraints specialist audits clock coverage, exceptions and unconstrained endpoints. Floorplan, placement, CTS and routing specialists read heatmaps and extracted paths. Timing and power specialists select repairs using corner-specific evidence. Keep implementation margins separate from grading SDC. [1, 2]

### B3. Spend physical runs selectively

Screen candidates at synthesis and placement. Promote promising ones through CTS, routing, extraction and signoff. Record pruning decisions. Reuse a checkpoint only if every upstream input affecting it matches. Require fresh final measurements for ranked candidates. Compare native defaults, a fixed grid and seeded Optuna on identical knob spaces where applicable.

### B4. Measure work, area and energy

Use a fixed number of completed transactions, reset window and input traces. Integrate power over that window and divide by completed work. Record leakage, activity coverage and corner. Reject incomplete activity. For a fixed die, report cell area separately. Keep vectorless estimates out of workload-energy rankings. [2]

> **Exit test**  
> Reproduce the baseline, reject a one-cycle RTL error, demonstrate a verified legal edit and a physical variant, and generate a Pareto report even when the baseline wins.

## 8. Start with existing RTL

**Benchmarks / IC-ATLAS**

Use the 24 digital SKY130 tasks as a candidate pool. Pilot's question is how well a model implements a given design. IC-ATLAS's original digital task begins with a specification. Record the two evaluations separately. [6]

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

### Prevent leakage

Use these four for development only. Before any model tuning, group remaining tasks by source IP, family and near-duplicate RTL. Assign other whole groups to training, validation or a sealed test set. Keep all derivatives in their parent's group. The final report lists exclusions and potential public pretraining exposure. Use fresh private perturbations as an additional check.

> **Entry rule**  
> A task joins a comparison only after its inputs, baseline, clock interpretation, verifier and workload are independently reproduced. Publish the rejected-task count and reasons.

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
  S --> B["Filter • privacy, split, tool and context"]
  B --> R["Rank • cite • include contrary results"]
  R --> Q["Propose and remeasure"]
  Q --> U["Quarantine new evidence for review"]
```

### C1. Separate three kinds of knowledge

Index pinned manuals and supported tool schemas as reference material. Keep measured trials and diagnoses as separate records. A derived lesson points back to its trial, baseline, effect size and verification scope. An LLM can summarize the difference. Only the evaluator supplies measured values.

> **Lab boundary**  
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

First filter by access, split, freshness and compatible technology, constraints and mode. For exact matches use the full identity. For cross-design suggestions require an explicit transfer policy. Ask Lab for candidate settings and failure history. Its proposals carry parameters and provenance. Evaluate them under the target policy.

Start with SQLite structured filters and FTS5 text retrieval. Return at most three distinct relevant cases, including a counterexample when available. Add local embeddings and reranking only if a held-out comparison improves retrieval or verified outcomes at acceptable cost. If evidence is sparse, return no recommendation.

### C4. Control what memory can learn

Save one observation per measured graph. Index failed technical attempts for diagnosis and keep budget stops separate. Recheck evidence after tool or library changes. Keep within-run scratch memory separate from the reviewed history. Freeze the eligible training index before either arm runs. Exclude target families from transfer tests. Quarantine evaluation writes. Holdout results stay out of learning for that benchmark version.

> **Exit test**  
> Reproduce the Lab counterexample, suppress its failed transfer for that target, exclude stale and held-out evidence, explain every retrieved citation and report paired cold versus seeded results. A null gain is a valid finding.

## 11. Optimize testability with SiFT

**Phase D / Design for test**

Decide the test architecture before placement. Measure its impact again after routing. Use SiFT's existing scan, ATPG, compression, replay and MBIST capabilities as the starting point. [3]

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
> Detect a blocked shift clock, a broken chain and a stuck SRAM bit. Show intact functional behavior after insertion. Reject missing replay data even when ATPG generation succeeded.

## 12. Introduce a bounded UPF path

**Phase E / Low power**

SiPath already declares supply ownership and checks crossings. Its documentation identifies gaps in UPF import, power switches and control sequencing. The new work needs a defined capability matrix and an explicit implementation owner. [2, 7]

### E1. Split the responsibilities

Pilot's low-power specialist proposes a partition, evaluates energy and checks the state contract. A proposed optional sipath-upf plugin in the SiPath ecosystem would parse power intent and bind it to the implementation. Submit the plugin design upstream separately. Pilot can test a read-only adapter and fixtures while that decision is pending.

### E2. Implement in increments

| Increment | Supported behavior and stopping conditions |
| --- | --- |
| Intent model | Define a versioned domain tree, element ownership, supplies, connections, voltage, legal states and crossing policies. Normalize YAML and supported UPF into one typed representation. |
| Static subset | Parse a documented subset of create_power_domain, supply ports, nets, connections and isolation declarations. Reject dynamic Tcl, unresolved hierarchy, unsupported flags and ambiguous ownership with line diagnostics. |
| Crossing checks | Compare resolved instances, rails, clamp sense, voltage direction and cell supplies after synthesis and layout. Invoke native SiPath checks and add explicit checks for missing semantics. |
| State behavior | Model power loss, isolation, save, restore and wake-up with assertions and power-aware simulation where supported. Track unsupported constructs by name. |
| Physical extension | Qualify isolation cells, level shifters, retention elements and switches individually. Require matching functional and physical views, Liberty, control connectivity, PDN evidence and signoff. |

### E3. Verify the simplest case first

Use SiPath's two_rail timer as the YAML reference. Both rails are 1.8 V. Preserve its connectivity and always-on structure in a supported UPF equivalent. Add a separate return path to exercise isolation. A second fixture must have genuinely different voltage requirements before a level-shifter claim is valid.

### E4. Qualify the experiment

Report active energy, idle leakage, wake cost and time under a fixed duty cycle. Distinguish intent-only, simulated and physically qualified results. The initial scope excludes general IEEE 1801 compatibility and DVFS. OpenROAD command support alone cannot establish physical qualification. [7]

> **Exit test**  
> Show matching canonical intent and connectivity for equivalent inputs. Detect an omitted isolation rule, swapped supply and unsupported command. List any missing physical views explicitly.

## 13. Check test and power together

**Phase F / Cross-domain verification**

A scan chain can work while all supplies are on and become unreachable when a domain shuts down. Prove that every required test path is legal for the state in which it is used.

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
> Every planted defect must trigger its expected check. A clean simulated fixture passes its declared scope. Physical claims remain blocked until the required views and extracted evidence exist.

## 14. Learn which model suits each role

**Phase G / Model evaluation**

Compare Claude, GPT, Kimi and Qwen with identical inputs, tools, grader and total budgets. Record the model, endpoint, sampling settings, prompt and token usage. Choose role assignments on validation designs.

### G1. Qualify each provider

Use Pi Agent Core behind a small adapter. Test structured actions, tool-call IDs, cancellation, output limits, retries, cost accounting and context truncation for every endpoint. For Kimi and Qwen, qualify the chosen vendor or compatible serving endpoint with the same fixtures. Record quantization and serving details for local models. [5]

### G2. Score each specialist separately

| Role under test | Fixed input | Outcome measured by the grader |
| --- | --- | --- |
| Planner | Frozen budget, task and candidate evidence | Feasible result found per unit of budget. |
| RTL and verification | Same source, failing trace or edit opportunity | Proven fixes, rejected invalid edits and verified PPA. |
| Synthesis and SDC | Mapping options and constraint-coverage report | Correct diagnosis and gain at unchanged timing scope. |
| Floorplan and routing | Same checkpoint, congestion and timing maps | Routed quality, closure rate and compute consumed. |
| Timing and power | Same paths, activity and corner data | Closure with bounded area and measured energy. |
| DFT | Scan or memory-test defects | Detect and repair defects while preserving coverage. |
| Power intent | Domain, isolation and wake cases | Correct ownership, crossing checks and transition behavior. |
| Knowledge curator | Same source and contrary evidence | Citation correctness, omitted conditions and useful abstention. |

### G3. Route by validation results

Start with a static table of role winners, subject to cost and reliability limits. For unsupported tasks route to a predeclared generalist or abstain. Resolve conflicting proposals by separate measured forks if budget allows. No model votes a design into signoff.

### G4. Compare against simpler teams

Compare a generalist, one model in multiple roles and a mixed team. Swap one role at a time. Freeze prompts and routing before testing. Charge every handoff and retry to one team budget.

> **Exit test**  
> Produce a per-role table with uncertainty, a frozen routing policy and an end-to-end comparison. If results are tied, prefer the simpler, cheaper policy and record the uncertainty.

## 15. Rank complete implementations

**Evaluation / Scoring**

Decide eligibility before comparing numerical results. Keep the native IC-ATLAS compatibility report separate. Never convert incomplete verification into a small score penalty.

### 1. Test eligibility

Require a qualified baseline and the original interface and functionality. Check the declared scope of equivalence, timing coverage, extracted setup and hold, electrical limits, annotation, DRC, LVS, antenna, density, power connectivity and required plugin results. Verify that evidence matches the candidate. Any missing required check makes the result ineligible.

### 2. Normalize positive measurements

Define one performance cost per task. Use time per completed workload or inverse throughput. For fixed clocks and fixed cycle counts, report timing margin separately and omit a constant performance term. Use die area for an adjustable footprint or mapped cell area for a fixed footprint, named in advance.

```text
log_gain = sum(weight[j] * ln(baseline[j] / candidate[j]))
gain     = exp(log_gain)       for positive costs, weights sum to 1
```

Default to equal weights across the predeclared energy, performance cost and area terms. A gain above one is better. Invalid or missing required data blocks that score. Keep signed WNS, TNS and zero counts out of ratios. Also show raw values, Pareto alternatives and differences within measured tool noise.

### 3. Rank without hiding failures

| Order | Primary readout |
| --- | --- |
| Reliability | Fraction of assigned episodes delivering an eligible candidate within budget. A common fallback baseline is never credited as a new result. |
| Quality | Mean paired log gain on jointly qualified episodes. Show sample size and per-family results. With too little overlap, report insufficient evidence. |
| Efficiency | Time and CPU-hours to first pass or improvement, cost per verified improvement and quality over consumed budget. Record all timeouts. |

### 4. Quantify uncertainty

Block on fixture, policy and seed. Randomize execution order on matched workers. Average repeats within each design, then weight families equally. Bootstrap by independent family for 95% intervals when enough families exist. Mark small samples exploratory. Publish ties, raw pair counts, sensitivity to failures and the predeclared minimum meaningful improvement.

> **Check the grader**  
> Feed it invalid timing, omitted LVS, stale evidence, a missing metric and a high-scoring functional failure. Verify that none can outrank a qualified implementation.

## 16. Scale only after calibration

**Evaluation / Experimental budget**

Run small, paired comparisons before a full tournament. These proposed limits size the experiment. A cost estimate and spending approval would follow calibration of the local tools.

### Campaign ladder

| Stage | Experiment design | Scale |
| --- | --- | --- |
| Offline smoke | Scripted and replayed decisions on SiPath gcd8. One baseline, two candidates and recovery testing. | Zero model calls. |
| Calibration | One model per family on four development fixtures, two repeats, fixed single-agent prompt, memory off. | 4 x 4 x 2 = 32 episodes. |
| Retrieval ablation | Repeat the same 32 matched episodes with a frozen memory snapshot. Measure benefit, latency and harmful transfers. | 32 additional episodes. |
| Role trials | Eight role groups, four models and six matched cases per group. Start with saved checkpoints. | 192 role cases, separate from full runs. |
| Sealed comparison | Defaults, Optuna, all four generalists with memory off and on, then one fixed-model and one mixed specialist team with memory. | 12 arms per physical task and seed. |

### Control the variables

For calibration, cap each episode at six candidate proposals, two full physical evaluations and 24 model turns across all roles. Define a full evaluation as a candidate promoted beyond the screening boundary. Count nested tuner trials against the same quota. Common baselines and independent confirmation runs are separately metered. An episode stops at the first exhausted limit.

Allow up to 128 promoted evaluations for calibration and retrieval combined. Disable Lab seeds and case retrieval in memory-off arms. Use three repeats per arm on held-out tasks after checking statistical power on validation data. Limit Optuna comparisons to shared physical knobs. Rank RTL and joint studies separately.

### Bound real cost

Measure cold and warm CPU time, memory and disk locally. Estimate model costs from token caps and approved prices. Price the planned matrix from those measurements. Set absolute CPU-hour, elapsed-time, storage and currency caps before dispatch. Separate equal-compute and equal-spend comparisons. Count retries, model calls and retrieval overhead. A missing price or unapproved spend cap blocks paid dispatch.

> **Stop rule**  
> Abort a campaign on a broken grader or systematic environment drift. Keep the ledger. Rerun paired infrastructure failures under a fixed retry rule, and retain model mistakes in the score.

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

### H4. Produce a reproducible review package

Include input identities, accepted changes, selected graph lineage, final netlist, DEF, GDS, per-corner SPEF, effective SDC, RTL checks, physical checks, test results and missing or waived items. Require consistent IO models and the real extracted assembly before claiming external timing. Qualify IR and electromigration separately where supported.

> **Exit test**  
> A second operator can reconstruct the result from pinned inputs. Publish only an approved, sanitized summary. Missing mandatory evidence keeps the corresponding release gate open.

## 18. Test, recover and control cost

**Delivery / Operating model**

Run offline tests on every change. Schedule expensive physical and model experiments explicitly. A contributor should be able to work on the harness without an EDA installation or a model subscription.

### Test and release layers

| Layer | Proposed tests and release evidence |
| --- | --- |
| Every pull request | Type checks, JSON schema compatibility, deterministic MCP fixtures, scoring arithmetic, quota races, stale evidence, role permissions and retrieval exclusions. |
| EDA integration | Pinned SKY130 worker. Exercise gcd8, cancellation, crash recovery, a parameter fork and final evidence checks. Compare cold versus resumed outcomes. |
| Extended regression | Rotate UART, QSPI, SiFT, power intent and physical mutations. Regrade reference fixtures after changing a plugin, PDK or evaluator. |
| Provider canary | Run one small synthetic task per configured endpoint before any campaign. Verify action conformance, usage reconciliation and stop conditions. |
| Release audit | Re-run the winner independently. Compare against predeclared numerical tolerances. Publish manifest, score definitions, exclusions, uncertainty and reproduction steps. |

### Failure classification and recovery

| Failure | Controller action |
| --- | --- |
| Invalid action | Give a bounded correction opportunity within the original turn allowance. Keep the error and its cost. |
| Tool crash | Save diagnostics. Retry once only for a known transient failure. Quarantine repeat failures with the same identity. |
| No feasible candidate | Retain the original baseline for the engineer, report no improvement and preserve the rejected trials. |
| Missing evidence | Mark the result incomplete, state what is missing and prevent promotion to trusted memory. |
| Budget exhaustion | Stop scheduling, cancel remaining jobs, retain partial results and account for work already started. |

### Privacy and retention

Classify each campaign as public fixture, restricted or local-only. Allow remote providers only the explicitly approved context. Keep credentials outside the run directory. Log structured decisions and concise evidence references. Pin accepted designs and reproducibility artifacts before clearing temporary files. Require deliberate export of reports.

> **Release rule**  
> A fixture, toolchain, scope, budget, split or grader change creates a new comparison version. Keep old results available under the exact rules that produced them.

## 19. Sequence the eight milestones

**Delivery / Work breakdown**

Plan small, independently reviewable changes. All work below is proposed. No issue numbers are reserved. Estimates are rough engineering effort for an initial working version, before compute time or external dependencies.

| Phase | Prerequisite | Proposed review units | Engineer-weeks |
| --- | --- | --- | --- |
| A | Approval | Schemas and ledger, scripted runner, MCP recovery, grader. | 2-3 |
| B | A | Fixtures, physical tuner, RTL validator, joint trials and PPA report. | 3-5 |
| C | A, B evidence | Lab bridge, evidence model, filtered retrieval, frozen replay. | 2-3 |
| D | B | SiFT profiles, scan trade-offs, MBIST and JTAG fixtures. | 2-4 |
| E | B | Intent model, subset reader, equivalence fixtures, state checks. | 3-6 |
| F | D and E | Mode matrix, control assertions, combined fault regressions. | 2-4 |
| G | A to C, D to F for specialized tasks | Provider tests, paired runner, role scoring, routing and sealed comparison. | 3-5 |
| H | B to G and qualified views | OpenFrame evidence, SRAM subsystem, private Horizon32 report. | 3-6 |

### Critical path and ownership

Begin provider conformance and grader design in A. Run the first model comparisons after B, then repeat with C. Develop D and E independently after B. Their shared dependency is a declared test and power contract for F. Freeze the role router in G before H. The rough total is 20-36 engineer-weeks. Re-estimate after the A and B demonstrations.

Pilot owns adapters, experiments and evaluation. Propose implementation and optional UPF changes in SiPath. SiFT owns new DFT algorithms. Lab owns reusable tuning evidence contracts. Propose upstream changes only when a failing integration test demonstrates the need. Complete UPF implementation, foundry views and production signoff are outside this estimate.

### First review sequence

1. Define the task, proposal, observation and verdict schemas, CLI skeleton and replay fixtures.

2. Implement the transactional ledger, scripted policy and deterministic budget tests.

3. Add the stdio MCP worker, discovery, cancellation, restart and artifact inventory.

4. Demonstrate the gcd8 baseline and two candidates. Deliver an independent grade and a short cost report.

> **Checkpoint**  
> Review Phase A results before commissioning the external benchmark campaigns. A working single-agent baseline is the reference for every later claim.

## 20. Decisions and technical sources

**Reference / Approval**

These upstream snapshots define the interfaces reviewed for this proposal. Pin exact dependencies and container digests in the first implementation manifest. Revalidate them on every supported upgrade.

### Decisions requested

| Item | Recommended decision |
| --- | --- |
| Repository | Use shalan/sipath-pilot, with Apache-2.0 for original code. It currently holds only this plan. Add implementation code after approval. Public release should contain only approved source, fixtures and documentation. |
| Architecture | TypeScript controller, Pi model adapter, SiPath MCP, isolated Python tools, SQLite and an independent evidence grader. |
| Scope | Approve the eight phases as a roadmap. Authorize only the offline Phase A implementation initially. Keep the four model families unranked until measured. |
| Data and spend | Authorize no paid usage by default. Keep Horizon32 local. Decide publication and provider budgets explicitly before those activities. |

### Engineering references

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

> **Status**  
> This document is a planning artifact. The repository exists and holds only this plan. No implementation code, ticket, paid experiment or upstream change has been created as part of the proposal.
