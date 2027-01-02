# The final grade

A campaign ends in this order (plan §4 A2): `stop -> lock nomination -> independent final grade -> export`. The controller graded candidates while it searched, to decide which one to keep. The grader grades the one it nominated, after the search has ended, and takes none of the controller's judgements over. `pilot grade` runs it. This page covers what the grader reads, what level L0 means here, what it records, what it refuses, the decisions made and what it does not establish.

```bash
pilot run MANIFEST --dir build/run -- POLICY ...
pilot grade build/run
pilot export --dir build/run --out build/run-bundle
```

The grader is `src/pilot/evaluation/grader.py`. It is a component of its own: it is given the campaign's store and a way to ask for an artifact by its digest, and it calls neither the engine nor a worker's jobs.

## What it reads

| From | What | How it is held |
| --- | --- | --- |
| The ledger | Which attempt was nominated, which attempt was the baseline, and the digest of the job report each of the two ended with. | The chain is verified when the store is opened, and the events must replay. |
| The campaign's store | The two job reports. | The store hands out an object only if its bytes have its digest. |
| The worker | Every artifact the candidate's report names. | Each is held to the digest and the length the report states. |
| The manifest | The checks of the task, the costs of the objective, the grading scopes the campaign permits. | It is the frozen manifest of the store. |

It does not read the controller's `grade` events, the incumbent chain, a result record or anything a policy wrote.

## What level L0 means here

The plan's levels (§5): L0 recomputes the verdict from stored reports and checks identities; L1 reruns the checks in a clean process on the exact netlist, parasitics and layout; L2 repeats them with a second engine. This grader is L0. Nothing is rerun.

**Checks.** Each check of the task is decided from what the candidate's report states for it, over every corner and mode:

| The report | Status | Level achieved |
| --- | --- | --- |
| states the check, and every statement passes | `pass` | L0 |
| states it as failed anywhere | `fail` | L0 |
| states it, nowhere as failed, somewhere as undecided | `inconclusive` | L0 |
| does not state it | `missing` | none |

**Artifacts.** A report describes objects: the netlist, the layout and whatever else it names. If one of them is not at hand, or is not the object the report names, then what the report says is said of something the grader could not identify. Every check is then `missing`, whatever the report states. The command names each such artifact and says which of the two it is: the worker holds no such file, or the worker's file is not that object.

**Costs.** Each cost of the objective is the one measurement a report states for that metric under exactly the declared corner, mode and workload, converted to the declared unit. It is recomputed for the baseline and for the candidate. A cost that either report does not measure that way is left out of the grade; it is never written as a guess.

**Level, eligibility, score.** The verdict records each check as requested at L0 and achieved at L0, and its level is L0 when every required check could be decided. The verdict contract then settles the rest:

| | |
| --- | --- |
| Level | L0, or none when a required check is `missing`. |
| Eligible, `development` scope | Every required check passed. An L0 verdict screens; it does not rank. |
| Eligible, `final` scope | Every required check passed, and the task asks no more than L0 of each. A task that asks L1 of a required check, as the benchmark fixtures do, is not made eligible by this grader in the final scope. |
| Score | None. The contract gives a score to a ranked result only, and a ranked result needs L1 on every required check. |
| Exclusions | None. Every check of the task is decided or is `missing`; nothing is set aside. |

## What is recorded

For each scope, two things, in this order:

1. A `pilot.verdict/v1` record in the campaign's store. Its candidate is the nominated attempt with the run, the graph and the artifacts of its report. Every check cites the candidate's job report as its evidence. The evaluator is `pilot-grader` with the version of this package. The verdict is qualified against the manifest before anything cites it, and a verdict that did not qualify would not be recorded.
2. A `final_grade` event that names the attempt and cites the verdict by digest, with the scope, the level and the eligibility the verdict states, and the recomputed costs.

By default the command grades every scope the manifest permits; `--scope` grades one.

```text
graded gcd8 in the development scope: attempt var.2, L0, eligible
verdict    sha256:...
recorded   event 31
cost       effective_period (ss_100C_1v60, func): baseline 6.146, candidate 5.98 ns
cost       cell_area: baseline 1690.37, candidate 1702.1 um^2
```

`pilot verify` holds an L0 grade to this afterwards, from the bundle alone: the grade states what its verdict states, and each cost it states is the one the carried job reports give ([`docs/bundle.md`](bundle.md)).

## Once, and resumable

The ledger holds one final grade per grading scope. Run again, the command finds the grade, prints it with `already recorded; nothing was written`, and changes nothing.

The verdict is stored before the event is appended. If the command is interrupted between the two, the ledger says nothing of a grade and the next run grades again and records it. The verdict of the interrupted run stays in the store; no event cites it, so no bundle carries it.

## What it refuses

| Case | Exit | What is written |
| --- | --- | --- |
| The campaign has no nomination yet. | 2 | nothing |
| The campaign nominated no candidate: its baseline was not eligible and nothing replaced it. | 2 | nothing |
| The scope is not one the manifest permits. | 2 | nothing |
| `run.json` is missing, so the worker that holds the artifacts is not known. | 2 | nothing |
| The stored report of the nominated attempt or of the baseline is gone, or its bytes do not have its digest. The attempt and the digest are named. | 1 | nothing |
| The candidate's report names no artifact. A verdict names the objects it grades. | 1 | nothing |
| The ledger does not verify or cannot be replayed, or another command appended to it meanwhile. | 1 | nothing |
| Another grade or export is at work on the campaign. The command holds the campaign directory from before it reads the ledger until the event is written ([`docs/bundle.md`](bundle.md#one-command-at-a-time)). | 4 | nothing; nothing was read |

An artifact that is gone or changed is not a refusal. The grade is made and recorded, with every check `missing` and nothing eligible, and the command exits 0: it graded. The exit status says whether a grade was recorded, and the verdict says what the grade is.

## Decisions

| Decision | Reason |
| --- | --- |
| The grader reads the ledger only for which attempts to grade and which reports they ended with. | That much is the record of what was nominated. A grade taken from the controller's own grade events would not be independent of them. |
| A check passes only with every artifact of the candidate at hand. | Plan §5 asks L0 to check artifact identities. A report whose objects cannot be identified supports nothing about them. |
| Every check is `missing` when one artifact is not at hand, not only some. | A report does not say which artifact a check was made on, and at L0 none is opened to find out. |
| A candidate on the simulated worker is graded and is never eligible. | The simulation names a netlist and writes no file. There is nothing whose identity could be checked, and a simulated result should not leave the program as a screened candidate. |
| A stored report that is gone or changed refuses the grade; an artifact that is gone or changed is graded as `missing`. | Without its report a candidate has no run, graph or artifacts to name, and a verdict must name them. Without an artifact the verdict can still say exactly what is known. |
| Checks are recorded as requested at L0, not at the task's minimum level. | The request made of this grader is an L0 grade. What the task asks is in the manifest, and qualification compares the two. |
| No score at L0, also for a fixture whose objective has energy, performance and area. | The verdict contract refuses a score below L1. The recomputed costs are in the `final_grade` event. |
| No exclusions. | An exclusion sets a check aside, and the check then has no level. L0 sets nothing aside; what it does not do is said by the level. |
| The time of the grade is the time it was made. | A verdict states when it was graded. The price is that a grade finished after an interruption leaves the earlier verdict in the store, cited by nothing. |
| The cost of one metric is computed by the function the visible grade uses (`pilot.controller.grade.cost`). | It is the contract's definition of a cost: one measurement, exact conditions, declared unit. A second copy could only differ from it. The check statuses and the verdict are the grader's own. |
| The command grades every permitted scope by default. | A campaign that declares both scopes needs both grades before its evidence is complete. |

## What it does not establish

- **That the checks hold on the design.** L0 shows that the stored reports, read again by another component, say what the search acted on, and that the objects they describe are the ones kept. Whether the tools reported truthfully is what an L1 rerun is for. There is no L1 grader yet.
- **The branch.** Which attempt was nominated, and from which attempts it descends, is the ledger's record. Replay holds it to a history a controller writes, and the grader takes the nominated attempt and the baseline from it without deriving them again.
- **A ranking.** No verdict of this grader carries a score, and in the final scope none makes a candidate of the benchmark fixtures eligible.
- **Which artifact a check depends on.** One artifact that is not at hand takes every check with it.
- **Whether a missing file was ever kept.** A worker answers a request for an artifact with its bytes or with nothing. The grader cannot tell a file that was lost from one that was never written, and treats both as not at hand.
- **The tolerance.** The calibration report a task cites is not opened. A grade states costs and no judgement of whether their difference is above the noise.
- **Anything about private references.** Phase A has none. A grade in the `final` scope reads the same reports as one in the `development` scope and differs in what it may make eligible.

Artifacts are read whole into memory to take their digests, which is adequate for the Phase A fixtures and not for a large layout.
