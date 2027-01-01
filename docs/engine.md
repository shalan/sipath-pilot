# Execution engine

This page describes the controller built in PR A2: the loop that runs one episode, how it accounts for cost, how it talks to a policy, and how it recovers from an interruption. Section numbers refer to the [plan](../sipath-pilot-plan.md). The records it reads and writes are defined in [`contracts.md`](contracts.md).

The engine runs no EDA tool and needs no model. In this increment the only worker is a simulation, so a campaign run here proves the harness and says nothing about any design.

## The loop

```text
preflight -> baseline -> observe -> propose -> validate -> reserve
                           ^                                 |
                           |                                 v
                     continue or stop <- visible grade <- execute
stop -> lock nomination
```

One campaign directory holds one episode: one manifest, one seed, one ledger. The independent final grade and the export that follow a nomination in §4 arrive in PR A4.

| Step | What happens | Recorded as |
| --- | --- | --- |
| Freeze | The manifest is validated and stored. The seed is chosen from `measurement.seeds`. | `campaign_frozen` |
| Preflight | The worker's effective environment is compared with the manifest. The policy process is started and must announce the pinned name and build. | `preflight` |
| Baseline | The unmodified design is run once and must pass every required check. | `reservation`, `dispatch`, `completion`, `baseline` |
| Observe | The policy is shown the incumbent's measurements, the reports it may read, the legal actions and what is left of the budget. | `observation` |
| Propose | The reply is stored as received, then classified. | `proposal` or `rejection` |
| Validate | A well-formed proposal is checked against the observation and the budget. | `rejection` if refused |
| Reserve | The attempt, its parent, its key, its lease and its resources are committed. | `reservation` |
| Execute | The worker is asked to run the job, then polled. | `dispatch`, `completion` |
| Grade | The candidate is compared with the incumbent. | `visible_grade` |
| Nominate | The incumbent is locked as the episode's result. | `nomination` |

## State is a function of the ledger

The controller keeps no state beside the ledger. `pilot.controller.state.replay` folds the events into the current state: attempts and their status, the incumbent, the open request, what is charged and what is reserved. The engine chooses its next step from that state alone.

Two things follow.

- **A restart takes the same path.** After an interruption the engine replays the ledger and continues. There is no separate recovery mode to keep in step with the normal one.
- **Replay is not a run.** Replaying reads events only. It calls no worker, asks no policy and needs no object from the store (§4 A4).

The first event, `campaign_frozen`, states the contract revision the ledger is written under (see [Revisions while v1 is provisional](contracts.md#revisions-while-v1-is-provisional)). A controller that implements another revision refuses to continue the ledger and appends nothing. The records already written stay readable and verifiable.

`replay` also refuses a sequence of events that no controller could have written, and names the event. Examples: a completion for an attempt that was never reserved, a second attempt reserved while one is in flight, an incumbent replaced without an improvement, anything after the nomination.

## Persist before dispatch

An event and the new ledger head are committed in one SQLite transaction (§18). A writer that finds the head moved under it fails, so two controllers cannot fork a chain.

The reservation is committed before the worker is called, and it names the lease. A worker runs at most one job per lease: submitting the same lease and specification again returns the job that exists. Before the engine calls the worker for an attempt that is already reserved, it asks the worker what it holds for the lease. Those two rules are why an interruption cannot start a job twice.

Records and replies are kept in a digest-addressed object store beside the ledger. The ledger cites them by digest. An object is verified against its name every time it is read.

## Budgets

Limits come from `task.budgets`. Remaining is the limit, less what has been charged, less what is reserved.

| Resource | Charged when |
| --- | --- |
| Turn | A reply is received, or awaited in vain. This includes a malformed reply, a refused proposal, an answer to a correction, an exact repeat, a timeout and a lost reply. |
| Proposal | A variant is accepted, even if its job later fails. |
| Promotion | The worker reports that the candidate advanced past placement (§16). |
| Trial | A job is started. This includes the baseline and a retry. |
| CPU and wall time | The worker reports them, including for a job that failed or was cancelled. |

A time the worker did not report is not charged, because there is no figure to charge. It is not hidden either: the attempt's result records that time as `null`, meaning a job ran and its cost is unknown. A reported zero stays a zero. The ledger's charge for such an attempt simply has no member for that time.

Every result states all six accounting members. A result that settles a reply without a job states one turn and zeros. `remaining` in an observation states the three budgets every task sets, and a member for each optional budget the task sets. A token budget is reported as the single member `tokens`.

An accepted variant reserves one proposal, one promotion and one trial until its job ends. Time is charged as used and is not reserved, so it can overrun its limit; it is then reported as zero and nothing more is dispatched.

The episode ends with reason `budget` when any limit has nothing left, and with `deadline` when the charged wall time reaches `timeouts.episode_seconds`.

## The policy process

A policy is started as a child process with an empty working directory, a minimal environment that inherits only `PATH`, and three pipes (§5). It is given no path, handle or credential for the worker or the store. Its stderr goes to a log capped at 1 MiB and is never parsed.

- A line longer than `max_reply_bytes` is cut one byte over the limit, which is enough to classify it.
- At most 64 unread lines are held. Past that the pipe fills and the policy blocks.
- A reply that does not arrive within `reply_deadline_seconds` is a timeout. The process and anything it started are killed.
- The process must announce the `name` and `build` the manifest pins. The command line itself is local and is recorded in `preflight` as a digest.

This is isolation by construction of the interface, not a sandbox. See the limitations below.

### Deciding a proposal

A reply is first classified as a proposal or a `format` rejection ([`contracts.md`](contracts.md#classifying-a-reply)). A proposal is then checked in this order, and refused at the first check that fails:

| Check | Code |
| --- | --- |
| It names this campaign. | `policy.unknown_request` |
| Its key is new, or repeats the same content. | `policy.key_reuse_conflict` |
| It answers the open request. | `policy.unknown_request` |
| It speaks for the role that was asked. | `policy.role_mismatch` |
| Its parent is the attempt the observation showed. | `policy.stale_parent` |
| It does not name a protected knob. | `policy.constraint_change` |
| Its action kind is among the legal ones. | `policy.action_not_legal` |
| A read targets a report the observation listed. | `policy.path_not_allowed` |
| A variant's knob is among the legal ones. | `policy.knob_not_allowed` |
| Its value has the knob's type and is within bounds. | `policy.value_out_of_bounds` |
| Every evidence reference was in the observation. | `policy.path_not_allowed` |
| The budget covers the reservation. | `policy.budget_exceeded` |

Every check runs before the reservation, so a refused proposal never reaches a worker.

### Corrections, repeats and losses

- **Correction.** After a rejected reply the policy is sent one `pilot.correction/v1`, if the task allows one and a turn is left to pay for the answer. It carries the code and a pointer and no other text. The attempt before the correction keeps its own result.
- **Exact repeat.** A proposal whose key and content repeat an accepted operation is answered from the ledger. The event records which attempt it repeats, a turn is charged and nothing is dispatched.
- **Timeout or loss.** The turn is charged, the process is killed and the episode ends with reason `protocol_error`. Work accepted before the loss is kept.

## The visible grade

During search a candidate is compared with the incumbent from the reports the worker returned.

1. Every required check must have passed. A check the report omits did not pass.
2. Every cost in `measurement.objective.costs` must be reported once, finite and positive.
3. The gain is the mean of ln(incumbent cost / candidate cost) over those costs (§15.2).
4. A gain above the tolerance is `improved` and replaces the incumbent. A gain below its negative is `regressed`. Anything between is `neutral`.

A candidate that fails step 1 or 2 is `check_failed`, whatever it measured.

**This is a level L0 grade.** It recomputes a verdict from stored reports and reruns nothing. The plan requires an independent L1 regrade before an incumbent update (§5, §15.1); that is the grader of PR A4. Until then an incumbent here is a screening result and must not be ranked or published.

A baseline that fails a required check, or lacks a rankable cost, ends the episode with reason `unqualified_baseline` and no candidate, before any policy turn is spent.

## Failures

| Failure | Action |
| --- | --- |
| Job fails, and the worker confirms it was transient | One retry, as a new attempt under a new lease, linked by `retry_of`. Both histories are kept (§18). |
| Job fails again, or the failure was not transient | Final. The result is `infrastructure_error` and the episode continues. |
| Job runs past `timeouts.step_seconds` | The job is cancelled. The result is `timed_out`. No retry. |
| The worker returns a malformed report | `infrastructure.tool_error`. Nothing in it is used. |
| The worker reports success and a process exit status other than zero | `infrastructure.tool_error`. The report is not graded. |
| The worker no longer knows a job it was given | `infrastructure.worker_lost`, then the one retry. |
| The worker cannot be reached | The run stops and leaves the ledger as it is. Resume continues from there. The engine does not guess. |
| The baseline cannot be run | The episode ends with reason `infrastructure` and no candidate. |

What a failed or cancelled job used is still charged.

Each result records what became of its job in `execution`:

| Situation | `execution.status` | `exit_code` |
| --- | --- | --- |
| A reply was settled without a job, or the work was never handed over | `not_dispatched` | `null` |
| The job finished and its report was graded | `succeeded` | As reported, else `null` |
| The job failed | `failed` | As reported, else `null` |
| The job finished and its report could not be used | `succeeded` | As reported, else `null` |
| The job ran past the step timeout | `timed_out` | As reported, else `null` |
| The job was cancelled | `cancelled` | As reported, else `null` |
| The worker no longer knows the job | `lost` | `null` |
| The work was set aside on recovery | `quarantined` | As reported, else `null` |

A reply timeout and a step timeout are separate codes: `infrastructure.policy_timeout` has no job, `infrastructure.step_timeout` has one.

## Recovery

`pilot resume` replays the ledger, repeats the preflight and then settles whatever an earlier process left open.

| State found | Action | Recorded as |
| --- | --- | --- |
| Environment differs from the manifest | Refuse. Name the fields that differ, never their values. | `preflight` with `ok` false |
| Reserved, and the worker holds nothing for the lease | Dispatch now. | `reconciliation` `not_dispatched`, `dispatch` |
| Reserved, and the worker holds the job | Adopt it. | `reconciliation` `reattached` or `collected` |
| Dispatched, and the worker holds the same job | Adopt it. | `reconciliation` `reattached` or `collected` |
| The worker holds a different specification, or has lost a dispatched job | Set the work aside. It is charged and never run again. | `reconciliation` `quarantined`, `completion` |
| A cancellation was recorded and the job not yet ended | Finish cancelling. | `completion` |
| A request is open with no reply recorded | The policy that was asked is gone. Charge the turn and ask again under a new request. | `rejection` `infrastructure.policy_lost` |
| A proposal was recorded and not yet decided | Decide it now, under its key. | `reservation`, `completion` or `rejection` |

`tests/test_recovery.py` interrupts a reference campaign at every event, once before the event is written and once after, and requires each run to recover with no attempt reaching the worker twice. It also kills a real controller process mid-job and resumes it from the command line.

## Commands

```text
pilot run MANIFEST --dir DIR [--seed N] [--worker-config FILE] -- POLICY ...
pilot resume DIR
pilot inspect DIR [--events] [--format json]
pilot cancel DIR
pilot conformance [--deadline SECONDS] -- POLICY ...
```

| Command | Exit status |
| --- | --- |
| `run`, `resume` | 0 nominated, 1 invalid manifest or ledger, 2 usage, 3 refused at preflight, 4 stopped and resumable, 130 interrupted |
| `inspect` | 0 the chain verifies and replays, 1 it does not |
| `conformance` | 0 every probe passed, 1 at least one failed |

Interrupting `run` leaves the campaign resumable. `pilot cancel` is the permanent stop: the running job is cancelled and the incumbent is nominated with reason `cancelled`.

The policy command follows `--`. Its program and any argument that names an existing file are made absolute, because the policy runs in its own directory. The command is saved in `DIR/run.json` so that `resume` needs no arguments.

## Policy conformance

`pilot conformance` starts a policy command several times and probes its side of the protocol. It needs no worker and no campaign, so a policy can be qualified before it is integrated.

| Probe | The policy must |
| --- | --- |
| Negotiates a protocol version | Answer `hello` with a conforming `ready` that selects an offered version. |
| Refuses an unknown protocol version | Not answer `ready` when offered only a version it cannot implement. |
| Answers each request with an allowed proposal | Reply within the deadline with a proposal that passes every check above, under a new key each time. |
| Answers a correction for the same request | Reply again for the same request, under a new key if the content changed. |
| Keeps to the legal actions | Not propose a variant when only stop and abstain are legal. |
| Exits when the session is closed | Exit with status 0 after `close`. |
| Exits when its input ends | Exit on its own when stdin closes. |

The scripted and grid policies in [`policies`](../policies) both pass. The tests also run the suite against deliberately broken policies and require the right probes to fail.

How the controller treats a broken policy is a separate matter, tested against the controller with a fault-injection driver. The table in §5 of the plan maps to `tests/test_engine.py`:

| Test stimulus in the plan | Tests |
| --- | --- |
| Invalid JSON or shape | `test_invalid_json_is_a_format_rejection_with_one_bounded_correction`, `test_every_malformed_reply_is_a_format_rejection`, `test_only_one_correction_is_allowed_per_request` |
| Stale parent or forbidden edit | `test_a_forbidden_proposal_is_rejected_before_any_dispatch` |
| Duplicate or changed payload | `test_an_exact_repeat_is_dispatched_once_and_answered_from_the_ledger`, `test_a_reused_key_with_changed_content_is_rejected` |
| Timeout or lost response | `test_a_silent_policy_is_charged_the_turn_and_the_episode_ends`, `test_a_policy_that_exits_mid_episode_is_a_protocol_loss`, and the recovery tests |

## The simulated worker

`pilot.workers.sim` implements the worker interface without running anything. A job's measurements are a fixed function of its knob settings and seed: a smooth bowl around a configured optimum, with optional seeded noise. Its state lives in a directory, so it outlives the controller as a real job server would.

It can be told to misbehave for a named attempt: fail, hang, fail a check, lose a submit reply, forget a job, return a malformed report, report success with a failing exit status, leave a time unreported or hold the wrong specification. The header of [`sim.py`](../src/pilot/workers/sim.py) lists the settings.

The SiPath MCP worker of PR A3 implements the same interface: `environment`, `lookup`, `submit`, `poll`, `cancel` and `read`.

## Decisions made in A2

The plan leaves these open. Each is a choice to review.

| Decision | Reason |
| --- | --- |
| One campaign directory holds one episode. The seed is recorded in `campaign_frozen`. | An episode pairs a policy, fixture, seed and budget (§16). One ledger per episode keeps every cost attributable. |
| The controller's state is recomputed from the ledger and stored nowhere else. | Two stores can disagree after a crash. One cannot. |
| A turn is charged for every reply, including repeats, timeouts and answers to corrections. | §5 requires actual resources to be debited, and §14 G1 charges a correction within the turn limit. |
| Reservations hold counts only. Time is charged as used. | A job's time is not known in advance. |
| The one retry is reserved even when a count limit is already reached. | §18 fixes the retry rule. It is bounded at one per attempt. |
| A policy timeout or loss ends the episode, with the turn charged. | §5 says to terminate on protocol loss. Restarting a policy mid-episode would give it a second start, so a policy that exhausts its deadline gets no free retry. |
| After a controller restart, a request with no recorded reply is charged and asked again. | The loss was the controller's. The turn was still spent. |
| An unqualified baseline ends the episode. | §15.2 scores every arm against a qualified baseline. There is nothing to compare with. |
| `episode_seconds` limits charged wall time, not elapsed time. The step timer restarts when a job is adopted. | Time the controller spent stopped is not the episode's cost, and it makes a resumed run deterministic. |
| An exact repeat costs a turn and has no result record of its own. | §4 A2 says it retrieves the stored state. |
| Evidence references must come from the observation. | §5 asks for IDs to be resolved. An unresolvable citation is not evidence. |
| Knob names in protected namespaces are refused as `policy.constraint_change`. | §14 G4 counts changed constraints among policy rejections; this gives them their own code. |
| Interrupting `run` is resumable. Cancelling is a separate command. | Stopping a process and ending a campaign are different intentions. |
| The policy command is local; the manifest pins the name and build. | A path is not portable. The handshake checks the identity, and the ledger keeps the command's digest. |
| An unreachable worker stops the run. | Not knowing whether a job exists is not grounds to start another (§4 A4). |
| Quarantined work is charged and never rerun. | §4 A4: ambiguous work stays aside until identities agree. |
| A ledger is continued only by a build of the same contract revision. | While v1 is provisional, two revisions can disagree about what a record means. Migrating a ledger is not attempted. |
| An unreported time is `null` in the result and absent from the charge. | Zero would understate the cost, and a guess would not be a measurement. |

## Known limitations

- **Simulated worker only.** Nothing here runs SiPath. That is PR A3.
- **The visible grade is L0.** There is no independent regrade, no final grade, no export and no `pilot verify`. That is PR A4.
- **No sandbox.** A policy runs with the operator's privileges. The operating system does not stop it opening files or sockets. Phase A policies are local scripts that need neither. Confining a model-backed policy to a brokered endpoint is later work.
- **POSIX only.** Process groups and signals are used to end a policy. Linux and macOS are tested; Windows is not supported.
- **One attempt at a time.** Parallel forks (§4 A2) are not implemented. The manifest's worker count is recorded and not used.
- **One trial per variant.** A proposal's `max_trials` is validated and not yet used to run more than one.
- **A restarted policy starts from nothing.** After a controller restart the policy process is new and has no memory of the episode. The replay, Optuna, human and Pi adapters named in §5 are not part of this increment.
- **Single writer by detection.** A second controller on the same directory fails at its first append after the other one wrote. It is not prevented from starting. The lease rule still keeps a job from running twice.
- **The tolerance is a manifest value.** It is not yet tied to a calibration report (PR A3).
- **Token and spend accounting is unused.** The fields exist and stay at zero without a model.
- **An unknown time is not charged.** If a worker reports no CPU or wall time, the time budgets cannot count it. The result shows the gap as `null`. Whether a real worker can leave a time unreported is settled with the SiPath worker in PR A3.
- **No migration between contract revisions.** A ledger written under an earlier revision can be read and verified, and cannot be resumed by a later build.
- **The job report has no schema.** Its shape is checked in code until the SiPath worker fixes it.
