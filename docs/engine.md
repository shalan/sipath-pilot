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

One campaign directory holds one episode: one manifest, one seed, one ledger. The independent final grade and the export that follow a nomination in §4 are commands of their own: `pilot grade` ([`docs/grader.md`](grader.md)) and `pilot export` ([`docs/bundle.md`](bundle.md)).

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

`replay` also refuses a sequence of events that no controller could have written, and names the event. Examples: a completion for an attempt that was never reserved, a second attempt reserved while one is in flight, a completion that names a job other than the one dispatched, a success recorded after a cancellation, a key carried by two different proposals, a request sent after the policy was lost, an incumbent replaced without an improvement, a nomination while a candidate awaits its grade or an accepted proposal is unsettled, anything after the nomination but its final grade and its exports. Those two have an order of their own, which [the contracts guide](contracts.md#after-the-nomination-revision-7) gives.

## Persist before dispatch

An event and the new ledger head are committed in one SQLite transaction (§18). A writer that finds the head moved under it fails, so two controllers cannot fork a chain.

The reservation is committed before the worker is called, and it names the lease. A worker runs at most one job per lease: submitting the same lease and specification again returns the job that exists. Before the engine calls the worker for an attempt that is already reserved, it asks the worker what it holds for the lease. Those two rules are why an interruption cannot start a job twice.

Every answer from the worker is checked against the attempt before anything in it is used: see [Worker identity](#worker-identity).

Records and replies are kept in a digest-addressed object store beside the ledger. The ledger cites them by digest. An object is verified against its name every time it is read.

## Budgets

Limits come from `task.budgets`. Remaining is the limit, less what has been charged, less what is reserved.

| Resource | Charged when |
| --- | --- |
| Turn | A reply is received, or awaited in vain. This includes a malformed reply, a refused proposal, an answer to a correction, an exact repeat, a timeout and a lost reply. |
| Proposal | A variant is accepted, even if its job later fails. |
| Promotion | The worker reports that the candidate advanced past placement (§16). |
| Trial | A job is started, or may have been. This includes the baseline, a retry and work set aside because the worker's answer could not be trusted. Work withdrawn before it reached the worker is charged no trial. |
| CPU and wall time | The worker reports them, including for a job that failed or was cancelled. |

A time the worker did not report is not charged, because there is no figure to charge. It is not hidden either: the attempt's result records that time as `null`, meaning a job ran and its cost is unknown. A reported zero stays a zero. The ledger's charge for such an attempt simply has no member for that time.

Every result states all six accounting members. A result that settles a reply without a job states one turn and zeros. `remaining` in an observation states the three budgets every task sets, and a member for each optional budget the task sets. A token budget is reported as the single member `tokens`.

An accepted variant reserves one proposal, one promotion and one trial until its job ends. Time is charged as used and is not reserved, so it can overrun its limit; it is then reported as zero and nothing more is dispatched.

The episode ends with reason `budget` when any limit has nothing left, and with `deadline` when the charged wall time reaches `timeouts.episode_seconds`.

### Two clocks

| Limit | Measures | Clock |
| --- | --- | --- |
| `budgets.max_wall_seconds`, `budgets.max_cpu_seconds` | What the jobs used, as the worker reports it. | Charged time. |
| `timeouts.episode_seconds` | The same charged wall time, as a ceiling on the episode. | Charged time. |
| `timeouts.step_seconds` | How long the controller has waited for one job since it started or adopted it. | Elapsed time. |
| `limits.reply_deadline_seconds` | How long the controller has waited for one reply. | Elapsed time. |

Charged time does not advance while the controller is stopped, so an interrupted run and an uninterrupted one spend the same. Elapsed deadlines bound a single wait and are never added to a budget. No limit here is a wall-clock date: the `deadline` shown in an observation is advisory.

**In time.** The controller cannot see when a job ended. It knows what the worker answered and when it asked. The step deadline is therefore applied to the asking: a job ended in time if an answer says it ended and the poll that returned the answer was sent no later than the poll sent when the deadline is reached. That poll is due at the same moment whatever the poll interval. Every wait between two polls, and every wait before a failed poll is repeated, is cut to the time that is left of the step, so the controller never asks to sleep past the deadline and never steps over it. What a controller asks for is not what it gets, so it also reads the clock before every poll, the first of a step and each repeat of a failed one, and sends the poll only while the clock reads no more than a quarter of a second past the deadline. The allowance is there because a real clock never returns from a wait at the instant it was asked to: a sleep ends a little late, so without it the poll due at the deadline would never be sent and a job that ended in its last interval would always time out. It is a bound and not a second deadline. From the deadline on at most one poll is sent, and a controller that wakes later than that sends none: the step is overdue whatever the job did meanwhile, also if it had ended long before. If the answer to the last poll says the job ended, the attempt is settled as the job ended. If it says the job is still running, if the worker does not answer, or if no poll could be sent, the `cancellation` is recorded with reason `deadline`. From then on no answer makes the attempt anything but `timed_out`: not the answer to the cancel request, not a later poll and not the `lookup` of a restarted controller, even where it reports a clean success. A worker that is silent up to the deadline is treated the same way, and not as a worker that stopped answering, because stopping there would give the job a new step. The time a worker takes to answer is not measured apart: the answer to a poll sent in time counts however long it took, and a `running` answer that arrives after the deadline ends the step at once. A final answer from `submit` or `lookup` is in time by the same rule, because the controller had not waited for that job yet. For the same reason a job adopted after a restart is given a whole step from its adoption: the wait of a process that no longer exists is not in the ledger.

### A retry draws on the same budget

A retry is a job like any other. When a job fails in a way the worker confirms was transient, the controller decides at that moment, from the budget as it stands with that job's use charged, whether one retry is covered:

- a trial is left, and for a variant a promotion;
- `max_cpu_seconds` and `max_wall_seconds`, where the task sets them, are not spent;
- the charged wall time is below `timeouts.episode_seconds`.

If any of these fails, there is no retry. The completion records the limit in `no_retry`, so a restarted controller does not decide again, and the failure stands as final. No limit is exceeded for the sake of a retry. A baseline that cannot be retried ends the episode with reason `budget` or `deadline`, which says why no baseline exists.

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
| Its key is new to the campaign, or it is the same proposal again. | `policy.key_reuse_conflict` |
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

**One key, one proposal.** The controller remembers the digest of the first proposal received under each key, whatever its kind and whether it was accepted or refused. A different proposal under that key is refused, so a key cannot be spent on a read and then reused for a variant, and a corrected proposal needs a new key. This is the rule the conformance suite asks of a policy.

**One decision, live or restored.** A proposal is decided from the stored copy, which is the canonical form. A choice knob compares numbers by value, so `1` and `1.0` are the same choice whether the proposal is decided when it arrives or after a restart.

### Reads

A read is performed when it is accepted, not when the next observation is built.

| What the worker does | Recorded as | The policy sees |
| --- | --- | --- |
| Returns the text | `completion` `succeeded`, citing the stored text by digest. At most 65,536 characters are kept; `truncated` says whether more existed. | The text, in the next observation. It is read from the store, so a restart shows the same text and does not ask the worker again. |
| Fails, or returns something that is not text | `completion` `failed` with `infrastructure.tool_error`. The result is `infrastructure_error`. | No `read` member. `last` carries the outcome and the code. |
| Cannot be reached | Nothing. The run stops with the accepted proposal pending. | Nothing yet. Resume settles the same proposal. |

The turn is charged in every case: the reply was received.

### Corrections, repeats and losses

- **Correction.** After a rejected reply the policy is sent one `pilot.correction/v1`, if the task allows one and a turn is left to pay for the answer. It carries the code and a pointer and no other text. The attempt before the correction keeps its own result.
- **Exact repeat.** A proposal whose key and content repeat an accepted operation, of any kind, is answered from the ledger. The event records which attempt it repeats, a turn is charged and nothing is dispatched.
- **Timeout or loss.** The turn is charged, the process is killed and the episode ends with reason `protocol_error`. Work accepted before the loss is kept. The rejection is recorded with `fatal: true`, and that is what ends the episode: a controller restarted between the rejection and the nomination sends no further request, charges no further turn and goes straight to the nomination.
- **Request lost by the controller.** If the controller stops while a request is open, the policy that was asked is gone. On resume the turn is charged (`infrastructure.policy_lost`, `fatal: false`) and the question is asked again under a new request. The new `observation` event names the request it replaces in `reissue_of`, so the lineage is in the ledger. Each reissue costs a turn, so `max_turns` bounds how often it can happen; there is no separate allowance. A reissue delivers what the lost request delivered: if that request carried the text of a `read`, the replacement carries the same target, text and truncation flag, taken from the store and not fetched again. Everything else in it is its own: the request identifier, the deadline, the remaining budget after the lost turn. This holds across any number of interruptions. The request after an answered one carries no read unless that answer was itself a read.

### Closing the session

When a session ends, for any reason, nothing of the policy is left behind. The controller waits for the policy to exit without collecting its exit status, so the process group still exists, signals the whole group once, and only then collects the status. Helpers the policy started are ended with it, including when the policy exited by itself first. The reader threads are stopped and joined, and the pipes closed. Where the platform cannot wait without collecting the status, the group is signalled immediately after the exit is observed.

## The visible grade

During search a candidate is compared with the incumbent from the reports the worker returned.

1. Every required check must have passed. A check the report omits did not pass. A check reported for several corners or modes passes only if every one of them passes.
2. Every cost in `measurement.objective.costs` must be reported exactly once under the declared conditions, in a unit that converts to the declared unit, finite and positive. A cost that is not is named in `failed_checks` as `objective.<metric>`, once per metric: an objective may ask for one metric under two conditions, and a report with neither is short of one metric. A blocker is named once in all: a required check that is itself called `objective.<metric>` and the missing metric share the one entry.
3. The gain is the mean of ln(incumbent cost / candidate cost) over those costs, each compared in its declared unit (§15.2).
4. A gain above the tolerance is `improved` and replaces the incumbent. A gain below its negative is `regressed`. Anything between is `neutral`.

A candidate that fails step 1 or 2 is `check_failed`, whatever it measured.

**Identity in a report.** A check is identified by its name, corner and mode. A measurement is identified by its name, corner, mode and workload. A report that states one identity twice is malformed, whichever statement comes first: it is refused as `infrastructure.tool_error` and nothing in it is used.

**Units.** A cost in the manifest states its metric, its unit and the conditions it is taken under. A measurement is that cost only if its name and conditions match exactly; an absent condition matches only an absent condition. Its value is converted to the declared unit before any comparison, using the closed tables in [`pilot/units.py`](../src/pilot/units.py) (time, energy, power, area). A unit outside those tables equals only itself. A value that cannot be converted is not a cost, and the candidate is `check_failed` with `objective.<metric>` named. So 0.5 nJ against 1 pJ is a regression by a factor of 500, not an improvement.

**This is a level L0 grade.** It recomputes a verdict from stored reports and reruns nothing. The plan requires an independent L1 regrade before an incumbent update (§5, §15.1), and nothing reruns a check yet: the grader of PR A4 grades the nomination independently, at L0 so far ([`docs/grader.md`](grader.md)). Until an L1 grader exists an incumbent here is a screening result and must not be ranked or published.

A baseline that fails a required check, or lacks a rankable cost, ends the episode with reason `unqualified_baseline` and no candidate, before any policy turn is spent.

## Failures

| Failure | Action |
| --- | --- |
| Job fails, and the worker confirms it was transient | One retry, as a new attempt under a new lease, linked by `retry_of`. Both histories are kept (§18). |
| Job fails again, or the failure was not transient | Final. The result is `infrastructure_error` and the episode continues. |
| Job runs past `timeouts.step_seconds` | The job is cancelled. The result is `timed_out`. No retry. Whether a job ran past it does not depend on the poll interval: see [In time](#two-clocks). |
| The worker ends the job on a limit of its own and reports `infrastructure.step_timeout` | The result is `timed_out` with that code and `execution.status` `timed_out`, as if the controller had cancelled it. No retry. |
| The worker reports a failure with no code, or with a code other than `infrastructure.tool_error` and `infrastructure.worker_lost` | The job failed all the same. The result is `infrastructure_error` with `infrastructure.tool_error`. Whether it is retried depends, as for any failure, on whether the worker said it was transient. The trial and the reported times are charged. |
| The worker reports success with a clean exit, or with no exit status, and a report that is malformed or from which no valid result or observation can be built | `infrastructure.tool_error`, final. Nothing in it is used, and it is not retried, because running the job again would give the same report. This is decided before success is recorded, so such a report can never leave the campaign unable to continue. |
| The worker reports success and a process exit status from 1 to 255, or a negative one that names a signal (-1 to -64) | `infrastructure.tool_error`. The report is not graded and not looked at: the exit is judged first, so it makes no difference whether a report came with it, or a usable one. A process that was killed owes none. It is a failed job like any other: if the worker called it transient, it gets the one retry, under the same budget rule. |
| The worker reports success and an exit status that is none: not an integer, above 255 or below -64 | The answer is malformed, and the attempt is quarantined with reason `malformed_status`. See [Worker identity](#worker-identity). |
| The worker no longer knows a job it was given | `infrastructure.worker_lost`, then the one retry. |
| The worker cannot be reached | The run stops and leaves the ledger as it is. Resume continues from there. The engine does not guess. A poll is repeated up to three times, and only while the step deadline of the job lies ahead. Once it is reached the job is overdue instead: the `cancellation` is recorded before the run stops, so the resumed run finishes a timeout and does not start a new step. See [In time](#two-clocks). |
| The worker's answer does not belong to the attempt | The attempt is quarantined. See [Worker identity](#worker-identity). |
| The baseline cannot be run | The episode ends with reason `infrastructure` and no candidate. |

What a failed or cancelled job used is still charged.

Each result records what became of its job in `execution`:

| Situation | `execution.status` | `exit_code` |
| --- | --- | --- |
| A reply was settled without a job, or the work was never handed over | `not_dispatched` | `null` |
| The job finished and its report was graded | `succeeded` | `0` if reported, else `null` |
| The job failed | `failed` | A reported status from 1 to 255, else `null` |
| The job reported success with a clean or unreported exit, and its report could not be used | `succeeded`, under the outcome `infrastructure_error` | `0` if reported, else `null` |
| The job ran past the step timeout | `timed_out` | A reported status from 0 to 255, else `null` |
| The job was cancelled | `cancelled` | A reported status from 0 to 255, else `null` |
| The worker no longer knows the job | `lost` | `null` |
| The work was set aside because the worker's answer could not be attributed to the attempt | `quarantined` | `null`, always, also when the answer carried an exit status |

The table says what a result holds. How each reported value becomes the recorded one is under [Exit status](#failures) below, and the two agree: a quarantined attempt has no exit status because nothing the worker said is used for it, and that includes a status the answer carried.

A reply timeout and a step timeout are separate codes: `infrastructure.policy_timeout` has no job, `infrastructure.step_timeout` has one.

**Exit status.** A worker that cannot know the exit status of a job reports none, and a job with none can succeed. A status that is reported is evidence and is classified before anything else is done with it:

| Reported | Meaning | Recorded `exit_code` |
| --- | --- | --- |
| nothing | Unknown. Supported. | `null` |
| `0` | Clean exit. | `0` |
| `1` to `255` | The process exited with an error. The job did not succeed. | As reported |
| `-1` to `-64` | The process was ended by that signal. The job did not succeed. | `null`: a result holds exit statuses, and a signal is not one. The status is `failed`. |
| anything else | Not an exit status. A success that carries it is not used. | `null`, status `quarantined` |

The classification decides something only for a job the worker calls succeeded. For a job that failed, was cancelled or is still running, the exit status changes nothing, and the attempt settles as its state says. A failed job with a status of 256 is a failed job, retried if the worker called the failure transient.

What is recorded of an exit status depends on how the attempt ended, because a result cannot state every combination:

| `execution.status` | Recorded `exit_code` |
| --- | --- |
| `failed` | A reported status from 1 to 255, as reported. Anything else is `null`: nothing reported, a signal, a value that is no exit status, and also a reported `0`. A result says that a failed job did not exit cleanly, so `pilot.result/v1` excludes `0` for `failed`, and a worker that calls a job failed and reports a clean exit has its exit status recorded as unknown. The failure itself stands. |
| `timed_out`, `cancelled` | A reported status from 0 to 255, as reported. Anything else is `null`. |
| `succeeded` | `0` or `null`. A success with any other status is not recorded as one. |
| `lost` | `null`, always. The worker no longer knows the job, or says that it lost it (`infrastructure.worker_lost`), so no exit status is taken from it. This is a status of its own, not a `failed` job with a missing exit status. |
| `quarantined`, `not_dispatched` | `null`. Nothing the worker said is used, or nothing ran. |

**One final answer ends a job.** Every answer of the worker is checked for its identity, and an answer that says the job ended is the job's end, whichever call returned it: `submit`, the `lookup` after a lost reply to `submit`, the `lookup` of a restarted controller, or `poll`. The controller records it with the same exit, timeout, charge and retry handling in every case, and does not ask again. A worker owes no second answer about a job it has reported finished, and a second answer could only lose the first or contradict it: a completed improvement would be recorded as lost, or a reported failure replaced by a later clean one. What the ledger already holds still decides first. A recorded cancellation makes the ended job `cancelled` or `timed_out` and never a success, a recorded quarantine stays one, and a stop signal that was never recorded discards no job that had already ended: the job is recorded as it ended and the episode is then nominated as `cancelled`.

### Cancellation

A job is cancelled for one of two reasons: it ran past `step_seconds`, or the operator cancelled the campaign. Either way the `cancellation` event is written first, and the attempt then stays in flight until the worker confirms the job has stopped.

| The worker answers | Action |
| --- | --- |
| A final state | The attempt is completed (`timed_out` or `cancelled`) and what the job used is charged. |
| Still running | The controller polls, up to 20 times. If the job is still running it stops, leaving the campaign open. |
| Nothing: it cannot be reached | The controller stops, leaving the campaign open. |
| It does not know the job | The attempt is quarantined with reason `unknown_job`. |
| An answer about another job | The attempt is quarantined. |

If a restarted controller's `lookup` already says the job has ended, that answer is the confirmation, and the worker is not asked to cancel a job it no longer runs.

An open campaign is resumable. Resume finds the recorded cancellation and comes back to this table, so a campaign is never closed over a job that may still be running, and never records a cancellation as done on the strength of a request alone. A worker's `cancel` has stopped a job only if the state it returns is final.

**An operator's stop ends the episode, not one job.** Once a `cancellation` with reason `operator` is in the ledger, the campaign is stopped for every later process, whether or not the signal that caused it can still be seen. A restarted controller finishes the cancellation it finds, grades a job that had already completed, and then nominates with reason `cancelled`. It sends no request, reserves no retry and dispatches no job, and `replay` refuses a ledger in which any of the three follows such a cancellation, and one whose nomination after it gives any reason but `cancelled`. A `cancellation` with reason `deadline` is the step timeout of one job and stops nothing else. A stop signal that a process saw and never recorded is not part of the campaign: the next process acts on what the ledger and its own signal say.

**A pending cancellation starts nothing.** If the campaign is cancelled while an attempt is reserved and the worker holds nothing for its lease, the attempt is withdrawn: a `cancellation` and a `cancelled` completion are recorded, no job is submitted and no trial is charged. The lease is still looked up first, so a job that an interrupted process did start is adopted and then cancelled rather than orphaned.

### Worker identity

Every status the worker returns, from `lookup`, `submit`, `poll` or `cancel`, must be well formed and must name the attempt's lease, its specification digest and, once known, its job. Otherwise the attempt is quarantined and the `reconciliation` event records why:

| `reason` | Meaning |
| --- | --- |
| `malformed_status` | The answer is not a status, or a member has the wrong form. |
| `unknown_state` | The state is not one the interface defines. |
| `lease_mismatch` | The answer names another lease. |
| `spec_mismatch` | The answer names another specification. |
| `job_mismatch` | The answer names a job other than the one dispatched. |
| `unknown_job` | The worker does not know the job it was asked to cancel. |
| `lease_refused` | The worker refused the lease, because it holds other work under it. Nothing was started, so this is the one quarantine that charges no trial. |

A success with an exit status that is not one (see [Failures](#failures)) is a `malformed_status`.

Nothing from such an answer is used: no report, no measurement, no cost. The trial is charged, because a job may have run, and the times are recorded as unknown. Quarantined work is never retried. The job an answer named is kept in the `reconciliation` event as a finding; the `completion` names only the job the controller dispatched, and `replay` refuses one that names another.

**A quarantine is final from the moment it is recorded.** The finding and the completion are two events, and a controller can stop between them. The next one reads the finding from the ledger and writes the completion without asking the worker anything: the trial is charged once, nothing is graded and nothing is retried, and the campaign ends as it would have without the interruption. No later answer can change this, however well formed. `replay` refuses a ledger in which a quarantined attempt is reconciled again, dispatched, or completed as anything but `quarantined`, and one in which an attempt is completed as `quarantined` without the finding.

**A quarantine is held to its reason.** The reason in the finding decides the charge, so `replay` checks one against the other. A `lease_refused` finding is accepted only for an attempt that is still reserved, with no job dispatched or adopted under its lease, and it names no job. The completion of a quarantine charges one trial, or none if the reason is `lease_refused`; it charges the proposal of a variant, and no promotion and no time. A ledger that states otherwise is refused, so a trial cannot appear or disappear on replay.

## Recovery

`pilot resume` replays the ledger, repeats the preflight and then settles whatever an earlier process left open.

| State found | Action | Recorded as |
| --- | --- | --- |
| Environment differs from the manifest | Refuse. Name the fields that differ, never their values. | `preflight` with `ok` false |
| Reserved, and the worker holds nothing for the lease | Dispatch now, unless a cancellation is pending: then withdraw the attempt. | `reconciliation` `not_dispatched`, then `dispatch`, or `cancellation` and `completion` |
| Reserved, and the worker holds the job | Adopt it. | `reconciliation` `reattached` or `collected` |
| Dispatched, and the worker holds the same job | Adopt it. | `reconciliation` `reattached` or `collected` |
| The adopted job has already ended | Record its end from the answer that found it. The worker is not polled. | `reconciliation` `collected`, `completion` |
| The worker's answer does not belong to the attempt, or it has lost a dispatched job | Set the work aside. It is charged and never run again. | `reconciliation` `quarantined` with a `reason`, `completion` |
| A quarantine was recorded and its completion was not | Complete it. The worker is not asked. | `completion` `quarantined` |
| An operator's cancellation was recorded | Finish it, then nominate. Nothing else is started. | `completion`, `nomination` `cancelled` |
| A cancellation was recorded and the job not yet ended | Ask the worker again and wait for its confirmation. | `completion`, once confirmed |
| A request is open with no reply recorded | The policy that was asked is gone. Charge the turn and ask again under a new request that names the old one and delivers the same read, if it delivered one. | `rejection` `infrastructure.policy_lost`, `observation` with `reissue_of` |
| The policy was lost for good and nothing was nominated yet | Nominate. No request is sent. | `nomination` `protocol_error` |
| A proposal was recorded and not yet decided | Decide it now, under its key, from the stored copy. | `reservation`, `completion` or `rejection` |
| A job completed and was not yet graded | Grade it before anything else, including a pending cancellation. | `visible_grade` |

**What recovery cannot bring back.** State is a function of the ledger, and the controller writes nothing between a `dispatch` and the `completion` that settles it. An answer that a controller received and did not live to record is therefore gone with that process. The next process does not know it was given. It asks the worker again with `lookup` and settles the attempt from that answer, whatever the first one said. For a worker that answers the same question the same way this changes nothing. For one that does not, the recorded outcome is the later answer, and the ledger alone cannot show that an earlier one existed.

`tests/test_recovery.py` interrupts a reference campaign at every event, once before the event is written and once after, and requires each run to recover with no attempt reaching the worker twice. It also kills a real controller process mid-job and resumes it from the command line. `tests/test_engine_review_findings.py` adds interruptions at the transitions the A2 review examined: a cancellation pending over a reserved attempt, a cancellation the worker did not confirm, a retry decision, a terminal policy loss, an accepted read and an ungraded candidate.

## Commands

```text
pilot run MANIFEST --dir DIR [--seed N] [--worker sim|sipath] [--worker-config FILE]
          [--calibration FILE] [--poll-interval SECONDS] -- POLICY ...
pilot calibrate MANIFEST --dir DIR [--worker sim|sipath] [--worker-config FILE]
          [--alternative THREADS ...] [--repeats N] [--poll-interval SECONDS]
pilot resume DIR
pilot inspect DIR [--events] [--format json]
pilot cancel DIR
pilot conformance [--deadline SECONDS] -- POLICY ...
pilot grade DIR [--scope development|final]
pilot export --dir DIR --out OUT [--withhold ROLE ...] [--review FILE]
pilot verify BUNDLE [--review RECORD] [--redaction RECORD] [--format json]
```

| Command | Exit status |
| --- | --- |
| `run`, `resume` | 0 nominated, 1 invalid manifest or ledger, 2 usage, 3 refused at preflight, 4 stopped and resumable, 130 interrupted |
| `calibrate` | 0 every profile calibrated, 1 not calibrated or invalid manifest, 2 usage, 4 stopped and resumable |
| `inspect` | 0 the chain verifies and replays, 1 it does not |
| `conformance` | 0 every probe passed, 1 at least one failed |
| `grade` | 0 graded, whatever the verdict says; 1 the ledger or the store cannot be used, which includes a stored report that is gone or changed; 2 usage, which includes a campaign with no nomination or one that nominated nothing |
| `export` | 0 exported, 1 the ledger or the store cannot be used, 2 usage, which includes a campaign with no final grade |
| `verify` | 0 nothing that was checked failed, 1 a check failed, 2 the bundle or a record cannot be read |

`grade` is described in [`docs/grader.md`](grader.md), `export` and `verify` in [`docs/bundle.md`](bundle.md).

Interrupting `run` leaves the campaign resumable. `pilot cancel` is the permanent stop: the running job is cancelled and the incumbent is nominated with reason `cancelled`.

The policy command follows `--`. Its program and any argument that names an existing file are made absolute, because the policy runs in its own directory. Links are not followed: a virtual environment's `python` is a link to the base interpreter, and following it would run the policy outside the environment the operator chose. The command is saved in `DIR/run.json` so that `resume` needs no arguments.

`--poll-interval` is the wait between two polls of a job, in seconds: a number above 0 and at most 3600, with a default of 0.5. Zero, a negative value, `nan`, `inf` and anything above an hour are usage errors. `run` exits with status 2 before the campaign directory exists, so no campaign is left behind and no job was started. The interval is saved in `run.json` with the policy command. `resume` checks the saved value before it opens the ledger, and if it cannot be used it exits with status 2, names the member `poll_interval` and changes nothing. Correcting the value in `run.json` makes the campaign resumable again. The interval decides how often the worker is asked and never how long a job may take: see [In time](#two-clocks).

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

**The settings are checked before anything is started.** The worker is given its settings as JSON, with `--worker-config`; the header of [`sim.py`](../src/pilot/workers/sim.py) lists them. It checks all of them when it is made, before it creates its directory. Settings that are left out are the empty object: a worker made without any, or with `None` in their place, has the defaults and is held to the platform exactly as one made with `{}`. Settings it cannot use are never a campaign's:

| Setting | Must be |
| --- | --- |
| `duration_polls` | A whole number of at least 0, written as one: `2`, not `"2"` and not `2.0`. |
| `cpu_seconds`, `wall_seconds`, `noise` | A finite number of at least 0. |
| `optimum` | An object that names numeric knobs of the platform and gives a finite number for each. |
| `defaults` | An object that names knobs of the platform, with a finite number for a numeric one. |
| `environment` | An object. Its members replace the declared ones and may hold anything: a wrong environment is what the setting is for, and preflight refuses it. |
| `violations` | A list of objects with a `knob`, a `check` and a finite `above` or `below`. |
| `faults` | A list of objects, each with an `attempt`, a known `kind` and only the members that kind reads. A count (`times`, `polls`) is a whole number, `hang` is true or false, `where` is one of the four calls, `patch` is an object. |

True and false are not numbers. No number is larger in magnitude than 2^53 - 1 (9007199254740991), the largest a settings file or a contract record holds; a whole number of any size is answered for without being converted, so one of four hundred digits is refused like any other. A setting or a fault member the worker does not know is refused as well, because a misspelt one would change nothing and say nothing. What a fault only passes on to the controller is not checked: a failure `code`, an `exit_code`, a `transient` mark, a measured `value` and `unit`, and the members of a `patch` exist to report what no sound worker would.

**The settings and the platform are checked together.** The simulated costs grow with the square of each numeric knob's distance from its optimum, counted in spans of the knob's range. A knob with a narrow range and an optimum far outside it makes that as large as one likes, although every setting and every bound is an ordinary number by itself. So the worker computes the worst case before anything is started, exactly, in rational arithmetic: for every numeric knob the farthest it can be from its optimum, at either end of its range or at its default, and from the sum of those the largest magnitude any cost can take with the largest noise. Settings are refused unless that is at most 10^15, which leaves a margin below the 2^53 - 1 a record holds for the rounding of the worker's own arithmetic. The optimum of a knob that is given none is the middle of its range, and that means the double the worker computes with, not the exact middle. The middle of two neighbouring doubles is one of the two, so a knob whose range is two such numbers is a whole span from its optimum at the other end, and not half of one. The worst case is taken from that optimum and from the span as the worker subtracts it, and is enlarged by one part in 2^40 for the few rounded steps that follow. So 10^15 holds for what is reported, also with no noise at all: a task whose clock period alone would take a cost past it is refused, and the refusal says that no knob is to blame. Every configuration inside the platform's ranges then has costs that are finite and that a record can hold, and no step of computing them can overflow. An optimum outside a knob's range stays usable as long as that holds: with the example campaign and no noise, that is an optimum up to about 1.8 million spans beyond the range.

**A refusal names the setting and never repeats what was supplied.** A message gives the setting, the entry's index in a list, the type or range expected and what to do next. It holds no value from the settings and no name from them either: the names it prints are the worker's own settings and fault members and the platform's knobs. An unknown setting is counted, not named. The same holds for a file that is not strict JSON: the refusal says which rule it broke, not what it holds.

`pilot run` makes the worker once in a directory of its own, which is removed again, before it creates the campaign directory. Unusable settings end it with exit status 2 and a message that names the setting, and nothing is left behind: no directory, no ledger, no job.

It then checks the whole binding as the file it will be, still before the campaign directory exists: `run.json` is written in memory and read back with the reader `resume` uses, and must come back as it went in. The settings file was read by the strict rules as a document of its own, and those rules take 64 levels of nesting. In `run.json` the settings stand two levels down, so settings may be nested 62 levels deep and no more; a settings file that uses the last two levels is refused with exit status 2 and `format.not_json: nesting is too deep`, and nothing is created. The same reading back refuses a policy word that JSON text cannot carry. What `run` accepted, `resume` can read.

The policy command is checked from its words alone, by `run` and `conformance` on what follows `--` and by `resume` on the `policy` member of `run.json` ([#45](https://github.com/shalan/sipath-pilot/issues/45)): it is a list of words, its first word names the program and is not empty, and no word holds a NUL character, which no argument of a process can hold. A later word may be empty: it reaches the policy as an empty argument. A command that fails this is refused with exit status 2 before anything is started: by `run` before a directory exists, by `resume` before the ledger is opened, with a message that names the `policy` member of `run.json` and repeats none of its words. The ledger, the worker's files and the policy's state are as they were, and correcting the file makes the campaign resumable. Whether the program exists and whether it speaks the protocol is found out by starting it and is reported as that, with exit status 3, as before.

`pilot resume` reads `run.json` once, by the rules `run` reads a settings file by: a repeated key, a number that is not finite or beyond 2^53 - 1 and text that is not JSON are refused, and so is a file whose policy command is not a list of words or whose worker settings are not an object. An explicit `null` there is not "no settings". All of that is told from the file alone, before the ledger is opened. The settings themselves need the manifest, so the ledger is then opened, the worker is made from the saved settings before the engine reads or writes anything, and the ledger is closed again. If they cannot be used, because the file was edited or was written by an earlier version that did not check, it exits with status 2, names the setting and `run.json`, starts no job and appends no event. Correcting the settings in `run.json` makes the campaign resumable again, and the job that was running is picked up where it was, once. That is all a correction of `run.json` does: it does not touch a job that was already started, which is the next paragraph's subject. This check is apart from the one of `--poll-interval`, which is the controller's setting and not the worker's, is checked first and keeps its own message.

**Correcting the binding does not correct a job.** `run.json` says what the worker is made with from now on. A job the worker already started keeps, in its own file, the fault it was started with. A campaign begun with a version that did not check its settings can therefore hold a job whose fault this version refuses: a `check_fail` without its `check`, a `measure` without its `value`, an `unmetered` fault whose `times` is `null` ([#42](https://github.com/shalan/sipath-pilot/issues/42)). The worker holds a saved fault to the rule for a supplied one every time the job is asked about, before it reads anything of it, and it holds the state and the counts of the file to what it writes itself:

- Such a job is answered as `failed` with `infrastructure.tool_error`, not transient, with no report and no exit status. A job already saved as failed or cancelled is answered as it was saved, provided that its file is the job's own in every other respect, as the next paragraph says what that is.
- Its file is not changed. It stays the evidence of what was started, under the job and the lease it was started with, and it is never advanced, stopped or measured.
- No report is made for it from the settings now in force, and no second job is dispatched for the attempt.
- The engine records that one completion and goes on as after any job that failed for the tool's reasons. A baseline that ends this way ends the campaign with no candidate. Another `resume` adds nothing.

**A saved job is held to what was dispatched.** The worker answers for a job under the specification it was submitted with and makes the report from the record saved beside it. Nothing tied the two together, so a record that was changed in the file, or stated twice, gave the measurements of another seed, another configuration or another attempt under the identity of the job that was dispatched ([#44](https://github.com/shalan/sipath-pilot/issues/44)). Before the worker uses a saved job, every time it is asked about one, it now requires that:

- the job is the job of its lease, as the worker names it, and the fault is null or an object. Null is what the worker saves for a job without a fault, and nothing else means that. Nothing that is not an object names an attempt, so a list, a text, a number or `false` in that place is not the fault of this job;
- the file states every member once. A file that states a member twice says two things, and the worker takes neither;
- the file is nested no deeper than 66 levels. That is the 64 levels of any value the controller can record and two more, for the file around the fault and the fault around what it passes on, so nothing that was ever recorded came from a deeper file and no settings file holds a fault that makes one. A deeper file is not followed, in any member, known to the worker or not: the worker could not write it back, and what it found would depend on how deep the interpreter can call;
- the record is the one the job was started with: its digest is the saved specification. The digest is of the canonical form, so the order of the members and the spelling of a number do not matter, and anything else does. The report is made from the canonical form of the record as well, so it is the same report, byte for byte, however the file spells a number: a seed saved as `1`, `1.0e0` or `1.00` gives the run `run-1` and one report digest, in every process. A seed of another value is another record;
- the fault is the fault of that attempt. The settings may name a fault for an attempt that is yet to come; a job file holds only its own;
- every count is one the job can have reached ([#46](https://github.com/shalan/sipath-pilot/issues/46)). A count of how often a limited fault has happened is written only under that fault, and is never below zero and never past the fault's `times`; `times` of -1 still means always, and the count then only grows. The count of a slow cancellation is written only when the job was asked to stop: it starts at the fault's `polls`, goes down by one with every poll and is zero in the file of the job it cancelled. With `polls` of 0 there is nothing to wait for, the next poll cancels the job, and the count ends at -1. A mark that a cancellation was asked for is `true` or absent. The two go together: A job that was asked has the count, and a job that has the count was asked. The count has not gone down by more polls than the job has taken, and that holds for the poll that ends a cancellation with nothing to wait for as well;
- the file is held to the course of a job as a whole. The worker writes each member at one step of a job, and the fault decides which steps there are, so the members are not independent. A job that ended by itself took at least one poll, was not asked to stop, and has a fault that lets it end: not `hang` or `forget`, and no `hang` member that is set. It failed if and only if its fault is `fail`. Its failure code, its exit status and whether the failure was transient are the outcome its fault gives and no other, and a job that is running or was cancelled states none. A job is cancelled only by a request. A request cancels it at once, unless its fault is `cancel_slow`, which has the count above, or `cancel_ignored`, which leaves it running, and a `cancel_error` fault lets the request through only when all its failures have happened. A job the worker forgot stays running and is never asked. A read can have failed only for a job that has a report. How many polls a job took before it ended is not held to `duration_polls`: that is a setting, and the settings may have been corrected since.

A job that fails any of these is answered exactly as the job with an unusable fault above: `failed` with `infrastructure.tool_error`, not transient, with no report, no exit status, no new fault, no cancellation and no second job, on every call and in every later process, and its file is kept byte for byte. That holds whatever state the file gives the job. A file that fails one of these rules is not evidence of the job, and that includes what it says of how the job ended: its state, its failure code and whether the failure was transient. A job is answered with the outcome it was saved with in one case only, the one above: it ended as failed or cancelled under a fault this version refuses, and its file meets every rule of this list. No other file decides how its job ended. A file that states `transient` twice therefore never spends a retry, in either order, and neither does one that states its state twice or holds the record of another job: which of two values a reader keeps is not a reason to run a job again. The same goes for a file whose transient mark is not the one its fault gives: the fault says how the job fails, and the file cannot say otherwise.

These rules are exact for the members the worker writes as a job goes on. Every file it can leave behind for a job is accepted, at every step and under every fault, as is every file an earlier version left for the same job. A file in which one or two of those members have another value is either another file of that job or is refused. Two things are read as the file without them, because no answer depends on them: a count of nothing written out as `0`, and a member the worker does not know. A report is read only from the file the worker keeps the job in, under the name it gives that lease; another file in its directory that holds the same job is not read. What these rules cannot tell is a fault of the job's own attempt that was put in place of the one it was started with: nothing outside the file records the fault, and the settings may have been corrected since. A `corrupt` fault is the one exception to the second rule, because it is the worker's own doing: it leaves the lease holding another, fixed specification on purpose, which the controller refuses and quarantines as before. A specification changed in the file to anything else, with the record left alone, is refused by the controller in the same way, since it is not the one it asked for.

So an older campaign is repaired in two steps that must not be confused. Unusable settings in `run.json` are corrected there, and nothing happens until they are. A job with an unusable saved fault cannot be corrected and is not to be edited: it is recorded as the tool failure it is.

One case is left to the operator. A file in the worker's directory that names no job at all, because it is not JSON, lacks the job, the lease, the specification or the record it was started with, states the job, the lease or the specification twice, or names a lease that is not text a file name can be made from, gives the worker nothing to answer with. It does not guess: it reports that it cannot read what is saved for the lease, and the controller stops with exit status 4, as it does for a worker it cannot reach. It starts no job, and the ledger gains only the preflight that every resume records. Restoring the file lets the campaign go on. That is for the file of the lease that is asked about. Any other file in the directory that names no job is passed over when a report is looked for, whatever it holds, and is left as it is: it cannot stop the read of another job's report.

**No call raises for what it finds saved.** The rules above are written to answer for whatever a file holds. Should judging a file fail all the same, with text that has no encoding, a number no arithmetic takes or a value the interpreter cannot follow, that is not an error of the call: the file is not usable evidence, and the job is the one tool failure above, with its file unchanged. The only error a call gives for a saved file is the worker's own, that it cannot read what is saved for a lease.

**A job whose costs cannot be computed fails; the call does not.** The check above keeps the costs finite for what the platform allows. Should arithmetic fail all the same, for a configuration outside the platform's ranges or settings changed behind the worker, or give a value that is not finite, no exception leaves `submit`, `lookup`, `poll` or `cancel`. The job is answered as `failed` with `infrastructure.tool_error`, not transient, in the same way on every call and in every later process, and its file is not changed. A time that has no finite value is left out of what the job reports.

It can be told to misbehave for a named attempt: fail, hang, fail a check, lose a submit reply, forget a job, return a malformed report or a report with chosen members replaced, report an extra measurement in any unit, report success with a failing exit status, with or without calling it transient, leave a time unreported, hold the wrong specification, answer about another job at any of the four calls, refuse, delay or ignore a cancellation, or fail a read. The header of [`sim.py`](../src/pilot/workers/sim.py) lists the settings.

The SiPath worker implements the same interface: `environment`, `lookup`, `submit`, `poll`, `cancel` and `read`. It is described in [`sipath-worker.md`](sipath-worker.md).

A worker may declare times it cannot report in an `unmetered` attribute. Preflight refuses a task that limits such a time: the SiPath worker reports no CPU time, so a task with `max_cpu_seconds` cannot run on it. A limit that could never be reached would otherwise look enforced.

## Decisions made in A2

The plan leaves these open. Each is a choice to review.

| Decision | Reason |
| --- | --- |
| One campaign directory holds one episode. The seed is recorded in `campaign_frozen`. | An episode pairs a policy, fixture, seed and budget (§16). One ledger per episode keeps every cost attributable. |
| The controller's state is recomputed from the ledger and stored nowhere else. | Two stores can disagree after a crash. One cannot. |
| A turn is charged for every reply, including repeats, timeouts and answers to corrections. | §5 requires actual resources to be debited, and §14 G1 charges a correction within the turn limit. |
| Reservations hold counts only. Time is charged as used. | A job's time is not known in advance. |
| A retry is allowed only when the budget covers it: a trial, a promotion for a variant, and time left on every limited clock. At most one per attempt. | Revised after review. §18 fixes one retry; it does not exempt it from §14's limits. The allowance is explicit in the ledger: a retry that was forgone records the limit in `no_retry`. |
| A policy timeout or loss ends the episode, with the turn charged. The loss is recorded as fatal and survives a restart. | §5 says to terminate on protocol loss. Restarting a policy mid-episode would give it a second start, so a policy that exhausts its deadline gets no free retry, and a controller restart must not grant one either. |
| After a controller restart, a request with no recorded reply is charged and asked again, under a new request that names the one it replaces. Each reissue costs a turn. | The loss was the controller's. The turn was still spent. The turn limit bounds the reissues and the ledger keeps their lineage. |
| An unqualified baseline ends the episode. | §15.2 scores every arm against a qualified baseline. There is nothing to compare with. |
| `episode_seconds` limits charged wall time, not elapsed time. The step timer restarts when a job is adopted. | Time the controller spent stopped is not the episode's cost, and it makes a resumed run deterministic. [Two clocks](#two-clocks) keeps the charged limits apart from the elapsed deadlines. |
| An exact repeat costs a turn and has no result record of its own. | §4 A2 says it retrieves the stored state. |
| Evidence references must come from the observation. | §5 asks for IDs to be resolved. An unresolvable citation is not evidence. |
| Knob names in protected namespaces are refused as `policy.constraint_change`. | §14 G4 counts changed constraints among policy rejections; this gives them their own code. |
| Interrupting `run` is resumable. Cancelling is a separate command. | Stopping a process and ending a campaign are different intentions. |
| A recorded operator cancellation stops the episode for good. | Revised after the retest. The stop is the operator's decision about the campaign. Tying it to a signal that a restart loses would let the restart overrule the operator. |
| A recorded quarantine is completed from the ledger, without the worker. | Revised after the retest. The reason to quarantine is that the worker's answers about this work cannot be trusted. Asking again and believing a better answer would undo exactly that. |
| A worker's failure code is translated at the boundary. | Revised after the retest. The result contract states a closed set of codes. A worker is outside the controller and may say anything; what it says must not be able to produce a record the store refuses. |
| The policy command is local; the manifest pins the name and build. | A path is not portable. The handshake checks the identity, and the ledger keeps the command's digest. |
| An unreachable worker stops the run. The same holds for a cancellation: it is complete only when the worker confirms the job stopped. | Not knowing whether a job exists is not grounds to start another (§4 A4), and not knowing whether it stopped is not grounds to close the campaign. |
| Quarantined work is charged and never rerun. | §4 A4: ambiguous work stays aside until identities agree. |
| A worker's answer is checked for lease, specification and job at every call. | A report is evidence for an attempt only if it is that attempt's report. |
| One key names one proposal for the whole campaign, of any kind, accepted or not. | §5 makes the key the identity of the operation. A key that could be reused after a read or a refusal would not identify anything. |
| A read is performed when accepted and its text is stored. | A result may say `read` only if the text was delivered, and a restart must show the policy what it was shown before. |
| A check or measurement identity may appear once in a report. | Two statements about one thing give no ground to prefer either. |
| Costs are compared in the unit and under the conditions the manifest declares. | A ratio of two numbers in different units is not a gain. |
| A ledger is continued only by a build of the same contract revision. | While v1 is provisional, two revisions can disagree about what a record means. Migrating a ledger is not attempted. |
| An unreported time is `null` in the result and absent from the charge. | Zero would understate the cost, and a guess would not be a measurement. |

## Known limitations

- **Two workers.** The simulation, and the SiPath worker added in PR A3 with its own [limitations](sipath-worker.md#known-limitations).
- **The visible grade is L0, and so is the final grade.** `pilot grade` grades the nomination independently of the search, from the stored reports ([`docs/grader.md`](grader.md)); nothing reruns a check, so there is no L1 regrade yet. `pilot export` needs a final grade, and `pilot verify` checks the bundle it writes ([`docs/bundle.md`](bundle.md)).
- **No sandbox.** A policy runs with the operator's privileges. The operating system does not stop it opening files or sockets. Phase A policies are local scripts that need neither. Confining a model-backed policy to a brokered endpoint is later work.
- **POSIX only.** Process groups and signals are used to end a policy. Linux and macOS are tested; Windows is not supported.
- **One attempt at a time.** Parallel forks (§4 A2) are not implemented. The manifest's worker count is recorded and not used.
- **One trial per variant.** A proposal's `max_trials` is validated and not yet used to run more than one.
- **A restarted policy loses its search position.** After a controller restart the policy process is new and has no memory of the episode. The controller's own state is recovered exactly, but a stateful policy such as the grid policy starts its sequence again, so a resumed episode can propose different points than an uninterrupted one would. The review of A2 recommends a policy-state restoration or replay mechanism before comparative optimization campaigns begin. Until it exists, an episode that was resumed mid-search must not be compared with one that was not. The replay, Optuna, human and Pi adapters named in §5 are not part of this increment.
- **Single writer by detection.** A second controller on the same directory fails at its first append after the other one wrote. It is not prevented from starting. The lease rule still keeps a job from running twice.
- **The tolerance is bound by the command, not by the engine.** `pilot run --calibration` checks the manifest against its calibration report. The engine itself still reads the tolerance from the manifest.
- **Token and spend accounting is unused.** The fields exist and stay at zero without a model.
- **An unknown time is not charged.** If a worker reports no CPU or wall time, the time budgets cannot count it. The result shows the gap as `null`. The SiPath worker reports no CPU time and says so, and preflight refuses a task that limits a time its worker declares unreported. A worker that omits a time without declaring it is not caught.
- **No migration between contract revisions.** A ledger written under an earlier revision can be read and verified, and cannot be resumed by a later build.
- **Units are a closed table.** Time, energy, power and area convert. Any other unit compares only with itself, so a cost in such a unit must be reported in exactly the declared unit.
- **A cancellation the worker never confirms keeps the campaign open.** The controller stops and says so at every resume; it does not decide on its own that a job is gone. Clearing that state when a worker is permanently lost is an operator action that does not exist yet.
- **A read keeps at most 65,536 characters.** The rest is not stored; the completion says the text was truncated.
