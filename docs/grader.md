# The final grade

A campaign ends in this order (plan §4 A2): `stop -> lock nomination -> independent final grade -> export`. The controller graded candidates while it searched, to decide which one to keep. The grader grades the one it nominated, after the search has ended, and takes none of the controller's judgements over. `pilot grade` runs it. This page covers what the grader reads, what the levels L0 and L1 mean here, what it records, what it refuses, the decisions made and what it does not establish.

```bash
pilot run MANIFEST --dir build/run -- POLICY ...
pilot grade build/run                 # at the highest level the worker can run the checks again at
pilot grade build/run --level L0      # from the stored reports only
pilot export --dir build/run --out build/run-bundle
```

The grader is `src/pilot/evaluation/grader.py`. It is a component of its own: it is given the campaign's store, a way to ask for an artifact by its digest and, for a grade above L0, the worker's capability to run an attempt's checks again. It calls neither the engine nor a worker's jobs.

## What it reads

| From | What | How it is held |
| --- | --- | --- |
| The ledger | Which attempt was nominated, which attempt was the baseline, and the digest of the job report each of the two ended with. | The chain is verified when the store is opened, and the events must replay. |
| The campaign's store | The two job reports. | The store hands out an object only if its bytes have its digest. |
| The worker | Every artifact the candidate's report names. | Each is held to the digest and the length the report states. |
| The manifest | The checks of the task, the costs of the objective, the grading scopes the campaign permits. | It is the frozen manifest of the store. |

It does not read the controller's `grade` events, the incumbent chain, a result record or anything a policy wrote.

## What level L0 means here

The plan's levels (§5): L0 recomputes the verdict from stored reports and checks identities; L1 reruns the checks in a clean process on the exact netlist, parasitics and layout; L2 repeats them with a second engine. A grade is made at one level, L0 or L1. At L0 nothing is rerun.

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
| Eligible, `final` scope | Every required check passed, and the task asks no more than L0 of each. A task that asks L1 of a required check, as the benchmark fixtures do, is not made eligible by an L0 grade in the final scope. |
| Score | None. The contract gives a score to a ranked result only, and a ranked result needs L1 on every required check. |
| Exclusions | None. Every check of the task is decided or is `missing`; nothing is set aside. |

## What level L1 means here

At L1 the grader does everything it does at L0, and then has the worker run the nominated attempt's checks again. A worker that can do this has the capability `Regrader` of `src/pilot/workers/base.py`: it says, without running anything, whether an attempt can be regraded, and it regrades one. The SiPath worker has it (`src/pilot/workers/sipath/regrade.py`). The simulated worker does not, and is graded at L0.

**What is run again on SiPath.** A new MCP server process is started, with the command and the environment of the jobs.

| Part | How | What it decides again |
| --- | --- | --- |
| The end of the flow | The attempt's own run is opened as a recorded run and forked, into a directory of the regrade, at the attempt selected for `extract`. Every step after it is run again in the fork with the parameters the job asked of it. On `gcd8` that is `signoff`. | DRC, density, LVS, antenna, setup, hold, design rules of timing, annotation, unconstrained endpoints: every check SiPath attributes to the signoff attempt. |
| The first step | Where SiPath attributes a check to the first step of the flow, that step is run again from the frozen inputs in a second new run. On `gcd8` that is `synth`. | The equivalence of the synthesized netlist with the RTL. |

SiPath forks a run only if every file its recorded steps wrote still has the digest SiPath recorded for it, so the rerun reads the attempt's own checkpoint and parasitics. The attempt's run directory is only read. Every file the rerun writes is in a directory of the regrade under `<worker>/regrades/`, which is removed when the regrade ends.

**What is held to the candidate.** A rerun counts only as a rerun of the candidate's own objects:

| Held | To |
| --- | --- |
| The run directory that is forked | It is the one whose job report has the digest the ledger records for the attempt, and its attempt graph is the `graph` artifact that report names, before the rerun and after it. |
| The layout (DEF) and the netlist the rerun wrote | The `def` and `netlist` artifacts of the report, byte for byte. |
| What the first step wrote again | The digest the attempt's run recorded for what that step wrote. |
| The environment and the inputs of both new runs | What was verified for the job: tool image, SiPath's version and code, PDK and release, threads, and the source, constraints and resolved description. |

The GDS stream is not compared. SiPath's writer stamps the time into it, so two streams of one layout have different digests. The DEF is the layout the comparison rests on.

If one of the first three does not hold, the rerun says nothing about the candidate: every check is `missing`, the verdict has no level, nothing is eligible and no cost is stated. The command names what differed. If the last does not hold, nothing is recorded (exit 1).

**Checks.** The rerun hands back a job report of its own (`pilot.job-report/v1`), which the grader stores. It states only what was decided again.

| The check | Status | Level achieved | Evidence |
| --- | --- | --- | --- |
| is one SiPath attributes to an attempt of the rerun | what the rerun's report states, by the table of L0 | L1 | the rerun's report; SiPath's signoff record of the rerun, or the attempt graph of the rerun of the first step |
| is the worker's own `flow`, `applied` or `activity_coverage` | read again from the rerun: every step that was run again ended selected; the parameters asked are the ones the attempt graph records, as the new server process loaded it; the power profile of the rerun covers enough | L1 | the rerun's report and its attempt graphs |
| was not decided by the rerun | what the stored report states, as at L0 | L0 | the stored report |

Every check is recorded as requested at L1. A required check that stayed at L0 was asked at L1 and did not reach it, so the verdict makes nothing eligible, and its level is L0.

The `engine` of a check is named where SiPath's signoff record names it in its `verification_scope`: KLayout for DRC, density and LVS, OpenSTA for the timing checks. Antenna and equivalence name none there and carry none.

**Costs.** The candidate's side of each cost is the one measurement the rerun's report states for it, computed from the attempts that were run again and no other: the setup slack and the cell area from the rerun of signoff, the clock period from the rerun of synthesis. A cost the rerun does not measure is left out. The baseline is not run again. Its side of each cost is read from its stored report, as at L0.

**Score.** A verdict carries a score only where the verdict contract gives one: the candidate is eligible, every required check reached L1 and the level its task sets, the task has a tolerance report, and the objective is exactly three costs of which one is stated in each of the platform's units of energy, time and area (plan §15). The terms are those three costs; the arithmetic is the contract's. An objective of two costs, as `gcd8` has, has no score.

**What is kept.** The rerun's report, SiPath's signoff record of the rerun and the attempt graphs of the two new runs go into the campaign's store, and the export carries them as evidence. The three files are SiPath's as written, except that the paths of the regrade's directory, the attempt's run, the worker's directory and the home directory are replaced by `<regrade>`, `<run>`, `<worker>` and `<home>`.

### What was measured

On SKY130 `gcd8`, SiPath 0.1.0, four threads, on a machine that was busy with other work: the regrade of the nominated attempt took 46 s, of which synthesis 30 s and signoff 11 s with a peak of 259 MB. All thirteen checks SiPath states were decided again and passed. Of the 36 measurements of the stored report, 32 were taken again with equal values; the tool seconds are the rerun's own; the three power estimates at default activity come from `extract`, which is not run again, and are absent. The DEF and the netlist were byte-identical, and no file of any job directory changed.

### Which level is asked

| `--level` | The worker | The grade |
| --- | --- | --- |
| left out | can regrade the nomination at L1 | L1 |
| left out | cannot | L0, and the command prints why |
| `L0` | any | L0 |
| `L1` | can | L1 |
| `L1` | cannot | refused with the reason, exit 2, before anything is written |

Whether a worker can is asked without running anything. The SiPath worker cannot regrade an attempt when:

- it holds no run whose job report is the one the ledger records for the attempt;
- the run's attempt graph is not the `graph` artifact of that report;
- the run records inputs SiPath could not verify. SiPath does not continue such a run from its checkpoints. **Every run on IHP SG13G2 is one**: SiPath records four rule deck files of that PDK as not verified. An IHP campaign is therefore graded at L0. Running the whole flow again would be another run, not a regrade of this one, and is not offered in its place;
- the flow was not taken to its end, or has a single step.

## What is recorded

For each scope, two things, in this order:

1. A `pilot.verdict/v1` record in the campaign's store. Its candidate is the nominated attempt with the run, the graph and the artifacts of its report. At L0 every check cites the candidate's job report as its evidence; at L1 a check that was run again cites the rerun's report and files instead. The evaluator is `pilot-grader` with the version of this package. The verdict is qualified against the manifest before anything cites it, and a verdict that did not qualify would not be recorded.
2. A `final_grade` event that names the attempt and cites the verdict by digest, with the scope, the level and the eligibility the verdict states, and the recomputed costs. The level is the lowest a required check reached, not the level that was asked.

By default the command grades every scope the manifest permits; `--scope` grades one.

```text
graded sky130-gcd8 in the development scope: attempt var.2, asked at L1, reached L1, eligible
verdict    sha256:...
recorded   event 31
checks     pass at L1: flow, applied, equivalence, drc, density, lvs, antenna, setup, hold, drv, annotation, unconstrained
cost       effective_period (ss_max, func): baseline 6.146, candidate 5.98 ns
cost       cell_area: baseline 1690.37, candidate 1702.1 um^2
rerun      46.0 s in all: synth 30.3 s, signoff 11.2 s and 259.1 MB at its peak
```

Where the level was left to the grader and is L0, a line `level` says why it was not asked higher.

`pilot verify` holds a grade to this afterwards, from the bundle alone: the grade states what its verdict states, and each cost it states is the one the carried job reports give. For an L0 grade those are the stored reports of the baseline and of the candidate; for an L1 grade the stored report of the baseline and the rerun's report that the verdict cites ([`docs/bundle.md`](bundle.md)).

## Once, and resumable

The ledger holds one final grade per grading scope, made at one level. Run again, the command finds the grade, prints it with `already recorded; nothing was written`, and changes nothing. Asked for another level than the recorded grade was asked at, it refuses (exit 2): a scope that was graded at L0 is not graded again at L1. Whoever wants the L1 grade asks for it first, which is what the command does when `--level` is left out.

The verdict is stored before the event is appended. If the command is interrupted between the two, the ledger says nothing of a grade and the next run grades again and records it, running the checks again where the grade is L1. The verdict of the interrupted run, and the evidence of its rerun, stay in the store; no event cites them, so no bundle carries them.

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
| The ledger was frozen under another contract revision or digest than this build implements. A grade appends to the ledger, and a ledger is extended under its own revision only ([`docs/engine.md`](engine.md)). This is compared before the ledger is replayed. | 1 | nothing |
| An artifact of the nomination is kept and could not be read: an I/O fault, a file that may not be opened. The scope stays ungraded, and the same command grades it when the file can be read. | 1 | nothing |
| The verdict, or an object of a rerun, could not be written into the campaign's store: a full disk, a directory that may not be written. The message names the object and the scope. | 1 | nothing in the ledger |
| `--level L1`, and the worker cannot regrade the nomination. The reason is given. | 2 | nothing; nothing was run |
| `--level` is not the level the scope's recorded grade was asked at. | 2 | nothing |
| The rerun could not be made: the server did not start or lacks `fork_run`, SiPath refused to fork the run (it names the file of the run that changed), a step did not end within the `probe` timeout, the rerun ran in another environment or from other inputs, or whether its tools have stopped is not known. | 1 | nothing in the ledger; the regrade's directory is removed |
| The rerun's evidence contradicts itself. SiPath says of one rerun four things: the attempt each step's job selected, the attempts it lists, the graph it wrote into the rerun's directory, which the verdict cites, and the files it answers with. A grade is made only if they agree, and agree with the candidate's own recorded graph: the chain the fork inherited is the candidate's in step, status, parent, parameters and metrics up to the attempt the fork was taken at; each step run again has one selected attempt, the one its job named, recorded the same way in the stored graph; a step whose job selected nothing has no attempt recorded as selected; the listing holds no attempt of a rerun step that no job selected; and the outputs are of the last selected attempt. Otherwise nothing can be said of the candidate from this rerun. A failed step is a result and is graded as one; a contradiction is not. | 1 | nothing; the scope stays ungraded and the same command grades it when the tool agrees with itself |
| Another grade or export is at work on the campaign. The command holds the campaign directory once, from before it reads the ledger for its first scope until the event of its last scope is written ([`docs/bundle.md`](bundle.md#one-command-at-a-time)). | 4 | nothing; nothing was read |

An artifact that is gone or changed is not a refusal. The grade is made and recorded, with every check `missing` and nothing eligible, and the command exits 0: it graded. The exit status says whether a grade was recorded, and the verdict says what the grade is.

Gone means that the worker keeps no file under the artifact's digest. A file that is there and could not be read is not gone: nothing is known of it, and a grade made at that moment would stand for good, because a scope is graded once. That is why a failed read ends the command with exit status 1 and records nothing.

## Decisions

| Decision | Reason |
| --- | --- |
| The grader reads the ledger only for which attempts to grade and which reports they ended with. | That much is the record of what was nominated. A grade taken from the controller's own grade events would not be independent of them. |
| A check passes only with every artifact of the candidate at hand. | Plan §5 asks L0 to check artifact identities. A report whose objects cannot be identified supports nothing about them. |
| Every check is `missing` when one artifact is not at hand, not only some. | A report does not say which artifact a check was made on, and at L0 none is opened to find out. |
| A candidate on the simulated worker is graded and is never eligible. | The simulation names a netlist and writes no file. There is nothing whose identity could be checked, and a simulated result should not leave the program as a screened candidate. |
| A stored report that is gone or changed refuses the grade; an artifact that is gone or changed is graded as `missing`. | Without its report a candidate has no run, graph or artifacts to name, and a verdict must name them. Without an artifact the verdict can still say exactly what is known. |
| An artifact that could not be read is neither: the command fails and the scope stays open. | Absence is a fact about the artifact. A failed read is a fact about one moment, and the plan counts it as an infrastructure failure (§14 G4), which is retried and not scored. |
| Checks are recorded as requested at the level the grade was asked at, not at the task's minimum level. | The request made of the grader is a grade at that level. What the task asks is in the manifest, and qualification compares the two. |
| One grade per scope, at one level. `pilot grade` takes the level, and by default the highest the worker can regrade at. | The ledger contract holds one `final_grade` per scope. A second grade at a higher level would have needed a contract change, and a campaign whose evidence says two things about one scope. |
| L1 on SiPath is a fork of the attempt's own run, not a run of the flow from the start. | A run from the start makes other objects, which may or may not come out the same; a fork at the extraction checkpoint runs the checks on the candidate's own layout and parasitics, and the DEF and netlist digests show that it did. |
| The first step is run again from the frozen inputs for the checks attributed to it. | Equivalence is decided by synthesis and by nothing after it. Synthesis of one source in one environment writes one netlist, so the rerun's netlist can be held to the digest the run recorded, and is. |
| A check the rerun did not decide is recorded at L0, not left out and not excluded. | What was established and at which level is then in the verdict: such a check was asked at L1 and reached L0, and blocks eligibility if it is required. |
| The worker's own checks (`flow`, `applied`, `activity_coverage`) are recorded at L1 when read again from the rerun. | They are readings of the run's record, and there is no tool to run for them. At L1 they are read from the attempt graph as a new server process loaded it, after SiPath held every recorded file to its digest, and from the attempts that were run again. What that does not establish is said below. |
| The baseline is not run again. | The verdict is of the candidate, and the verdict contract has no place for evidence about another attempt. The baseline's report is in the store under its digest, which the ledger records. |
| A rerun that was not of the candidate's objects is graded as `missing` everywhere, and recorded. | As for an artifact that is not at hand: the verdict can say exactly what is known, which is that nothing could be shown at this level. |
| A rerun that could not be made records nothing. | It says nothing about the candidate, and a scope is graded once. The command can be run again, or the grade asked at L0. |
| An IHP campaign is graded at L0, and L1 is refused there. | SiPath does not fork a run on that PDK (reported upstream as a gap). A full rerun would be a second run under the name of a regrade. |
| The files of the rerun are stored with the paths of this machine replaced. | They go into every export as evidence and cannot be withheld from one. |
| No score at L0, also for a fixture whose objective has energy, performance and area. At L1 a score only for an objective of exactly those three. | The verdict contract refuses a score below L1, and a score has those three terms and no other. The recomputed costs are in the `final_grade` event either way. |
| No exclusions. | An exclusion sets a check aside, and the check then has no level. L0 sets nothing aside; what it does not do is said by the level. |
| The time of the grade is the time it was made. | A verdict states when it was graded. The price is that a grade finished after an interruption leaves the earlier verdict in the store, cited by nothing. |
| The cost of one metric is computed by the function the visible grade uses (`pilot.controller.grade.cost`). | It is the contract's definition of a cost: one measurement, exact conditions, declared unit. A second copy could only differ from it. The check statuses and the verdict are the grader's own. |
| The command grades every permitted scope by default. | A campaign that declares both scopes needs both grades before its evidence is complete. |

## What it does not establish

- **At L0, that the checks hold on the design.** L0 shows that the stored reports, read again by another component, say what the search acted on, and that the objects they describe are the ones kept. Whether the tools reported truthfully is what the L1 rerun is for.
- **At L1, anything about the steps that were not run again.** The rerun starts from the attempt's extraction checkpoint. That placement, clock tree synthesis and routing would produce this layout again, or that placement would apply the density asked for again, is not shown: `applied` at L1 is the record read again, not the step repeated. Parasitics are not extracted again; SiPath holds the stored SPEF to the digest it recorded.
- **A second engine.** The rerun uses the engines the run used. That is L1. L2, which SiPath offers for SKY130 as additional signoff checks, is not made here.
- **A regrade of the baseline.** The baseline's side of every cost, and of a score, is its stored report's.
- **On the power fixture, by a run.** In the flow of `gcd8_power` the steps after `extract` are the power activity, the power profile and signoff, so a regrade runs the simulation and the profile again, and the energy per cycle and `activity_coverage` come from the rerun. This is tested against the stand-in server only. It was not run against SiPath, and whether the power profile of a rerun equals the first to the last digit is not known.
- **On IHP SG13G2, anything above L0.** See "Which level is asked".
- **An L1 grade from a bundle alone.** The rerun needs the attempt's run directory where it was made: SiPath's attempt graph records absolute paths, and a copied run cannot be forked.
- **The branch.** Which attempt was nominated, and from which attempts it descends, is the ledger's record. Replay holds it to a history a controller writes, and the grader takes the nominated attempt and the baseline from it without deriving them again.
- **A ranking of the plain fixtures.** `gcd8` has two costs and `ihp_add8` has two without an energy, so no verdict of theirs carries a score. The development scope is the only one the benchmark manifests permit.
- **Which artifact a check depends on.** One artifact that is not at hand takes every check with it, at either level: at L1 no rerun is started without all of them.
- **Whether a missing file was ever kept.** A worker answers a request for an artifact with its bytes, with nothing, or with a failure to read. The grader cannot tell a file that was lost from one that was never written, and treats both as not at hand.
- **The tolerance.** The calibration report a task cites is not opened. A grade states costs and no judgement of whether their difference is above the noise.
- **Anything about private references.** Phase A has none. A grade in the `final` scope reads the same reports, and reruns the same checks, as one in the `development` scope and differs in what it may make eligible.

Artifacts are read whole into memory to take their digests, which is adequate for the Phase A fixtures and not for a large layout.
