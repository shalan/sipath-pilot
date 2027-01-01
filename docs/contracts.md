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

## Validation

A record passes three stages in order. A later stage runs only if the earlier ones pass.

1. **Parse.** The text must be one unambiguous JSON value. Duplicate keys, `NaN` and `Infinity`, numbers that overflow a double, integers beyond ±(2^53 − 1), unpaired surrogates and invalid UTF-8 are refused.
2. **Schema.** The record must conform to the JSON Schema (Draft 2020-12) for its contract. Unknown contracts and unknown members are refused.
3. **Semantic.** Rules across members that a schema cannot express, listed under each contract below.

Each problem is reported as a stage, a code, a JSON Pointer and a message. Messages name fields and rules and never repeat a value from the record, so a report about a private campaign can be logged.

## Identity and digests

A digest is written `sha256:` followed by 64 lower-case hex digits.

A record's digest is the SHA-256 of its canonical form under [RFC 8785](https://www.rfc-editor.org/rfc/rfc8785). Member order, whitespace and number spelling therefore do not change it: `1`, `1.0` and `1e0` are the same value. The implementation is the `rfc8785` package, pinned by the RFC's own vectors in `tests/test_canonical.py`.

The digest of the frozen campaign manifest identifies the campaign. Every ledger event, every verdict and the session's `hello` message carry it.

## Versioning

- A contract name ends in its major version, such as `/v1`. A reader refuses a name it does not know.
- Any change that a strict reader could notice is a new major version: a new member, a new enum value or a tighter rule. There are no minor versions, because unknown members are refused.
- The policy wire protocol has its own version, `pilot.policy/v1`. The controller offers versions in `hello`; the policy picks one in `ready`.
- **The v1 contracts are provisional until the Phase A acceptance report.** PRs A2 to A4 may amend them without a version change. After acceptance they are frozen.

## Campaign manifest

`pilot.campaign/v1` freezes everything that can change a result.

| Member | Content |
| --- | --- |
| `task` | The embedded `pilot.task/v1`. |
| `platform` | The embedded `pilot.platform/v1`. |
| `execution` | The embedded `pilot.execution/v1`, with `recorded` set to `declared`. |
| `measurement` | Seeds, scorer revision, reporting resolution per metric, timeouts and verification scope. |
| `policy` | Policy name, kind, build and protocols. A model-backed policy adds its provider, revision, sampling settings and whether constrained sampling is available and requested. |
| `permissions` | Policy network access: `none`, or `broker` with the approved endpoints. |

Semantic rules:

- The task's `campaign`, `platform` and `execution_profile` must name the manifest, the embedded platform and the embedded execution profile.
- Every knob in `task.allowed_edits.knobs` must be defined by the platform.
- Names are unique among clocks, checks, corners, libraries, knobs and images.
- A numeric knob needs `min` ≤ `max`; an integer knob needs whole bounds.
- `max_promotions` ≤ `max_proposals` ≤ `max_turns`.
- A step timeout cannot exceed the episode timeout.
- A model-backed policy needs brokered network access.
- If the host and container architectures differ, `emulated` must be true.

### What the task withholds

The task carries the held-out workload as an ID only and the grader's references as the opaque `grading_reference`. It has no member for the grading SDC or the private testbench, so a manifest cannot leak them (§2).

### Refusing resume

When a worker starts it records a `pilot.execution/v1` with `recorded` set to `effective`. `execution_mismatch(declared, effective)` returns the JSON Pointers that differ, ignoring `recorded`, and no values. Any difference means the campaign must not resume on that worker (§4 A1). Enforcing this is the controller's job in A2 and A4.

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

Whether a well-formed proposal is *allowed* is a separate, later decision against the observation and the manifest. Those `policy.*` codes are listed in the common schema; the checks themselves arrive with the controller in A2.

### Correction

A correction carries a rejection class, a code, an optional JSON Pointer into the policy's own reply, and the number of corrections left. It has no free-text member, so it cannot carry hidden data back to a policy.

## Result

Each attempt has one `outcome` and, when it failed, one `rejection_class` (§14 G4). The schema enforces the pairing:

| Outcome | Rejection class |
| --- | --- |
| `improved`, `neutral`, `pruned`, `read`, `stopped`, `abstained`, `cancelled` | none |
| `rejected_format` | `format` |
| `rejected_policy` | `policy` |
| `regressed`, `check_failed` | `engineering` |
| `infrastructure_error`, `timed_out` | `infrastructure` |

`rejection_code` is optional and must belong to the stated class. `costs` records everything the attempt was charged, including a rejected or stale reply. `retry_of` links a retry to the attempt it repeats. `sampling.constrained` records whether provider-side constrained sampling was in effect, or null when that could not be confirmed (§14 G1).

## Verdict

A verdict lists every check with the level that was `requested`, the level `achieved`, and a `status` of `pass`, `fail`, `inconclusive`, `missing` or `excluded`. Levels are those of §5: L0 recomputes from stored reports, L1 reruns the checks in a clean process against grader-owned references, L2 repeats them with a second engine.

`scope` is `development` or `final`. A development grade uses visible references during search. A final grade uses private references after the nomination is locked.

Semantic rules:

- `level` is the lowest level achieved across the required checks, or null if a required check did not run.
- A candidate is `eligible` only if every required check passed at or above its requested level. A failed, inconclusive, missing or excluded required check blocks eligibility.
- An `excluded` check must have an entry in `exclusions`, and an exclusion must name a check. An exclusion is never a pass.
- A check that ran has an achieved level; one that did not has none.
- A `score` requires eligibility and an aggregate level of L1 or higher. An L0 verdict may be eligible for screening but cannot be ranked (§15.1).
- Each `log_ratio` must equal ln(baseline / candidate), `log_gain` the mean of the three, and `gain` its exponential (§15.2). The 10 ns example of §15 is a shipped example and a test.

## Ledger

`pilot.ledger-event/v1` is one transition. Its `digest` is defined as:

```text
digest = SHA-256( raw32(prev) || canonical(event without its digest member) )
```

`prev` is the previous event's digest. The first event of a campaign uses 32 zero bytes. The hashed body includes `sequence`, `campaign`, `event` and `prev` itself.

`verify_chain` walks an ordered run of events and returns the first fault: `sequence` (a gap, repeat or reordering), `campaign`, `prev` (a broken link) or `digest` (changed content). A segment is verified from its retained predecessor digest.

A clean chain shows internal consistency only. It cannot show that the tail was dropped or that the whole chain was rewritten; tests demonstrate both. That needs the review record.

## Bundle

`pilot.bundle/v1` is the index of an export. It lists the manifest, the ledger interval with its bounds and head, the selected candidate and its lineage, the verdicts, and every cited artifact with its digest, length and role.

- An artifact is either included, with a `path`, or `withheld`, with a reason. A withheld object is unverified.
- `ledger.interval` is `full` or `segment`. A full interval starts at sequence 0 from the genesis value. Claims about total cost, discarded attempts or winner selection need a full interval.
- `inventory` is the canonical digest of the index with the `inventory` member removed, so it binds every other member.

`pilot.review-record/v1` holds the manifest digest, the ledger bounds and head, the event count and the inventory digest, and is kept outside the bundle under separate control. `anchor_mismatch(bundle, review)` lists the members that differ.

`pilot.redaction/v1` lists each field and artifact replaced in a restricted export, with the replacement and the reason, and binds the redacted inventory to the original one. It never carries the private value.

## Decisions made in A1

The plan leaves these open. Each is a choice to review, and each can still change before v1 is frozen.

| Decision | Reason |
| --- | --- |
| `hello`, `ready`, `correction` and `close` are added to the five records of §5. | §5 requires version negotiation, reply limits and a bounded correction; they need messages. |
| v1 proposals have four action kinds. RTL edits are not among them. | Phase A has no RTL track. Adding a kind is a contract change to make with Phase B. |
| A result has an explicit `outcome` enum paired with the rejection class. | §14 G4 asks for one outcome and an optional class per attempt; the pairing makes mislabelled attempts unrepresentable. |
| A reply timeout is classed as `infrastructure`. | §14 G4 has no class for it, and it is not evidence about engineering quality. |
| Money is an integer count of millionths of a declared currency. | Avoids floating-point money in hashed records. |
| Integers are limited to ±(2^53 − 1). | RFC 8785 numbers are doubles; a larger integer has no exact canonical form. |
| `max_promotions` ≤ `max_proposals` ≤ `max_turns`. | Every promotion follows a proposal and every proposal takes a turn, as in the §16 envelopes. |
| A score needs L1; eligibility alone does not. | §5 allows L0 for screening and requires L1 for rankings. |
| The event digest covers `prev` twice: as raw bytes and as a member. | The raw prefix follows §18; keeping the member in the body costs nothing and removes a special case. |
| Schema `$id` values are URNs. | No domain is assumed for hosting them. |

## Known limitations

- **No policy checks on a proposal.** A1 decides whether a reply is well formed. Stale parents, knob bounds, forbidden paths, key reuse and budgets are checked by the controller in A2.
- **No bundle verifier.** `verify_chain`, `inventory_digest` and `anchor_mismatch` are the building blocks. Walking a bundle on disk and checking artifact bytes is `pilot verify` in A4.
- **The ledger `kind` list and `payload` are provisional.** The payload is an open object until the ledger is built in A2.
- **No calibration report contract.** The task cites the tolerance report by digest. Its schema arrives with the noise measurement in A3.
- **No real platform profile.** The profile in the examples has placeholder digests. Real SKY130 and IHP profiles arrive in A3 and A4.
- **Role names are free identifiers.** The role set is fixed per campaign, not by the contract.
- **Timestamps are UTC with a `Z` suffix only**, to at most microsecond precision.
- **`pilot validate` reads one record per `.json` file.** It does not read a ledger stored as NDJSON.
- **Issue messages omit values by design.** The pointer locates the problem; the value has to be read from the record.
