# Contracts

This is the reference for the records SiPath Pilot components exchange. The schemas in [`schemas/v1`](../schemas/v1) are normative; this page explains them and records the decisions behind them. Section numbers refer to the [plan](../sipath-pilot-plan.md).

## Records

Every record is a JSON object whose `schema` member names its contract.

| Contract | Written by | Purpose | Plan |
| --- | --- | --- | --- |
| `pilot.campaign/v1` | Engineer, frozen by the controller | The campaign manifest. Embeds the task, the platform and the declared execution environment. | §4 A1 |
| `pilot.task/v1` | Engineer | The engineering task: source, constraints, workloads, checks, allowed edits, budgets. | §5 |
| `pilot.platform/v1` | Engineer | Target platform identity: PDK, libraries, corners, rule decks, units, knobs and bounds. | §4 A1 |
| `pilot.execution/v1` | Engineer (declared), worker (effective) | Execution environment identity: architecture, emulation, threads, images. | §4 A1 |
| `pilot.hello/v1` | Controller | Opens a policy session and offers protocol versions. | §5 |
| `pilot.ready/v1` | Policy | Selects a protocol version. | §5 |
| `pilot.observation/v1` | Controller | The visible evidence and legal actions for one request. | §5 |
| `pilot.proposal/v1` | Policy | A trial, a scoped read, a stop or an abstention. | §5 |
| `pilot.correction/v1` | Controller | The only feedback for a rejected reply. | §5, §14 G1 |
| `pilot.close/v1` | Controller | Ends a policy session. | §5 |
| `pilot.result/v1` | Controller | One attempt: outcome, rejection class, artifacts, costs. | §5, §14 G4 |
| `pilot.verdict/v1` | Grader | A grade, with the independence level of every check. | §5, §15 |
| `pilot.ledger-event/v1` | Controller | One transition in the hash-chained ledger. | §18 |
| `pilot.bundle/v1` | Exporter | Index of an offline evidence bundle. | §18 |
| `pilot.review-record/v1` | Reviewer | The anchor kept outside a bundle. | §18 |
| `pilot.redaction/v1` | Exporter | Binds a restricted export to its original. | §18 |
| `pilot.job-report/v1` | Worker | What a job that ran to its end produced: checks, measurements, artifacts. | §4 A3 |
| `pilot.calibration/v1` | `pilot calibrate` | The measured noise floor of a fixture, which a task cites by digest. | §4 A5 |

## Validation

A record passes three stages in order. A later stage runs only if the earlier ones pass.

1. **Parse.** The text must be one unambiguous JSON value. Duplicate keys, `NaN` and `Infinity`, numbers beyond ±(2^53 − 1), nesting deeper than 64 levels, unpaired surrogates and invalid UTF-8 are refused.
2. **Schema.** The record must conform to the JSON Schema (Draft 2020-12) for its contract. Unknown contracts and unknown members are refused.
3. **Semantic.** Rules across members that a schema cannot express, listed under each contract below.

Each problem is reported as a stage, a code, a JSON Pointer and a message. Messages name fields and rules and never repeat a value from the record, so a report about a private campaign can be logged.

Validation returns problems; it does not raise. That holds for text of any content within the size limit and for a record built in memory, including one that holds `NaN`, an oversized integer or a value that is not a JSON type.

### One rule for numbers

A number is finite and at most 2^53 − 1 in magnitude, however it is spelled: `9007199254740992`, `9007199254740992.0` and `1e16` are all refused with `format.integer_out_of_range`. Above that bound a double cannot tell neighbouring integers apart, and the canonical form of such a value is an integer literal that could not be read back.

The rule is applied in three places, and they agree:

| Path | Function |
| --- | --- |
| Text | `strict_loads` |
| A record built in memory | `check_value`, which `check_record` runs first |
| Serialization | `canonical_bytes` |

So a value one of them accepts is accepted by all three, its canonical form parses back to the same value, and an accepted record always has a digest. An integer written with a fraction or an exponent (`2.0`, `2e0`) is the integer `2` everywhere: to the schema, to the hash and to code that reads a sequence number.

### What standalone validation cannot show

`pilot validate` and `check_record` see one record. They show that a record is consistent with itself. They cannot show that it is consistent with another record:

| Question | Needs | Answered by |
| --- | --- | --- |
| Does this verdict cover the checks its campaign requires? | The frozen manifest | `qualify_verdict`, `pilot qualify` |
| Does this bundle list everything its verdict cites? | The verdict | `bundle_gaps` |
| Does this redaction record fit the two bundles it names? | Both bundle indexes | `redaction_mismatch` |
| Does this bundle match what the reviewer recorded? | The review record | `anchor_mismatch` |
| Do the cited objects exist and hash to their digests? | The bundle | `pilot verify` |

A record that passes standalone validation is well formed. It is not thereby evidence of anything.

## Identity and digests

A digest is written `sha256:` followed by 64 lower-case hex digits.

A record's digest is the SHA-256 of its canonical form under [RFC 8785](https://www.rfc-editor.org/rfc/rfc8785). Member order, whitespace and number spelling therefore do not change it: `1`, `1.0` and `1e0` are the same value. The implementation is the `rfc8785` package, pinned by the RFC's own vectors in `tests/test_canonical.py`.

The digest of the frozen campaign manifest identifies the campaign. Every ledger event, every verdict and the session's `hello` message carry it.

## Versioning

- A contract name ends in its major version, such as `/v1`. A reader refuses a name it does not know.
- Any change that a strict reader could notice is a new major version: a new member, a new enum value or a tighter rule. There are no minor versions, because unknown members are refused.
- The policy wire protocol has its own version, `pilot.policy/v1`. The controller offers versions in `hello`; the policy picks one in `ready`.
- **The v1 contracts are provisional through Phase B.** PRs A2 to A4 amended them without a version change, and Phase B does so again for the records it adds. They are frozen at Phase B's report at the earliest ([contract status](phase-a-acceptance.md#contract-status)).

### Revisions while v1 is provisional

A contract name carries only the major version, so two records named `pilot.result/v1` may have been written under different schemas while v1 is still changing. The schema set therefore has a revision number.

- [`schemas/v1/revision.json`](../schemas/v1/revision.json) records the current revision and a history. Each entry has a number, a one-line summary and the digest of the schema set at that revision.
- The digest covers every `*.schema.json` file of the version, the shared definitions included.
- `pilot schemas --revision` prints the revision and the digest, and exits 1 if the schemas no longer match the last history entry. A test does the same, so a schema cannot change without a new entry.
- A persisted record states what it was written under in a `contracts` member: `{"revision": N, "digest": "sha256:..."}`. The bundle index carries it, and so does the first event of a ledger. The controller refuses to continue a ledger that was written under another revision.

To amend a schema: edit it, add a history entry, and copy the digest `pilot schemas --revision` prints into the entry.

| Revision | Change |
| --- | --- |
| 1 | First review draft (PR A1 as first submitted). |
| 2 | Changes from the independent review of PR A1. They are marked "revision 2" below. |
| 3 | Amendments made in PR A2, listed below. |
| 4 | Changes from the independent review of PR A2, listed below. |
| 5 | Changes from the retest of PR A1 and PR A2 after their merge, listed below. |
| 6 | Two contracts added in PR A3, listed below. No existing contract changed. |
| 7 | The two events after a nomination, defined in PR A4, listed below. |

### Revision 3: amendments made in PR A2

Building the controller showed what the contracts lacked. Each change is additive except the two marked as changed.

| Contract | Change |
| --- | --- |
| `pilot.campaign/v1` | `measurement.objective` names the costs a visible grade compares and the gating tolerance. `policy.roles` fixes the role set. |
| `pilot.platform/v1` | A knob may not be named in a protected namespace (`sdc.`, `constraints.`, `checks.`, `grader.`, `workload.`, `budgets.`, `limits.`). |
| `pilot.observation/v1` | `last` reports what became of the previous request. `read` carries the content of a granted read. |
| `pilot.result/v1` | New outcome `baseline`, from a job that succeeded. It names no request and no idempotency key. `request` is optional only for the baseline and for what becomes of its job; every outcome a reply produces still requires it. |
| `pilot.close/v1` | New reasons `infrastructure` and `unqualified_baseline`. |
| `pilot.ledger-event/v1` | New member `request`. The payload of every kind the controller writes is now defined and closed. |
| `pilot.ledger-event/v1` | **Changed:** a `campaign_frozen` payload holds the seed, not a copy of the manifest digest. |
| `pilot.ledger-event/v1` | **Changed:** a `completion` cites the worker's report; the attempt's result is cited by the grade that follows. |
| `pilot.ledger-event/v1` | A `campaign_frozen` payload states the `contracts` revision the ledger is written under. A `completion` may state the `exit_code` the worker reported. A rejection's `pointer` is the shared RFC 6901 pointer. |
| `pilot.campaign/v1` | Every cost named in `measurement.objective` must have a reporting resolution (`semantic.resolution_missing`). |

### Revision 4: changes from the review of PR A2

| Contract | Change |
| --- | --- |
| `pilot.campaign/v1` | **Changed:** each entry of `measurement.objective.costs` is an object that states the `metric`, the `unit` it is compared in and, where they apply, the `corner`, `mode` and `workload` it is taken under. It was a bare metric name. |
| `pilot.campaign/v1` | New semantic rules: a cost's corner and mode must be ones the platform and the task define (`semantic.unknown_condition`), and one cost identity may be named once (`semantic.duplicate_cost`). `semantic.resolution_missing` now points at the cost's `metric`. |
| common `metric` | New optional member `workload`, beside `corner` and `mode`. |
| `pilot.result/v1` | **Changed:** new required member `origin`, `baseline` or `proposal`. A result names its `request` unless its origin is the baseline. This replaces the rule of revision 3 that left `request` optional for every outcome a baseline job can end in, which also let a proposal's result omit it. |
| `pilot.ledger-event/v1` | `completion`: `no_retry` names the limit that ruled out a retry; `content` and `truncated` describe the text a read delivered. A completion of a job and a completion of a reply are each held to their own shape: a job that succeeded cites its dispatched job and its report, and a read cites its content exactly when it succeeded. |
| `pilot.ledger-event/v1` | `rejection`: `fatal` says whether the loss ends the episode. `observation`: `reissue_of` names the request a reissued one replaces. `reconciliation`: a quarantine states its `reason`. |

### Revision 5: changes from the retest after the merge

| Contract | Change |
| --- | --- |
| `pilot.result/v1` | **Changed:** a result of origin `proposal` whose `execution.status` is anything but `not_dispatched` requires `idempotency_key`. A job that was dispatched proves a proposal was accepted, whatever became of the job: it timed out, was cancelled, failed, was lost or was quarantined. Revision 4 required the key only for a list of outcomes, which left those five out. |
| `pilot.result/v1` | **Changed:** a result of origin `proposal` requires `idempotency_key` unless the record itself says that no proposal was read: its outcome is `rejected_format`, or its `rejection_code` is `infrastructure.policy_timeout` or `infrastructure.policy_lost`. This replaces the list of outcomes, and it reaches accepted work that dispatched no job: a reservation withdrawn before its job started (`cancelled`) and a read the worker could not deliver (`infrastructure_error` with `infrastructure.tool_error`). A keyless `timed_out` or `infrastructure_error` result must therefore carry one of the two codes, although `rejection_code` is otherwise optional. See [Identity of the proposal](#identity-of-the-proposal-revision-2). |
| `pilot.result/v1` | **Changed:** a result that names `revisions.model` requires `sampling`, and so `sampling.constrained`: `true`, `false`, or `null` when it could not be confirmed. Revision 4 let a model-backed result leave the member out, which made "not recorded" look like "unknown". A result without `revisions.model` is unaffected. |
| `pilot.ledger-event/v1` | `reconciliation`: new quarantine reason `lease_refused`, for a lease the worker would not accept because it holds other work under it. It replaces the use of `spec_mismatch` for that case, so the ledger alone says that nothing was started and no trial is due. |
| `pilot.campaign/v1` | Semantic rule only, no schema change: a metric named in `measurement.objective.costs` has at most 118 characters (`semantic.cost_name_too_long`). A missing cost is reported as `objective.<metric>`, and that name must itself be an identifier of at most 128. A longer name validated under revision 4 and then left the baseline ungradeable. |
| `pilot.verdict/v1` | Semantic rule only, no schema change: `score.gain` is compared with `exp(log_gain)` at the scale of the gain, and below the normal range of a double with the double nearest to it, decided in exact arithmetic. See [Score arithmetic](#score-arithmetic-revision-5). |
| `pilot.result/v1` | Semantic rule only, no schema change: a result that says no proposal was read (`rejected_format`, `infrastructure.policy_timeout`, `infrastructure.policy_lost`) dispatched nothing, charges no proposal, trial or promotion, and is no retry (`semantic.no_proposal_with_job`, `semantic.no_proposal_charged`, `semantic.no_proposal_retry`). See [A reply that gave no proposal](#a-reply-that-gave-no-proposal-revision-5). |

### Revision 6: contracts added in PR A3

| Contract | Change |
| --- | --- |
| `pilot.job-report/v1` | **New.** The report a worker hands back for a job that ran to its end. Until now its shape was checked in code only. Both workers state the contract, and the engine refuses a report that is not a valid record. A check identity (name, corner, mode) and a measurement identity (name, corner, mode, workload) may each appear once (`semantic.duplicate_check`, `semantic.duplicate_measurement`). |
| `pilot.calibration/v1` | **New.** The noise floor of one fixture under one toolchain. Semantic rules hold the report to itself: its profiles are the planned ones, each ran at its own thread count and records an effective environment, its runs follow the schedule, a tolerance is the largest of its two ranges and its resolution, nothing is calibrated unless every planned run is usable, the reference is the first scheduled run, and `gating` repeats each profile's tolerance. After the first review of PR A3, still within revision 6: the fixture records the scorer and the worker's setup, every run records the seed it applied, a run may be `quarantined`, a usable run recorded its scheduled seed (`semantic.seed_not_applied`), an unusable run lists no measurements (`semantic.unusable_run`), no job stands behind two runs (`semantic.duplicate_run`), and every derived value is recomputed from the listed runs (`semantic.reference_mismatch`, `gain_mismatch`, `metrics_mismatch`, `noise_mismatch`, `between_mismatch`). After the second review, with no schema changed: a value that is copied or subtracted (a reference cost, a metric's ranges, resolution and tolerance) must be the derived one exactly, and a value derived with logarithms must agree to one part in a billion of its own size. No allowance is absolute, so zero stands only for zero. After the third review, again with no schema changed: a usable run states no `code` (`semantic.unusable_run`), and a positive reporting step too small to give a positive bound leaves the composite uncalibrated instead of giving a resolution of zero. |

A ledger written under revision 5 cannot be continued by this build, as for every revision change. Revision 6 changes no record a revision 5 ledger holds except that a job report now states its contract.

#### Job report

```json
{
  "schema": "pilot.job-report/v1",
  "run": "gcd8-2442a6",
  "graph": "signoff.0",
  "promoted": true,
  "checks": [{ "name": "flow", "status": "pass" }, { "name": "drc", "status": "pass" }],
  "measurements": [
    { "name": "effective_period", "value": 6.146, "unit": "ns", "corner": "ss_max", "mode": "func" }
  ],
  "artifacts": [{ "role": "gds", "digest": "sha256:…", "bytes": 418394 }],
  "reports": ["base.0/flow/summary"]
}
```

A report says what happened to the candidate. A report whose `flow` check failed is still a report, and the job that produced it succeeded. A job that could not run has no report: it ends `failed` with an infrastructure code.

#### Calibration report

A report has one entry per thread profile. Each holds the effective environment, every run in schedule order with its raw values, the two ranges per metric, and the noise of the composite log gain. `gating` lists the log-gain tolerance of each profile. A manifest takes the one of its own profile.

`fixture` says what was measured: the source, the platform, the task, the scorer, the kind of worker, the baseline configuration, and the worker's `setup`. The setup is what the worker states its results depend on beyond the manifest (`settings` and `inputs`, each a map the kind of worker names), or null for a worker that states none.

A run records `seed`, the seed it was scheduled at, and `applied_seed`, the seed the run itself recorded, or null where none can be established. A run is usable only where the two are equal. Its `state` is the job's, or `quarantined` with the reason in `code` where the worker's answer was not about the job.

The report is derived, not asserted. `pilot.contracts.noise` computes, from the objective, the resolution, the plan and the listed runs, each run's log gain, the reference, the ranges of every metric and the composite's ranges, resolution and tolerance. The writer calls it, and validation calls it again and compares, with a relative allowance of one part in 10⁹ for the last digits of a logarithm. The composite has a resolution only where every cost has one that is smaller than the cost's reference value. Without one, the composite is uncalibrated and has no tolerance.

`pilot run --calibration FILE` binds a report to a manifest. It is refused unless the report is the one the task cites, measured this task, platform, objective, scorer and resolution with the setup the campaign's worker states, holds a calibrated profile run in exactly the declared environment, and the objective's tolerance is at least that profile's gating tolerance. [The SiPath worker](sipath-worker.md#calibration) describes the measurement.

The report cannot cite the manifest that cites it, so it records the digest of the task with its tolerance report cleared, and the digest of the platform profile.

### Revision 7: the events after a nomination (PR A4)

| Contract | Change |
| --- | --- |
| `pilot.ledger-event/v1` | The payloads of `final_grade` and `export` are defined and closed, and a `final_grade` event must name its `attempt`. Until now a payload of either kind was any object. |

Nothing else changed. The payload of `charge` stays open: no component writes it yet. [After the nomination](#after-the-nomination-revision-7) describes the two events, the rules `check_record` holds one event to and the order replay holds a ledger to.

Decisions taken with this revision:

| Decision | Reason |
| --- | --- |
| A verdict's score keeps its three fixed terms: energy, performance and area (§15). | The score is the plan's definition of a ranked result. A fixture whose objective does not measure all three is graded for eligibility, and its verdict carries `score: null`. |
| A final grade records the objective's costs as the grader recomputed them, for the baseline and for the nominated attempt. | This is where a fixture without a score states what was measured. The plain SKY130 GCD8 fixture ranks on period and area and the IHP fixture on area and wirelength; neither has the three terms. |
| A final grade states no gain. | The two values of each cost are there, and the gain is their mean log ratio (§15.2). A stated gain would be a second copy that could disagree. |
| A final grade names its verdict by digest only. | The digest is the verdict's identity. Its identifier, evaluator and checks are in the record the digest names. |
| An export states the interval it carries in the form a review record does. | The bundle index, its review record and the ledger then say the same thing in the same members, and a verifier compares them member for member. |
| An export does not state the digest of the bundle index. | `inventory` already binds every other member of the index. |
| One final grade in each grading scope. | §5 keeps the development and the final scope apart, and a campaign may declare both. |

A ledger written under revision 6 cannot be continued by this build, as for every revision change. No record a revision 6 ledger holds has changed.

A calibration report binds only under the contracts it was written with, so one written under revision 6 stands behind no campaign of revision 7: a fixture is calibrated again before a ranked run. The runs recorded under [`benchmarks/evidence`](../benchmarks/evidence) are records of revision 6 and stay as they are. `benchmarks/sky130.py` still builds the manifests they cite.

### Compatibility between revisions

While v1 is provisional a revision may change or remove what an earlier one allowed, and no migration is provided. Concretely:

- A record is valid or invalid under one revision. The examples in this repository are regenerated for the current one; three examples of revision 1 are not valid under revision 2 and later, and every campaign and result example of revision 3 needs the members added in revision 4.
- A ledger states the revision it was written under in its first event. It can always be read, and its chain verified, by any build. It can be replayed and continued only by a build of the same revision; another build refuses and appends nothing.
- A bundle states the revision of the records it carries, so a reader knows which rules to hold them to.
- Once v1 is frozen, which is at Phase B's report at the earliest, a change that is not additive requires `v2`, and the rules under [Versioning](#versioning) apply.

## Campaign manifest

`pilot.campaign/v1` freezes everything that can change a result.

| Member | Content |
| --- | --- |
| `task` | The embedded `pilot.task/v1`. |
| `platform` | The embedded `pilot.platform/v1`. |
| `execution` | The embedded `pilot.execution/v1`, with `recorded` set to `declared`. |
| `measurement` | Seeds, scorer revision, reporting resolution per metric, timeouts and the grading scopes (`development`, `final`) a verdict of this campaign may claim. `objective` lists the positive costs a visible grade compares and the gating tolerance a gain must clear (§4 A5, §15.2). A campaign without an objective validates but cannot be run. |
| `policy` | Policy name, kind, build, protocols and roles. A model-backed policy adds its adapter, prompt digest, provider, model revision, endpoint, sampling settings and whether constrained sampling is available and requested. |
| `permissions` | Policy network access: `none`, or `broker` with the approved endpoints. |

### Objective costs (revision 4)

```json
"objective": {
  "costs": [
    { "metric": "effective_period", "unit": "ns", "corner": "<corner>", "mode": "func" },
    { "metric": "cell_area", "unit": "um^2" }
  ],
  "tolerance": 0.002
}
```

A cost is the one measurement whose name and conditions equal the declaration. A condition the declaration omits must be absent from the measurement too: a cost declared without a corner is not satisfied by a per-corner figure. The value is converted to the declared unit before it is compared.

| Dimension | Units that convert |
| --- | --- |
| Time | `fs`, `ps`, `ns`, `us`, `ms`, `s` |
| Energy | `aJ`, `fJ`, `pJ`, `nJ`, `uJ`, `mJ`, `J` |
| Power | `pW`, `nW`, `uW`, `mW`, `W` |
| Area | `nm^2`, `um^2`, `mm^2`, `cm^2`, `m^2` |

Unit names are case-sensitive. A unit outside the table compares only with the identical unit. A measurement in a unit that cannot be converted to the declared one is not that cost.

### A complete profile (revision 2)

A manifest is complete when nothing that can change a result is left to a default. The schema and the rules below enforce these conditions:

| Profile | Condition |
| --- | --- |
| Execution | `runtimes` records at least the `python` interpreter that runs the harness. Images are pinned by digest; thread counts are stated per trial and per tool. |
| Measurement | `resolution` has an entry for every cost the objective names, and at least one entry in any case. |
| Model-backed policy | `adapter`, `prompt`, and a `model` with `provider`, `revision`, `endpoint`, `sampling` and `constrained_sampling`. `sampling` lists every setting sent to the provider; a setting left to the provider's default is recorded as `null`, not omitted. |
| Permissions | `broker` lists at least one endpoint, and the model's endpoint is among them. `none` lists no endpoints. |

Semantic rules:

- The task's `campaign`, `platform` and `execution_profile` must name the manifest, the embedded platform and the embedded execution profile.
- Every knob in `task.allowed_edits.knobs` must be defined by the platform.
- Names are unique among clocks, checks, corners, libraries, knobs and images.
- A numeric knob needs `min` ≤ `max`; an integer knob needs whole bounds.
- `max_promotions` ≤ `max_proposals` ≤ `max_turns`.
- A step timeout cannot exceed the episode timeout.
- A model-backed policy needs brokered network access, and its endpoint must be one of the approved endpoints.
- If the host and container architectures differ, `emulated` must be true.
- No platform knob is named in a protected namespace. Constraints, checks, workloads and quotas are not knobs, so no proposal can reach them (§5).

### What the task withholds

The task carries the held-out workload as an ID only and the grader's references as the opaque `grading_reference`. It has no member for the grading SDC or the private testbench, so a manifest cannot leak them (§2).

### Refusing resume

When a worker starts it records a `pilot.execution/v1` with `recorded` set to `effective`. `execution_mismatch(declared, effective)` returns the JSON Pointers that differ, ignoring `recorded`, and no values. Any difference means the campaign must not resume on that worker (§4 A1). The controller enforces this at every start and resume, and records the refusal in the ledger as a `preflight` event.

## Policy wire protocol

A policy is a child process. The controller and the policy exchange one record per line, in UTF-8, on the policy's stdin and stdout. The controller writes canonical JSON, which never contains a raw newline. Nothing else crosses the boundary.

```text
controller -> policy   pilot.hello/v1
policy -> controller   pilot.ready/v1
repeat:
    controller -> policy   pilot.observation/v1
    policy -> controller   pilot.proposal/v1
    controller -> policy   pilot.correction/v1   (only after a rejected reply)
controller -> policy   pilot.close/v1
```

### Negotiation

`hello.protocols` lists the versions the controller accepts, most preferred first. The policy replies with one of them in `ready.protocol`. If it supports none, the session does not start. `hello.limits` states the maximum reply size, the reply deadline and the number of corrections allowed per request.

### Proposal

A proposal answers exactly one observation, named by `request`, and is based on exactly one immutable `parent` attempt.

| `action.kind` | Members | Meaning |
| --- | --- | --- |
| `variant` | `knob`, `value` | Run a trial with one knob changed from the parent. |
| `read` | `target` | Ask for one permitted report. |
| `stop` | `reason` | End the episode and keep the incumbent. |
| `abstain` | `reason` | Decline this request without ending the episode. |

A `variant` must also carry `evidence`, `hypothesis`, `stop_if` and `max_trials`. The other kinds must not carry `stop_if` or `max_trials`. The example reply printed in §5 of the plan validates unchanged, and a test pins that.

There is no action for a shell command, a Tcl fragment or an SDC change, by construction (§5).

### Classifying a reply

`classify_reply` decides whether a line is a well-formed record of the expected contract. A failure here is a `format` rejection:

| Code | Cause |
| --- | --- |
| `format.too_large` | The line exceeds `max_reply_bytes`. Checked before parsing. |
| `format.not_utf8`, `format.not_json`, `format.not_object` | The line is not one JSON object. |
| `format.duplicate_key`, `format.non_finite_number`, `format.integer_out_of_range` | The JSON is ambiguous. |
| `format.unknown_schema` | The `schema` member is missing, unknown or not acceptable at this point. |
| `format.schema_violation` | The record does not conform to its schema. |

Whether a well-formed proposal is *allowed* is a separate, later decision against the observation and the budget. [`engine.md`](engine.md#deciding-a-proposal) lists those checks and their `policy.*` codes in the order they run.

### Observation

Beside the evidence and the legal actions, an observation may carry two members about the request before it:

- `last`: the previous request, its outcome, its rejection code if any, and the measurements of the attempt it led to. A policy learns from it what its last trial measured even when the trial did not become the incumbent.
- `read`: the target and filtered content of the report the previous request asked to read.

### Correction

A correction carries a rejection class, a code, an optional JSON Pointer into the policy's own reply, and the number of corrections left. It has no free-text member, so it cannot carry hidden data back to a policy.

The class is `format` or `policy`, and the code must belong to it: a `format` correction cannot carry `policy.stale_parent` (revision 2).

### JSON Pointers (revision 2)

`correction.pointer` and a redaction entry's `pointer` share one definition, which follows [RFC 6901](https://www.rfc-editor.org/rfc/rfc6901): a pointer is empty or a sequence of `/`-prefixed tokens, and a `~` may only appear in the escapes `~0` and `~1`. `/~2` and `/a~` are refused. A redaction pointer is never empty, because it names a member and not the whole record.

## Result

Each attempt has one `outcome` and, when it failed, one `rejection_class` (§14 G4). The schema enforces the pairing:

| Outcome | Rejection class |
| --- | --- |
| `baseline`, `improved`, `neutral`, `pruned`, `read`, `stopped`, `abstained`, `cancelled` | none |
| `rejected_format` | `format` |
| `rejected_policy` | `policy` |
| `regressed`, `check_failed` | `engineering` |
| `infrastructure_error`, `timed_out` | `infrastructure` |

### Origin (revision 4)

`origin` says what the attempt answers.

| `origin` | `request` | `idempotency_key` | Permitted outcomes |
| --- | --- | --- | --- |
| `baseline` | absent | absent | `baseline`, `check_failed`, `infrastructure_error`, `timed_out`, `cancelled` |
| `proposal` | required | as below | every outcome except `baseline` |

So a failed check, an infrastructure failure, a timeout or a cancellation can omit its request only by declaring that it is the baseline's, and a result of a policy's proposal always names the request it answered.

A read that the worker could not deliver is a result of origin `proposal` with outcome `infrastructure_error`, code `infrastructure.tool_error` and execution status `not_dispatched`: the proposal was accepted, so it has its key and its turn, and nothing was run.

`retry_of` links a retry to the attempt it repeats, and never names the attempt itself.

### Sampling of a model-backed reply (revision 5)

`sampling.constrained` records whether provider-side constrained sampling was in effect (§14 G1). It has three values, and each is a statement:

| `constrained` | Meaning |
| --- | --- |
| `true` | Constrained sampling was in effect for this reply. |
| `false` | It was not. |
| `null` | It could not be confirmed. |

A result that names `revisions.model` must carry `sampling`, so one of the three is always stated. Leaving the member out is not a fourth value. A result without `revisions.model` came from no model and needs none. The controller of Phase A runs no model and writes no such result; the rule binds the adapter that will.

### Codes (revision 2)

`rejection_code` is optional. When present it must agree with the outcome, not only with the class:

| Outcome | Permitted codes |
| --- | --- |
| `rejected_format` | `format.*` |
| `rejected_policy` | `policy.*` |
| `regressed` | `engineering.regression` |
| `check_failed` | `engineering.check_failed` |
| `timed_out` | `infrastructure.policy_timeout`, `infrastructure.step_timeout` |
| `infrastructure_error` | any other `infrastructure.*` |

### Identity of the proposal (revision 2)

A result of origin `proposal` names the proposal it carried out by `idempotency_key`. A baseline result never has a key (revision 4).

Since revision 5 the schema requires the key of every result of origin `proposal`, with two exceptions that the record itself must state:

| Keyless result | What says so | Why there is no key |
| --- | --- | --- |
| A reply that could not be parsed | `outcome` is `rejected_format` | No proposal was read, so there is no key to name. |
| A request that was never answered | `rejection_code` is `infrastructure.policy_timeout` or `infrastructure.policy_lost` | No reply arrived. |

Everything else followed a proposal that was read and accepted, and is keyed whether or not a job was dispatched for it:

- every measured or decided outcome: `improved`, `neutral`, `regressed`, `check_failed`, `pruned`, `read`, `stopped`, `abstained` and `rejected_policy`;
- a dispatched job, whatever became of it: `timed_out`, `cancelled`, or `infrastructure_error` with a status of `failed`, `lost` or `quarantined`. A result with any `execution.status` but `not_dispatched` needs the key even under one of the two codes above;
- accepted work that dispatched nothing: a reservation withdrawn before its job started (`cancelled`, `not_dispatched`), and a read the worker could not deliver (`infrastructure_error` with `infrastructure.tool_error`, `not_dispatched`).

`rejection_code` is optional in general. It is the only member that tells an unanswered request from accepted work that failed or timed out, so a keyless `timed_out` or `infrastructure_error` result must carry one of the two codes. Without it the record is read as accepted work, and refused for its missing key.

Two statements are kept apart here. **What the controller writes:** exactly three kinds of keyless result, namely the baseline's, a `rejected_format` reply, and an unanswered request under one of the two codes with status `not_dispatched`. **What the schema guarantees:** a keyless result is a baseline's or one of the two rows above. The schema does not check that a `rejected_format` reply really was unparseable, nor that a request recorded as unanswered really was; those are statements of the writer, and the ledger's `rejection` event holds the evidence for them (the digest of the line as received, or none).

### Execution status (revision 2)

`execution` is required. It records what became of the job the attempt sent to a worker (§5: exit status).

| Member | Content |
| --- | --- |
| `status` | `not_dispatched`, `succeeded`, `failed`, `timed_out`, `cancelled`, `lost` or `quarantined`. |
| `exit_code` | Exit status of the flow process, 0 to 255. Null when nothing ran or the worker did not report one. |

The schema ties it to the outcome:

| Outcome | Status |
| --- | --- |
| `rejected_format`, `rejected_policy`, `read`, `stopped`, `abstained` | `not_dispatched` |
| `improved`, `neutral`, `regressed` | `succeeded` |
| `check_failed` | `succeeded` or `failed` |
| `timed_out` | `timed_out`, or `not_dispatched` when it was the reply that timed out |
| `cancelled` | `cancelled` or `not_dispatched` |
| `pruned`, `infrastructure_error` | any |

A `succeeded` job has exit code 0 or null, a `failed` one anything but 0, and an attempt that dispatched nothing has none. A step-timeout code needs a job; a reply-timeout code needs there to be none.

### A reply that gave no proposal (revision 5)

Three results say that the controller got no proposal to act on: outcome `rejected_format` (the reply could not be parsed), and the codes `infrastructure.policy_timeout` and `infrastructure.policy_lost` (the request was never answered). The rest of such a record must agree with that:

| Member | Rule | Code |
| --- | --- | --- |
| `execution.status` | `not_dispatched`. Nothing was sent to a worker. | The schema for `rejected_format`, `semantic.timeout_with_job` for a reply timeout, `semantic.no_proposal_with_job` for a lost policy |
| `costs.proposals`, `costs.trials`, `costs.promotions` | Zero. Those are charged for a proposal that was accepted, a job that was started and a candidate that was promoted. | `semantic.no_proposal_charged` |
| `retry_of` | `null`. Only a job a worker ran is run again. | `semantic.no_proposal_retry` |

The turn is still charged, and so are the tokens of a reply that could not be used. The rule is about the record agreeing with itself and holds with or without an `idempotency_key`. It does not reach results that followed an accepted proposal: a withdrawn reservation, a read, and a worker's retry keep their charges and their lineage.

### Costs (revision 2)

`costs` records everything the attempt was charged, including a rejected or stale reply. Six members are always present: `turns`, `proposals`, `promotions`, `trials`, `cpu_seconds` and `wall_seconds`. A zero is therefore stated and never implied by absence.

| Value | Meaning |
| --- | --- |
| `0` | Nothing was used. |
| `null` (times only) | The worker did not report it. Unknown, not zero. |
| absent (`tokens_in`, `tokens_out`, `spend_micros`) | Not metered: the policy is not model-backed. |

A result that names a model revision must state `tokens_in` and `tokens_out`. A count is never null.

An observation's `remaining` always states the three budgets every task sets: `turns`, `proposals` and `promotions`. A member for an optional budget is present exactly when the task sets that budget; absent means unlimited, never zero.

A ledger event's `reservation` and `charge` are changes to the account. Each has at least one member, and a member that is absent was not changed.

## Verdict

A verdict lists every check with the level that was `requested`, the level `achieved`, and a `status` of `pass`, `fail`, `inconclusive`, `missing` or `excluded`. Levels are those of §5: L0 recomputes from stored reports, L1 reruns the checks in a clean process against grader-owned references, L2 repeats them with a second engine.

`scope` is `development` or `final`. A development grade uses visible references during search. A final grade uses private references after the nomination is locked.

Semantic rules:

- `level` is the lowest level achieved across the required checks, or null if a required check did not run.
- A candidate is `eligible` only if every required check passed at or above its requested level. A failed, inconclusive, missing or excluded required check blocks eligibility.
- A check that passed cites at least one evidence digest, whether or not the verdict carries a score (revision 2). A check that failed, was missing or was excluded may cite none.
- A verdict with no required check is diagnostic. It makes nothing eligible and carries no score (revision 2).
- An `excluded` check must have an entry in `exclusions`, and an exclusion must name a check. An exclusion is never a pass.
- A check that ran has an achieved level; one that did not has none.
- A `score` requires eligibility and an aggregate level of L1 or higher. An L0 verdict may be eligible for screening but cannot be ranked (§15.1).
- Each `log_ratio` must equal ln(baseline / candidate), `log_gain` the mean of the three, and `gain` its exponential (§15.2). The 10 ns example of §15 is a shipped example and a test.

### Score arithmetic (revision 5)

The stated values are compared with the recomputed ones under these allowances:

| Member | Allowance | Why |
| --- | --- | --- |
| `log_ratio`, `log_gain` | Relative 1e-9, or absolute 1e-9 | A logarithm may be zero, where a relative allowance is no allowance. |
| `gain` | Relative 1e-9 of the larger of the two values. | A gain is strictly positive and can be any size. An absolute allowance would accept every value below it as equal to every other: under revision 4, a stated gain of 5e-10 passed where the computed one was 1e-15. |
| `gain`, below the normal range of a double (about 2.2e-308) | Relative 1e-9, or the double nearest to the gain. | Doubles there are a fixed step apart (2^-1074, about 4.9e-324), so the correctly rounded gain can be further than one part in a billion from the gain itself: at the very bottom one step is a factor of two. The nearest double is therefore accepted, and its neighbours are not. |

**Nearest is decided exactly.** Below the normal range the comparison uses no computed exponential. The gain is the geometric mean of the three cost ratios, and the costs are exact numbers. A stated gain of `k` steps is nearest when the product of the three ratios lies between the cubes of `k - 1/2` and `k + 1/2` steps, and that is tested in rational arithmetic with nothing rounded. So 1.45 steps is 1 step and not 2, and 1.55 steps is 2 and not 1. A gain exactly halfway between two doubles has two nearest doubles, and either is accepted: that is the only tie.

One allowance remains, for the writer. A gain computed in doubles as `exp(log_gain)` can miss the exact gain by a few parts in 10^12, because logarithms of numbers this small are as large as 745 and are themselves rounded. Such a gain can land on the other side of a midpoint it is that close to. The two midpoints are therefore moved outwards by 2^-38 (3.6e-12) of the gain, and a second double is accepted for a gain that is not a tie only within that distance of a midpoint.

**The smallest gain.** Whether the costs have a gain at all is decided on the cost ratios too, by the same test. The smallest positive double is one step, and the only double below it is zero, which is no gain and which no record may state.

*The first rounding interval* runs from half a step to one and a half steps. A gain inside it has one step as its nearest double and is stated as one step. No other statement of it is accepted, except within the allowance at its upper end, described below. Its two ends are midpoints, and they differ:

- **Half a step** lies halfway between zero and one step. Zero cannot be stated, so this midpoint has only one positive nearest double: half a step is stated as one step, however the costs spell that half. 1 step over 2 and 2 steps over 4 are the same ratio and get the same answer.
- **One and a half steps** lies halfway between one step and two. Both are nearest, and either is accepted, as at every midpoint above it.

Both ends carry the allowance of 2^-38 described above, and an allowance reaches both ways from a midpoint. Exactly, one step is accepted for a gain from `(1/2) / (1 + 2^-38)` steps to `(3/2) / (1 - 2^-38)` steps, and two steps are accepted from `(3/2) / (1 + 2^-38)` steps. So a gain just below half a step, within 3.6e-12 of it, can still be stated as one step. And a gain within 3.6e-12 of one and a half steps, on either side, can be stated as one step or as two: just below one and a half, two steps are accepted as well as one, and just above it, one step as well as two. At 1.4999999999973 steps both pass. Further inside the interval, at 1.49999999999 steps for example, only one step does.

Above the first interval the general rule goes on unchanged: a stated gain of `k` steps is accepted from `k - 1/2` to `k + 1/2` steps, with the same allowance on both sides of each midpoint, or within one part in a billion of the stated gain, whichever reaches further. A gain of 1.75 steps or of 2 steps is two steps and not one, and a gain of 2.5 steps is two steps or three. The relative tolerance reaches further than half a step from five hundred million steps up, and there more than two statements can pass: a gain of two billion steps may be stated up to two steps off, and not three.

*True underflow* is a gain below the first interval, which is a gain below half a step by more than the allowance. One third of a step is an example. Its nearest double is zero, so no record can state it, and it is reported as `semantic.score_out_of_range`, whatever gain is stated. Earlier the range was read off `exp` of the mean logarithm, which rounds the mean first and returns zero for gains that are above half a step; a computed exponential no longer decides anything below the normal range. The upper limit is unchanged: a mean logarithm above `ln(2^53 − 1)` is out of range.

A stated `gain` that is not positive is refused. There is no absolute allowance at any size: at the bottom of the range, a stated gain of 2, 3, 4 or 5 steps where the computed one is 1 step is refused like any other wrong ratio.
- The arithmetic is checked as a difference of logarithms, which is finite for any two positive costs. Costs so far apart that no gain can express them are reported as `semantic.score_out_of_range` (revision 2).

### Qualifying a verdict against its campaign (revision 2)

The rules above make a verdict consistent with itself. They cannot make it sufficient. A verdict that lists one passing check is valid on its own, and worthless if the campaign required five. Nor can a verdict alone show that its campaign permits final grading.

`qualify_verdict(verdict, manifest)` and `pilot qualify VERDICT --campaign MANIFEST` check the pair. Both records must first pass standalone validation. Problems are reported with stage `qualification`.

| Rule | Code |
| --- | --- |
| The verdict names this campaign. | `qualification.campaign_mismatch` |
| Its `manifest` is the digest of this manifest. | `qualification.manifest_mismatch` |
| Its `scope` is in `measurement.verification_scope`. | `qualification.scope_not_permitted` |
| Every check of the task appears in the verdict. | `qualification.check_not_covered` |
| The verdict has no check the task does not define. | `qualification.unknown_check` |
| Each check is marked `required` as the task marks it. | `qualification.required_flag_mismatch` |
| A verdict that carries a score, or makes a candidate eligible in the `final` scope, reached the task's `min_level` on every required check. | `qualification.level_below_minimum` |
| A score needs a task with a `tolerance_report`. | `qualification.uncalibrated` |
| A score states its costs in the platform's units of energy, time and area. | `qualification.unit_mismatch` |
| The manifest is itself a valid record. | `qualification.manifest_invalid` |

A development verdict below the minimum level and without a score still qualifies. That is the L0 screening use of §5: it may prune and diagnose, and it cannot rank.

Qualification does not open the evidence a verdict cites, rerun a check or confirm that the calibration report exists. Those need the artifacts. `pilot verify` checks that the cited objects are in the bundle and have their digests; what they say is for the grader ([`docs/grader.md`](grader.md)).

## Ledger

`pilot.ledger-event/v1` is one transition. Its `digest` is defined as:

```text
digest = SHA-256( raw32(prev) || canonical(event without its digest member) )
```

`prev` is the previous event's digest. The first event of a campaign uses 32 zero bytes. The hashed body includes `sequence`, `campaign`, `event` and `prev` itself.

`verify_chain` walks an ordered run of events and returns the first fault: `sequence` (a gap, repeat or reordering), `campaign`, `prev` (a broken link) or `digest` (changed content). A segment is verified from its retained predecessor digest.

A sequence number is read as the integer it stands for. An event whose `sequence` is spelled `2.0` has the same digest as one spelled `2`, passes the schema, and verifies in a chain (revision 2).

A clean chain shows internal consistency only. It cannot show that the tail was dropped or that the whole chain was rewritten; tests demonstrate both. That needs the review record.

### Event kinds

Beside `kind`, `payload` and the chain members, an event may name the `attempt`, its `parent_attempt`, the `request`, the `idempotency_key`, a `reservation` and a `charge`. The schema requires the members marked below and closes every payload.

| Kind | Required members | Payload |
| --- | --- | --- |
| `campaign_frozen` | | `seed` |
| `preflight` | | `ok`, `execution` (digest of the effective environment), `mismatch` (pointers, never values), `worker`, `harness`, `policy_command` (digest), `handshake` |
| `reservation` | `attempt`, `reservation` | `purpose` (baseline, variant, retry), `lease`, `spec` (digest), `config`, `seed`; `proposal` and `retry_of` where they apply |
| `dispatch` | `attempt` | `lease`, `job` |
| `completion` | `attempt`, `charge`; `request` when it settles a reply | `status` (succeeded, failed, timed_out, cancelled, quarantined); `job`, `report`, `promoted`, `result`, `code`, `transient`, `exit_code`, `no_retry`, `content`, `truncated` where they apply. `job` is the job the controller dispatched, never one a worker's answer named. |
| `baseline` | `attempt` | `result`, `eligible`, `failed_checks` |
| `observation` | `request`, `parent_attempt` | `observation` (digest), `role`; `reissue_of` when it replaces a request lost with the controller |
| `proposal` | `request`, `idempotency_key`, `charge` | `reply` (digest of the line as received), `proposal` (digest), `correction`, `kind`; `target`, `duplicate_of` where they apply |
| `rejection` | `request` | `class`, `code`, `result`, `correction`, `corrected`; `pointer`, `reply`, `fatal` where they apply |
| `visible_grade` | `attempt` | `outcome`, `level`, `reference`, `log_gain`, `failed_checks`, `incumbent`, `result` |
| `nomination` | | `reason`, `improved`. The `attempt` member is absent when there is no candidate. |
| `cancellation` | `attempt` | `reason` (deadline, operator, budget), `job` |
| `reconciliation` | `attempt` | `finding` (reattached, collected, not_dispatched, quarantined), `lease`, `job`; `reason` for a quarantine (malformed_status, unknown_state, lease_mismatch, spec_mismatch, job_mismatch, unknown_job, lease_refused). `job` here is what the worker named, kept as a finding. |
| `final_grade` | `attempt` | `verdict` (digest), `scope` (development, final), `level` (null when a required check did not run), `eligible`, `costs`: for each recomputed cost of the objective its `metric`, `unit` and conditions with a `baseline` and a `candidate` value (revision 7) |
| `export` | | `scope` (candidate, phase, release), `inventory` (digest), `ledger` (`first_sequence`, `last_sequence`, `count`, `start_prev`, `head`), `restricted`; `redaction` (digest) for a restricted export and only then (revision 7) |
| `charge` | | Open until the component that writes it exists. |

A chain of valid events can still describe a history no controller could have written, such as a completion for an attempt that was never reserved. `pilot.controller.state.replay` refuses such a ledger and names the event; [`engine.md`](engine.md#state-is-a-function-of-the-ledger) describes it.

### After the nomination (revision 7)

An episode ends in this order (§4 A2): `stop -> lock nomination -> independent final grade -> export`. The nomination closes the episode. Two kinds of event may follow it.

**`final_grade`** records the independent grade of the nominated attempt in one grading scope. The verdict is a record of its own, stored by digest. The payload repeats what a reader of the ledger needs to know the outcome without opening it: the scope, the aggregate level, whether the attempt is eligible, and the costs of the objective as the grader recomputed them.

- Each entry of `costs` is one cost of `measurement.objective.costs`, with the value recomputed for the baseline and for the nominated attempt, in the unit the objective declares. A cost that is not listed was not recomputed. The list may be empty.
- An eligible grade has a level: `eligible: true` with `level: null` is refused by the schema, as a verdict that says so is refused by its own rules.
- A cost is one measurement. Two entries with the same metric and conditions are `semantic.duplicate_cost`.
- The score of the verdict has three fixed terms. A fixture that does not measure energy, performance and area has `score: null` in its verdict, and these costs are what it states.

**`export`** records that a bundle was written from the ledger. The payload states what the bundle's review record anchors: the `inventory` digest of the index, and the interval of events the bundle carries.

- `ledger.count` agrees with the two sequence bounds (`semantic.ledger_count`), as in a bundle index.
- The interval ends before the export event itself (`semantic.export_interval`). An event cannot be in the bundle that its own payload identifies.
- A restricted export states `restricted: true` and cites its redaction record by digest. An unrestricted one cites none.

Replay holds the two to the order a controller can write them in:

| Rule | Refused as |
| --- | --- |
| A final grade follows the nomination. | `grades before the nomination is locked` |
| It grades a campaign that has a candidate. | `grades a campaign that nominated no candidate` |
| It names the nominated attempt. | `grades an attempt other than the nominated one` |
| Each grading scope is graded once. | `grades the <scope> scope a second time` |
| An export follows a final grade. | `exports before the nomination has a final grade` |
| Its interval lies before it. | `exports an interval that does not end before it` |
| `start_prev` and `head` are the digests this ledger has at those bounds. | `exports an interval that is not part of this ledger` |

A grade in another scope, and a further export, may follow an export. No other kind of event follows the nomination. A controller that finds a graded or exported ledger on resume has nothing to do and appends nothing.

Replay reads events only, so it cannot tell whether the verdict a final grade cites exists, covers the task or says what the payload says, nor whether a bundle with that inventory was written. The first is `pilot qualify` and the grader's own check, the second `pilot verify`. The grader stores the verdict and qualifies it before it appends the event, and writes the payload's `scope`, `level` and `eligible` from the verdict; `pilot verify` compares them again, and holds the `costs` of a grade at level L0 to the carried job reports.

## Bundle

`pilot.bundle/v1` is the index of an export. It lists the manifest, the ledger interval with its bounds and head, the selected candidate and its lineage, the verdicts, and every cited artifact with its digest, length and role.

- `contracts` states the schema revision the bundle was written under (revision 2).
- An artifact is either included, with a `path`, or `withheld`, with a reason. A withheld object is unverified.
- The artifact list covers everything a carried verdict depends on: the artifacts it graded and the evidence each of its checks cites. `bundle_gaps(bundle, verdict)` returns the pointers into the verdict that the bundle does not account for. The example bundle lists the six reports its ranked verdict cites, and a test holds the two together (revision 2).
- `ledger.interval` is `full` or `segment`. A full interval starts at sequence 0 from the genesis value. Claims about total cost, discarded attempts or winner selection need a full interval.
- `inventory` is the canonical digest of the index with the `inventory` member removed, so it binds every other member.
- `candidate.lineage` lists the sequence numbers of the events of the nominated attempt and of every attempt it descends from, as the reservations state. The nomination and each final grade name the nominated attempt, so they are part of it.
- `created` is the time of the last event the bundle carries, not the time the exporter ran. A bundle then depends on the campaign alone, and exporting twice gives the same index and inventory. When an export ran is the `at` of its `export` event.
- A record an event cites is listed under `artifacts` like any other object, under a role that says what it is: `execution`, `job_report`, `result`, `observation`, `reply`, `proposal`, `read_content`, `redaction`, and `evidence` for what only a verdict cites.

[`docs/bundle.md`](bundle.md) describes the directory `pilot export` writes around this index, and what `pilot verify` checks.

`pilot.review-record/v1` holds the manifest digest, the ledger bounds and head, the event count and the inventory digest, and is kept outside the bundle under separate control. `anchor_mismatch(bundle, review)` lists the members that differ.

`pilot.redaction/v1` lists each field and artifact replaced in a restricted export, with the replacement and the reason, and binds the redacted inventory to the original one. It never carries the private value.

### Order of a restricted export (revision 2)

The redaction record is detached (§18: "a separately recorded redaction manifest"). A bundle index has no member that cites it. In revision 1 the index could carry the record's digest while the record carried the index's inventory, which neither could be computed first.

1. The original bundle index is final. Its inventory is computed.
2. The restricted index is written, with private artifacts withheld and private fields replaced. Its inventory is computed.
3. The redaction record is written. It names both inventories.
4. The review record of the restricted export is written. It anchors the restricted inventory and cites the redaction record by digest in its `redaction` member.

`redaction_mismatch(redaction, original, restricted)` returns the pointers into the record that the two indexes do not bear out: an inventory that does not match, or an artifact listed as removed that the original never had or the export still includes. The examples `bundle`, `bundle-restricted`, `redaction` and `review-record-restricted` form one consistent set.

## Decisions made in A1

The plan leaves these open. Each is a choice to review, and each can still change before v1 is frozen.

| Decision | Reason |
| --- | --- |
| `hello`, `ready`, `correction` and `close` are added to the five records of §5. | §5 requires version negotiation, reply limits and a bounded correction; they need messages. |
| v1 proposals have four action kinds. RTL edits are not among them. | Phase A has no RTL track. Adding a kind is a contract change to make with Phase B. |
| A result has an explicit `outcome` enum paired with the rejection class. | §14 G4 asks for one outcome and an optional class per attempt; the pairing makes mislabelled attempts unrepresentable. |
| A reply timeout is classed as `infrastructure`. | §14 G4 has no class for it, and it is not evidence about engineering quality. |
| Money is an integer count of millionths of a declared currency. | Avoids floating-point money in hashed records. |
| Every number is limited to ±(2^53 − 1), whatever its spelling. | RFC 8785 numbers are doubles. Above the bound a double cannot separate neighbouring integers, and its canonical form is an integer literal that a reader limited to exact integers must refuse. One bound for all spellings is the only rule under which accepting, serializing and reading back agree. Any physical quantity fits by choice of unit. |
| A time that was not measured is `null`; a count is never null. | §5 asks for actual resources to be debited. A worker that is lost cannot report its CPU time, and recording zero would understate the cost. Counts are the controller's own and are always known. |
| The exit status is a `status` and a nullable `exit_code`. | §5 lists an exit status. A worker reached over MCP reports a job state and may not expose the process exit code. |
| A development verdict below the task's minimum level qualifies if it carries no score. | §5 permits L0 for screening, diagnosis and pruning. Requiring the minimum level of every verdict would leave no record for those uses. |
| The schema set has a revision number and digest, recorded in `schemas/v1/revision.json`. | While v1 is provisional, a name such as `pilot.result/v1` does not say which schema a stored record was written under. |
| `max_promotions` ≤ `max_proposals` ≤ `max_turns`. | Every promotion follows a proposal and every proposal takes a turn, as in the §16 envelopes. |
| A score needs L1; eligibility alone does not. | §5 allows L0 for screening and requires L1 for rankings. |
| The event digest covers `prev` twice: as raw bytes and as a member. | The raw prefix follows §18; keeping the member in the body costs nothing and removes a special case. |
| Schema `$id` values are URNs. | No domain is assumed for hosting them. |

## Known limitations

- **Standalone validation is not qualification.** See "What standalone validation cannot show". `pilot validate` accepts a verdict that omits required checks; `pilot qualify` does not.
- **Qualification does not open evidence.** It checks that a passing check cites evidence and that the verdict covers the task. Whether the cited objects exist is for `pilot verify`; whether they say what is claimed is for the grader ([`docs/grader.md`](grader.md)).
- **`remaining` is checked by the controller, not the schema.** That an optional budget's member is present exactly when the task sets it is enforced by the controller that writes the observation, and by a test of it.
- **The bundle verifier covers what the exporter writes.** `pilot verify` checks a bundle on disk ([`docs/bundle.md`](bundle.md)). It verifies full intervals of the contract revision it was built with, and it does not check a field a redaction record replaces: the contract allows a segment and a replaced field, and nothing writes either yet.
- **One ledger payload is still open:** `charge`, which no component writes yet. `final_grade` and `export` are defined in revision 7.
- **The grader reaches L1 where the worker can run checks again, and no further.** `pilot grade` writes an L0 verdict from the stored reports, or an L1 verdict when the SiPath worker has run the nominated attempt's checks again on the stored layout ([`docs/grader.md`](grader.md)). A `score` is written only for an eligible L1 verdict of a task with a tolerance report and one cost each of energy, performance and area. L2, a second engine, is not implemented. On IHP SG13G2 the worker cannot run checks again, so every verdict there is L0.
- **The calibration binding is checked by the command, not recorded in the ledger.** `pilot run --calibration` and `pilot resume` check the report against the manifest and keep a copy in the campaign directory. The ledger has no event for it. With the simulated worker the check is optional.
- **A calibration report is checked against the samples it lists, not against the runs behind them.** Validation recomputes every gain, range, resolution and tolerance from the measurements each listed run carries, and refuses a report that states anything else. It does not open the job reports and artifacts those measurements were taken from. Verifying that evidence independently belongs to the grader of A4; the L0 grader does not open a calibration report.
- **A platform profile is built, not stored.** `benchmarks/sky130.py` produces the SKY130 profile from the installed PDK tree, so its digests are those of the files a run reads. `benchmarks/ihp.py` does the same for IHP SG13G2 from PR A4. The profile in the examples still has placeholder digests.
- **Role names are free identifiers.** The role set is fixed per campaign, not by the contract.
- **Timestamps are UTC with a `Z` suffix only**, to at most microsecond precision.
- **`pilot validate` reads one record per `.json` file.** It does not read a ledger stored as NDJSON.
- **Issue messages omit values by design.** The pointer locates the problem; the value has to be read from the record.
