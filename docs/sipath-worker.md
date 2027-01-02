# The SiPath worker

`pilot.workers.sipath` runs a job with SiPath, through the MCP server SiPath ships (`sipath mcp`). It implements the same six calls as the simulated worker, so the controller does not know which one it is talking to. A seventh call, `artifact`, is the exporter's: it hands out the files a job kept, by digest ([the evidence bundle](bundle.md)). This page covers what a job is, how it maps onto SiPath, what happens when something stops, and what the worker cannot do.

It was written against SiPath at commit `5d7c2aa8ce5a036eebf5262ee31ac2356ca4a794`, the commit the plan cites. Nothing in SiPath was changed. What SiPath lacks is listed under [Upstream gaps](#upstream-gaps).

## Running a campaign

```bash
# 1. Build the manifest of a SKY130 fixture from what is installed here.
python benchmarks/sky130.py gcd8 --sipath-python /path/to/venv/bin/python --threads 12 --out build/gcd8

# 2. Measure the fixture's noise floor: 18 fresh runs in two thread profiles.
pilot calibrate build/gcd8/campaign.json --dir build/gcd8-noise \
    --worker sipath --worker-config build/gcd8/worker.json --alternative 6

# 3. Bind the report and run.
python benchmarks/sky130.py gcd8 --sipath-python /path/to/venv/bin/python --threads 12 \
    --calibration build/gcd8-noise/calibration.json --out build/gcd8-scored
pilot run build/gcd8-scored/campaign.json --dir build/run --worker sipath \
    --worker-config build/gcd8-scored/worker.json \
    --calibration build/gcd8-noise/calibration.json \
    -- python policies/grid/policy.py --name grid-density --build 0.1.0a1 --points 5
```

It needs SiPath installed in some Python environment, the open_pdks release SiPath locks, Docker, and SiPath's pinned tool image. `sipath toolchain --check` says whether the last three are in place. No model and no network are involved.

The manifest is built, not written, because it freezes identities: the digests of the design sources, of the PDK files the flow reads and of the tool image, and the thread count. `benchmarks/sky130.py` reads them from the SiPath package, from the installed PDK tree and from SiPath itself. `worker.json` holds paths of the machine it was made on and is not meant to be shared.

## What a job is

One job is one fresh SiPath run of the whole flow, in its own directory, with the job's knob settings.

| In the campaign | In SiPath |
| --- | --- |
| Knob `place.density` | Parameter `density` of step `place`, passed as `run_step variants: [{density: …}]` |
| The campaign seed | The parameters named in `seed_parameters`, by default `place.seed` |
| Attempt `var.2` with its cumulative settings | A new run (`open_run` on a new directory), every step run in order |
| `report.run`, `report.graph` | SiPath's run identifier and the identifier of the last selected attempt |
| A check | SiPath's signoff verdict for that check, plus the worker's own three |
| A measurement | A metric of the selected attempts, with a unit and its corner, mode and workload |

A job does not fork an earlier run. Each candidate is built from synthesis, so no candidate inherits anything from another and a campaign's results do not depend on the order it explored in. The cost is time: on GCD8 a job takes about 50 seconds, of which synthesis is 20. Forking from a shared prefix is a later optimization, and it has to be shown not to change results before it is used.

**The seed is not a knob.** A parameter listed in `seed_parameters` is set from the campaign seed. A job that tries to set it is refused, and preflight checks that SiPath's step has the parameter and that it takes an integer.

**Knobs are checked against SiPath before anything runs.** Preflight reads SiPath's own description of every step (`describe_step`) and refuses a platform profile that permits a knob SiPath cannot carry: an unknown step or parameter, a type SiPath does not take, a bound outside SiPath's, a choice SiPath does not offer. Every value of a choice is held to the parameter like any other value: its type, its bounds and its enumeration. The profile may be narrower than SiPath. It may not be wider.

### The worker's own checks

| Check | Fails when |
| --- | --- |
| `flow` | A planned step produced no usable attempt. The report then has no measurements: a flow that stopped measured nothing. |
| `applied` | The run did not use the parameters the job asked for. |
| `activity_coverage` | A workload-driven power profile annotated less of the design than `min_activity_coverage`, or reported a coverage that is not a share: not a finite number from 0 to 1. Stated only when the run has such a profile. A run that fails it reports none of the workload's measurements. |

`applied` exists because SiPath adjusts a parameter it cannot honour and says so only in a metric. On GCD8 a placement density of 0.45 is raised to 0.46, the lowest the design fits in. The run completes and passes signoff, and it is not the candidate that was proposed. The worker compares every parameter it asked for with what SiPath recorded for the attempt and, where SiPath reports the value a parameter took (`placement_density` for `place.density`), with that value. A run that differs fails `applied`, reports no measurements and says what differed in its summary. So does a run whose flow completed and whose selected chain holds no attempt of a step that was given parameters: nothing then shows what the step ran with. Whole numbers are compared exactly in whichever form they were written, so a seed one off is another seed, also where one side is `2000000001.0`.

SiPath cannot overrule these three: a check SiPath itself names `flow`, `applied` or `activity_coverage` is dropped from its verdict.

Anything SiPath did not state as `passed` or `failed` is `inconclusive`. A skipped or omitted check has not passed.

### Measurements

| Name | Unit | Conditions | Source |
| --- | --- | --- | --- |
| `setup_slack`, `hold_slack` | ns | corner, mode | Signoff STA per corner (`sta_wns_*`, `sta_whs_*`). Without a signoff step, the last step that reports timing. |
| `effective_period` | ns | corner, mode | The period synthesis was constrained to, less the corner's setup slack |
| `clock_period` | ns | mode | `synth_period_ns` |
| `cell_area` | um^2 | | `cell_area_um2` of the last attempt |
| `utilization`, `wirelength_hpwl`, `instances` | ratio, um, cells | | Last attempt |
| `power_default_activity` | W | corner | OpenROAD's estimate at default switching activity. No workload stands behind it. |
| `power_workload`, `power_workload_peak` | W | corner, mode, workload | The power plugin's profile of the supplied stimulus |
| `activity_coverage` | ratio | corner, mode, workload | Fraction of pins the stimulus annotated |
| `energy_per_cycle` | pJ | corner, mode, workload | `power_workload` times the clock period |
| `tool_seconds` | s | | Sum of SiPath's per-attempt times |

A value that is not a finite number is not reported. Nothing is estimated in its place.

`power_default_activity` and `power_workload` are different quantities under different names on purpose. Plain GCD8 has only the first and so cannot stand in an objective that costs energy. The power fixture has both.

If coverage is below the bar, the three values that depend on the stimulus are withheld and the coverage itself is still reported.

### Artifacts and readable reports

The GDS, DEF, netlist, signoff summary, the SPEF of each extracted corner and SiPath's attempt graph are copied into `worker/artifacts/sha256/<aa>/<digest>` and listed in the report by role, digest and length. A path SiPath names is used only if it resolves to a regular file inside the job's own run directory.

A policy may read the flow summary, the signoff verdict, the placement and extraction metrics and the three signoff timing reports. They are written when the job ends, with the run directory and the home directory replaced by `<run>`, `<job>` and `<home>`, and cut at 262,144 characters. `read` serves those files and nothing else: it looks a reference up in an index and never builds a path from it.

## Jobs outlive the controller

`submit` writes `worker/jobs/<lease>/job.json` and starts a **runner**: a detached process that owns one MCP session for one job.

```text
controller ── submit/poll/cancel ──► files in worker/jobs/<lease>/ ◄── runner ── MCP ──► sipath mcp ──► tool containers
```

The controller-side calls only read and write files, so any controller process can stand in for another.

| File | Written by | Meaning |
| --- | --- | --- |
| `job.json` | `submit`, once | The lease, the specification digest and the plan: steps, parameters, expected environment |
| `state.json` | created once, then replaced under the job's lock | `running` with the runner's process identity and current step, or a final state |
| `report.json`, `reports/` | the runner | The job report and the texts a policy may read |
| `cancel` | `cancel` | A request to stop |
| `calls.ndjson` | the runner | Every MCP call with its arguments, its duration and the digest of its answer |
| `run/` | SiPath | The run directory |

`state.json` can be created only once (a hard link to a unique temporary file). Whoever creates it owns the lease. That is what makes "at most one job per lease" hold across crashes:

| What happened | What the next controller finds | What it does |
| --- | --- | --- |
| Controller died after the job started | `state.json` says `running`, the runner is alive | Adopts the job (`reattached`) |
| Controller died, the job finished meanwhile | A final `state.json` | Collects the result (`collected`) |
| Controller died between writing `job.json` and the runner starting | `job.json`, no `state.json` | Waits two seconds, then creates `state.json` itself as `failed`, `infrastructure.worker_lost`. A runner that starts late finds the lease taken and exits. |
| The runner died | `running`, and no process with the recorded identifier and start time | Ends the recorded server process group if it is still the same process, ends the run's tool containers, and marks the job `failed`, `infrastructure.worker_lost`, transient |
| Whether the runner lives cannot be determined | `running`, and the system gives no answer | Raises a transient error and changes nothing. "Cannot tell" is never read as "gone". |
| `job.json` or `state.json` is damaged | A file that is not a JSON object | Raises an error. A damaged record is never read as "no job". |

A process is identified by its identifier and its start time together. An identifier alone can be reused by an unrelated process. The start time is read where the system keeps it as a fixed number: from the proc filesystem on Linux (clock ticks since boot), from `ps` elsewhere.

A state the worker has written is final. The worker gives a job up, and the runner replaces the state, under the same lock, and the runner replaces it only while it still says that this runner is running the job. If the worker was wrong about a runner, the runner finds the job taken at its next write, ends its server and the run's containers, and stops without writing. A job that was reported lost therefore never turns up as succeeded later, and never runs beside its retry for longer than one poll interval.

A lost job is an infrastructure failure. It is not charged to the candidate, and the engine's retry rule decides whether it runs again under a new lease.

**A job is lost only once its tools are known to be gone.** A retry must never run beside the tools of the job it replaces. Ending a run's tool containers therefore counts only when a later listing shows none left: a stop that failed, a listing that failed and a listing that timed out are all "not known". While it is not known, the worker records nothing, `lookup`, `poll` and `cancel` raise a transient error, and the job stays what it was. The controller stops with that error, and the next `resume` tries again. The same holds at the other ends of a job. A runner that finished but could not see its containers gone says so in its final state (`tools: unknown`), and the worker confirms the cleanup before it hands the result on. A probe whose cleanup is not confirmed admits nothing.

### Stopping

`cancel` writes the request and returns. The runner sees it at its next poll, asks SiPath to cancel the step (`cancel_job`) and waits `timeouts.cancel` seconds. If SiPath has not stopped by then, the runner ends the server's process group and the tool containers of this run. The job is `cancelled` only after that, so the controller's rule holds: a cancellation is complete when the worker confirms the job stopped.

Tool containers are ended by label. SiPath labels each container with the directory it works in, and only containers whose directory lies inside this job's run directory are touched. Another SiPath run on the same machine is never affected.

## Which failures are whose

| What happened | State | Code | Charged to the candidate |
| --- | --- | --- | --- |
| A step ran and none of its attempts succeeded | `succeeded`, with `flow: fail` | | Yes: `check_failed` |
| A signoff check failed | `succeeded`, with that check `fail` | | Yes: `check_failed` |
| SiPath changed a parameter | `succeeded`, with `applied: fail` | | Yes: `check_failed` |
| SiPath refused a call, or a step's job failed with no attempt recorded | `failed` | `infrastructure.tool_error` | No |
| The run's environment or inputs differ from those verified at preflight | `failed` | `infrastructure.tool_error` | No |
| SiPath's answers are not about this job, or contradict each other: a status for another job, run or step, a selected chain that is not the steps that ran, a stored graph that records the chain otherwise, outputs of another attempt or of a head that is not selected | `failed` | `infrastructure.tool_error` | No |
| A power profile was made from a testbench that is not the task's visible workload | `failed` | `infrastructure.tool_error` | No |
| The server died or stopped answering | `failed` | `infrastructure.worker_lost`, transient | No |
| The runner died or was terminated | `failed` | `infrastructure.worker_lost`, transient | No |

SiPath ends a step's job as `failed` both when every attempt of the step failed and when the step could not be run at all. The worker tells them apart by whether an attempt of the step was recorded. That is the best signal available and it is not exact: an attempt that fails because its container was killed is recorded like one that fails on a design error. See [Upstream gaps](#upstream-gaps).

## The execution environment

The engine refuses to run when the worker's effective environment differs from the manifest's in any field. For this worker the effective environment is what SiPath records as a run's provenance, and SiPath writes that record only once a step has run. So `environment()` runs a **probe**: it opens a throwaway run, runs the first step of the flow and reads the record. That takes about 20 seconds on GCD8 and happens at every `run` and `resume`.

**A worker probes once.** The environment it reports, the setup it states for a calibration report and what it holds every job to are all read from that one probe. Nothing is admitted on one reading and run on another. A new controller makes a new worker, and with it a new probe.

**The probe is held as a job is.** Every status the server gives for the probe's step must name the probe's own job, run and step; an answer about anything else ends the probe with an error that is not transient, after the job was asked to stop and the server and its containers were ended. The probe's limit (`timeouts.probe`) is a moment on the worker's clock: no wait between two status calls runs past it, the call made on reaching it is the last that can end the probe in time, and a worker that wakes more than the engine's 0.25 s allowance late asks no more. The limit bounds the waits. The calls themselves come on top: starting the server takes at most `timeouts.start`, and each call to it at most `timeouts.call`, so a probe can take longer than `timeouts.probe` by the time its calls take.

| Field | Where it comes from |
| --- | --- |
| `images` | The tool image's identifier as Docker resolved it |
| `container_arch`, `emulated` | The platform the container ran as, compared with the host's architecture |
| `threads_per_trial`, `threads_per_tool` | The thread count SiPath recorded, which must equal the `threads` setting |
| `runtimes.sipath` | SiPath's version and the digest of its code |
| `runtimes.pdk` | The PDK variant and the open_pdks release, which must be the one SiPath locks |
| `runtimes.openroad`, `runtimes.mcp`, `runtimes.python` | As the server reported them |
| `hardware_class`, `host_arch`, `cpus_per_worker` | This machine |

Every job is then checked again: the provenance of its own run must equal the probe's in image, platform, thread count, CPU allocation, SiPath code, PDK release and runtime, and its PDK must be the release SiPath locks. SiPath states that with `pdk_release.match`, and only a plain `true` confirms it: a record that leaves the member out, or gives it as anything else, is refused at preflight and fails a job, like a stated mismatch. A job that ran under anything else fails with `infrastructure.tool_error` and names what differed. A changed image, thread count or CPU allocation can therefore not slip into a campaign between two jobs.

### The design is the task's

The manifest freezes the digests of the design source and of the implementation constraints. The `design` setting only says where SiPath finds a design. So the probe also reads what SiPath recorded as the run's inputs, and refuses to go on unless a file with the source's digest and a file with the constraints' digest are among them. A worker pointed at another design, or at an edited file under the same name, is refused by the probe, before a campaign directory exists.

Every job is held to the probe's inputs in the same way: the design name, SiPath's digest of the resolved design description and the digest of every input file must be the ones the probe saw. A description edited between two jobs fails the next job.

Where a job has a workload-driven power profile, the power step's own record names the testbench it simulated and that file's digest. It must be the digest of the task's visible workload, and the `workload` setting must be that workload's identifier. Power measured with another stimulus is not reported under the task's workload.

SiPath records a file by the first 16 hexadecimal digits of its SHA-256 digest. The comparison is therefore of 64 bits, not 256. The testbench is recorded in full.

### The platform is the manifest's

The design names its PDK, and nothing in a job says which platform the manifest froze. So the probe also holds the manifest's platform profile to the run SiPath just made (`pilot.workers.sipath.binding`). Nothing in the comparison names a platform: every member compared is data of the profile.

| Member of the profile | Held to | A refusal says |
| --- | --- | --- |
| `pdk.name` | the PDK SiPath resolved the design for | `/platform/pdk/name is not the PDK SiPath resolves the design for` |
| `pdk.revision` | the release SiPath states of the installed tree: it is the revision or one of its words | `/platform/pdk/revision does not name the PDK release SiPath states` |
| `decks.drc`, `decks.lvs`, `decks.antenna` | each is the SHA-256 of one file, the deck of that check, which the `platform_files` setting names; the file of that name that the run read must have that content. Two checks may name one file | `/platform/decks/lvs is not the content of the file the run read as that deck` |
| `extraction.rules`, `libraries[N].digest` | each is the digest of a set of files, which the `platform_files` setting names | `/platform/libraries/0/digest is not the digest of the installed files that 'platform_files' names for it` |

A digest of a set does not say which files it is of. The `platform_files` setting names them by their paths below the PDK tree, and the digest is the canonical digest of the object that maps each name to the file's `sha256:` digest (`binding.files_digest`; `benchmarks/manifests.py` builds a profile with the same function and writes the names into `worker.json`). A named file the run read is hashed where SiPath read it and held to the 16 digits SiPath kept, so a file exchanged since is found. One the run did not read, such as the technology LEF of a corner the flow does not use, is hashed in the tree SiPath states it ran on. A set the settings name no files for, or none that the run read, cannot be held to anything and is refused as that.

So a SKY130 manifest whose worker is pointed at an IHP design is refused, and the reverse, also where the design's sources were made to match: the first member compared is the PDK. A deck or a library file that changed since the manifest was built is refused by the member it belongs to. A refusal names the member of the manifest and repeats no path, no digest and no other supplied value.

Every job is then held to the probe's inputs, as above, and those include every PDK file SiPath read. A PDK file that changes between two jobs fails the next job.

**Before anything exists.** With this worker, `pilot run` asks a worker made in a scratch directory for its environment before it creates the campaign directory. That takes the probe, so a design source or a platform that is not the manifest's is refused with exit status 3 and nothing is left behind. Only that is refused early, and an environment that differs, as follows. A probe that could not be made at all says nothing about the manifest: a server that does not start, a design the server does not list, a step its flow does not have. Then the campaign is created, the fault is told by the run where it meets it, and the campaign can be resumed once the fault is put right. What the probe then states must be what the manifest declares: the tool image, SiPath's version and code, the PDK and its release, the threads and the architecture. A difference is refused the same way and names the members that differ, such as `/images/0/digest` or `/runtimes/pdk`, without either value. `pilot calibrate` asks the same of the worker of the declared thread count before its directory exists; it compares no environment, since its report states the one it measured in. `pilot resume` makes the campaign's worker, whose probe refuses before the engine writes an event; the command stops with exit status 4 and the ledger as it was. The engine's own preflight still compares the environment and records the comparison, as before.

The server does not inherit the operator's environment. It gets `PATH`, `HOME`, what Docker needs, the `env` setting and the thread count. A `SIPATH_*` variable in the operator's shell cannot change a result unnoticed.

Only SiPath's Docker runtime is supported. A native toolchain has no image identifier to pin, and the probe refuses it.

### Time

The worker reports wall time: the runner's elapsed time for the job. It reports **no CPU time**, because SiPath records none. The result shows `cpu_seconds` as `null`, as the engine already does for an unreported time. So that a limit is never silently unenforced, preflight now refuses a task that sets `max_cpu_seconds` against a worker that does not report CPU time.

## Calibration

`pilot calibrate` measures a fixture's noise floor as plan §4 A5 describes. In the manifest's thread profile and in each alternative it runs the baseline `--repeats` times at the first seed and once at every other seed. With five seeds, five repeats and one alternative that is 18 runs. Every run is a new lease, so a new run directory: nothing is reused.

The report (`pilot.calibration/v1`) keeps every run with its state, the thread count and the seed the run itself recorded, the digest of its job report and its raw values. Per profile it states, for each metric and for the composite log gain:

- the **repeat range**, over the runs at the repeated seed;
- the **seed range**, over the first run of each seed;
- the **resolution**: the manifest's reporting resolution, or for the log gain what one reporting step of every cost amounts to;
- the **tolerance**: the largest of the three.

Every log gain is measured against one reference, the first scheduled run of the repeated seed. Profiles are never pooled. How they differ is reported apart, as the log gain between their references.

The resolution of the log gain exists only where one reporting step is smaller than every reference cost. A step as large as the cost it is reported in has no logarithm to give, and a cost with no stated resolution has no step at all. The composite is then uncalibrated, however still the runs were. `pilot calibrate` refuses at the start a manifest that states no resolution for a cost. The same holds for a positive step so small beside the value that the bound is not a positive double: a resolution is never reported as zero, and the composite is uncalibrated.

A run is **usable** when its job succeeded with a clean exit, its report is a valid record, no required check failed, and the run recorded the seed it was asked to run at. Any other run stays in the report, lists no measurements, and leaves the profile's composite uncalibrated. No value is estimated around it. `pilot calibrate` exits 1 in that case and still writes the report. A usable run also states no failure code and no wall time above the step limit: `pilot.contracts` refuses a report in which a usable run carries a code, and the summary counts no run that is recorded as over its limit. A worker that answers with something else than a code where a code belongs (an empty string, a number, a boolean, text that is not an identifier) has not stated none: the run is recorded as failed with `infrastructure.tool_error` and no report.

**The seed must be shown, not assumed.** A worker that applies no seed (`seed_parameters` empty) would run every "seed" as the same run and measure a seed range of zero. Calibration refuses it before any job is started. For every run the worker reports the seed its selected chain recorded, and a run whose recorded seed is not the scheduled one, or cannot be established, is unusable.

**A worker's answers are held as the engine holds them.** Every answer to `lookup`, `submit`, `poll` and `cancel` must be about the lease, the specification and the job that were asked about. An answer that is not is recorded as a `quarantined` run with the reason, under the job that was asked about, and nothing in it is used. A job that reports success with an exit status that is not clean is recorded as failed with `infrastructure.tool_error`.

**A run is not waited for without end, and an overdue run is never a sample.** The step limit, `measurement.timeouts.step_seconds`, is a moment on the command's clock. Every wait is cut to end there, so a poll is sent when the limit is reached whatever `--poll-interval` is, and the clock is read again on waking. An answer to that poll that the run ended is in time. Otherwise the run is cancelled and recorded with `infrastructure.step_timeout` and no report, whatever the cancellation then finds, also a finished run. A command that wakes more than a quarter of a second past the limit (the engine's `WAKE_GRACE`) sends no poll and stops the run. A run that reports a wall time above the limit is overdue by its own account, whichever call returned it, and is recorded the same way. The schedule goes on and the profile is not calibrated. If the job has not confirmed that it stopped after a further 120 seconds, the command ends with an error and starts nothing more. The same command later makes an overdue run anew, under a lease of its own, and never uses the old one. One command therefore takes at most the number of scheduled runs, times three (a lost run is made again at most twice in one call), times the step limit plus the 120 seconds a stopped job may take to confirm, and 120 seconds more for every job an earlier command left unfinished.

**A job is a sample only if its end in time was recorded.** That cannot be told from the job afterwards: a run stopped for its time may answer the stop with a success and a short wall time, and a run nobody watched may have taken any time. So the command keeps a journal, `calibration.leases`, in each profile's worker directory, and writes every state as one atomic replacement of that file:

- a lease is recorded as `open` before a job is started under it. If that cannot be written, the job is not started;
- it becomes `settled` when the command that started the job has watched it end within the limit;
- it becomes `excluded` when the job passes its limit, before the stop is asked for and before anything is printed.

A later command uses a job again only if its lease is `settled` for the specification the run is scheduled with, and the worker still holds that job as ended. A lease still `open` was left by a command that ended before its job did, or before it could record the outcome. A job under a calibration lease that the journal does not hold was started by nobody the journal knows. Neither is ever a sample: the job is asked to stop if it still runs, and the run is made anew under a lease of its own. So is a lease settled for another specification, and a settled lease whose job the worker no longer holds: a lease is opened once and never stands for a second job. A write that fails therefore never makes a sample, because the lease stays what it was. The cost of the rule is one run: a job that was running when a command was interrupted is made again, also if it would have ended in time.

**Nothing is started beside a job that may still run.** Before a command starts its first job, in any thread profile, it does two things in every profile. It excludes every lease the journal holds as `open` and sees each excluded job stopped. Then it looks at every lease a run of its schedule may use, all 64 of each run and not only up to the first unused one, because a command that ended between recording a lease and starting its job leaves a gap, and a job of a later lease may be running behind it. A job found there that the journal does not record as ended in time is excluded and seen stopped. A job that does not stop within 120 seconds, or a worker whose answer about such a lease is not about it, ends the command with nothing started.

**The journal is read as what this code writes, or not at all.** Each member is a lease of the form calibration gives its leases, one of the four states and the digest of a specification. A file that holds anything else cannot be read, and then nothing is started. At every write the command also checks that the file is still the one it last read or wrote, and that the lease is in a state the new one can follow: nothing that was excluded becomes a sample again, and a lease is settled only by the command that opened it.

**One calibration at a time works in a directory.** The rules above hold only if one command at a time reads the journal, starts jobs and writes it: two commands that both found a lease empty would both take the one job for their own, and the later one would time it from the wrong moment. So `pilot calibrate` holds its `--dir` from before anything in it is read until the report is written, and the measurement itself holds every profile's worker directory for as long as it runs. A second command on the same directory stops at once with exit status 4, says that another calibration is at work, and has read and changed nothing there; the same command succeeds once the first has ended. The hold is an advisory `flock` on the directory itself. It is the operating system's, so it ends with the process however the process ends: nothing has to be cleared after a crash, and there is no lock file to remove. It is not passed to the processes a worker starts, so a job that outlives its command does not keep the directory. Two directories are independent.

**The report is held to the runs it lists.** The derivation is one function (`pilot.contracts.noise`), used to write the report and to check it. A report is valid only if every run's log gain, the reference, each metric's ranges, the composite's ranges, resolution and tolerance, the gating tolerances and the gains between profiles are the ones its listed runs give. No job may stand behind two runs. A report that states a smaller tolerance than its runs support is not a valid record, so it cannot be bound to a manifest.

Nothing is started for input that cannot be calibrated: a manifest with no objective, with fewer than two seeds or with a cost that has no resolution, a `--repeats` below two, an alternative profile that is not a positive thread count, a poll interval that cannot be slept (not a positive number, not finite, or above 3600 seconds), unusable worker settings and an `--out` whose directory does not exist are all refused with exit status 2 before a directory is made. The report is written whole: to a temporary file beside its destination, then moved into place. If that fails the command exits 4, says that the report was not written, and the same command later reuses every run.

Interrupted, the same command continues: a lease is a function of profile, seed and repeat, so runs already made are found and not repeated. A lease is also a function of what the runs are made with: the manifest, the worker's settings, the setup the worker states, the environment the worker reports and the specification of the run itself, so also its configuration. The same command in the same directory after a setting, the baseline configuration, the design or the tool image changed therefore starts afresh, and old runs are never mixed into a report about the new environment.

A run lost to a transient infrastructure fault is made again under a lease of its own, at most twice in one invocation. A later invocation walks past the lost runs and tries again, so an outage that has ended does not leave a profile that can never be completed.

### Binding

A task cites its calibration report by digest. `pilot run --calibration FILE` checks that the report is the one cited, that it was measured with the same kind of worker the campaign runs on, that it measured this task, platform, objective, scorer and resolution over the manifest's own seeds, that the report measured the campaign's own baseline (no knob set) and names the task's source and platform as the manifest does, that the worker's setup is the one the report records, that one of its profiles ran in exactly the environment the manifest declares, that this profile is calibrated, and that the objective's tolerance is not below the profile's gating tolerance. The report is copied into the campaign directory and checked again at every `resume`. The report must also have been written under the contracts this version runs under, revision and digest, and none of its samples may have taken longer than the manifest's step limit. Every comparison of the binding is made as JSON: `true` is not 1, a member that is absent is not one that is null, and 1 and 1.0 are one number. Where the worker's setup differs from the report's, the members that differ are named by their path and never by their value.

**Setup.** A worker states what its results depend on beyond the manifest, and the report records it under `fixture.setup`. For the SiPath worker that is the settings that change a result (`through`, `seed_parameters`, `mode`, `workload`, `power_corner`, `min_activity_coverage`) and an identity of the inputs SiPath resolved: the design name, SiPath's digest of the design description and a digest over the name and content of every input file. It holds no path and no environment value. `pilot run` and `pilot resume` ask the worker that runs the campaign, and refuse a report measured with another setup, naming the members that differ. `pilot run` first asks a worker made in a directory of its own, so that a report that does not fit is refused before the campaign directory exists. That early check admits nothing: the campaign's own worker is asked again when it is made, before the engine starts, and its jobs are held to the probe it answered from. A design that changes between the two is refused with exit status 3 and no job. A report for one design, one coverage bar or one flow length therefore does not back a campaign with another. SiPath's digest of the design description covers resolved paths, so a report is bound to the checkout it was measured in, as it already is to the machine through the environment.

**Scorer.** The report records the scorer's name and revision. A tolerance measured for one scorer revision says nothing about the gains another computes.

**Resume.** The campaign's copy of the report is part of the campaign. `pilot resume` of a campaign on a real worker whose task cites a report stops with exit status 3 when that copy is gone, before it asks the worker anything or appends an event. Putting the report back lets the same command go on. Whether a report is needed follows from the manifest and the worker, never from what happens to be in the directory: `pilot run` records the digest of the report it was given in `run.json`, and a campaign that was started with a report, or whose task cites one on a real worker, does not go on without its copy. The copy must still be that report when the campaign's own worker has been made, on `run` and on `resume`: a copy taken away or exchanged meanwhile stops the command with exit status 3 before any job.

The kind of worker matters because the simulated worker reports whatever environment the manifest declares. A report measured with it would otherwise pass as evidence about a real tool.

Everything `pilot run` can refuse without running anything is refused before the campaign directory is created: settings the worker cannot use, a limit on a time the worker does not report, and a calibration report that does not fit. A refusal leaves nothing behind to trip over on the next try. Settings the worker cannot use include what no process can be started with: a server command or an environment entry with a NUL character, an environment name that is empty or holds `=`, and a server program that is not a file that can be run. `pilot calibrate` refuses the same before its directory exists, and `pilot resume` refuses such saved settings with exit status 2 before any call or event. What only the server can tell comes in two kinds. A design source or a platform that is not the manifest's is found by a probe that `pilot run` makes in a scratch directory before the campaign exists ([above](#the-platform-is-the-manifests)), and that refusal names the member of the manifest and never what it holds. A design the server does not list or a step its flow does not have is found by the probe of the campaign's own worker, after the campaign exists; that refusal names the setting and never what it holds, and the campaign is resumed once the setting is corrected in `run.json`. On `pilot resume` both are found by the campaign's own worker before any event.

With the SiPath worker a task that cites a report must be given it. A task that cites none is uncalibrated: it runs, and its results cannot be ranked.

The report cannot cite the manifest that cites it. It records the digests of the task (with its tolerance report cleared) and of the platform profile instead.

## Settings

`--worker-config FILE` is a JSON object.

| Setting | Meaning | Default |
| --- | --- | --- |
| `server` | Command that starts SiPath's MCP server, as a list. Its program is made absolute and must be a file that can be run; no word holds a NUL character. | required |
| `design` | An example name SiPath lists, or the path of a design file | required |
| `threads` | Threads SiPath may use for one job | required |
| `through` | Last step to run | the whole flow |
| `seed_parameters` | Step parameters set from the campaign seed | `["place.seed"]` |
| `mode` | Mode stated on timing measurements | none |
| `workload`, `power_corner` | Workload and corner stated on a power profile's measurements | none |
| `min_activity_coverage` | Least fraction of pins a workload must annotate | `1.0` |
| `platform_files` | The files the platform profile's set digests are of: `{"libraries": {<library>: [paths]}, "rules": [paths], "decks": {<check>: path}}`, each a plain relative path below the PDK tree (a deck of SiPath's own by its path below the package). A library, the extraction rules or a deck with no file named is refused by the probe: a digest that is merely found among the files a run read does not say what it is the digest of, so a profile with the digests of two decks exchanged is refused. | none |
| `env` | Extra environment for the server. A name is not empty and holds no `=`; neither a name nor a value holds a NUL character. | none |
| `poll_seconds` | How often the probe and the runner ask SiPath for a status: a positive number of at most 3600. This is the worker's own wait, not the controller's `--poll-interval`. | `0.5` |
| `timeouts` | `start`, `call`, `cancel`, `probe`, `handover`, in seconds: each a positive number of at most 86400 | 60, 120, 60, 900, 30 |

An unknown setting is refused.

## Running an attempt's checks again

The final grade at level L1 asks the worker to run the nominated attempt's checks again ([`docs/grader.md`](grader.md#what-level-l1-means-here)). The worker interface has an optional capability for that, `Regrader` in `src/pilot/workers/base.py`: `regrade_refusal` says whether an attempt can be regraded and runs nothing, `regrade` does it and hands back a job report of the rerun, the level each check reached, the engine, and the files that are its evidence. A worker without the two methods is graded at L0. The SiPath worker's implementation is `src/pilot/workers/sipath/regrade.py`, a module of its own beside the worker: it starts its own server process and touches no job.

| | |
| --- | --- |
| Where it runs | `<worker>/regrades/<job directory>-<random>/`, with `tail` for the fork of the attempt's run and `head` for the new run of the first step. The directory is removed when the regrade ends, however it ends. |
| What it reads | The job directory of the attempt: `report.json`, `job.json` and the run. Nothing in it is written. |
| What it needs of the server | The tools of a job and `fork_run`. |
| Time | Each step that is run again is bounded by `timeouts.probe`, as the probe's step is. A step that does not end in time is asked to stop, the server and the containers of both runs are ended, and nothing is recorded. |
| Containers | A regrade ends the tool containers of its two run directories and confirms that none is left. If that cannot be confirmed the regrade fails, and nothing is recorded. |
| Paths | The files kept as evidence have the regrade's directory, the attempt's run, the worker's directory and the home directory replaced by `<regrade>`, `<run>`, `<worker>` and `<home>`. Paths of the SiPath installation and of the PDK stay as SiPath wrote them. |

## Tests

The worker is tested without any EDA tool against `tests/support/fake_sipath.py`, a stand-in MCP server that speaks the same protocol with the answer shapes recorded from SiPath. It runs nothing, and it can misbehave on request: hang, ignore a cancellation, die mid-step, fail a step, refuse a tool, change its flow or its provenance, raise a density, write another layout the second time, record an input as not verified. It reopens and forks a recorded run as SiPath does, and refuses to fork one whose files changed. That is what CI runs.

The worker lists and stops tool containers through the Docker CLI. Every test except the live ones runs with a stand-in `docker` first on `PATH` (`tests/conftest.py`), which lists nothing unless a test says otherwise. The tests need no Docker daemon, cannot stop a real container, and can script a listing or a stop that fails.

The same behaviour is then shown against real SiPath by `tests/test_sipath_live.py`, which is skipped unless `PILOT_SIPATH_PYTHON` names an interpreter that imports SiPath, and by the runs recorded under [`benchmarks/evidence`](../benchmarks/evidence).

## Decisions made in A3

| Decision | Reason |
| --- | --- |
| A small MCP client of our own, over stdio, with no MCP library. | The protocol subset needed is four messages. A dependency would be one more thing to pin, and the harness must stay free of model tooling. |
| One detached runner process per job. | SiPath's server keeps a job in its own memory. Whoever owns the session must outlive the controller, or every controller crash loses the job. |
| A job is a fresh run of the whole flow. | Independence between candidates is worth more in Phase A than the time a shared prefix would save. |
| The seed is set by the harness and cannot be a knob. | A policy must not choose the seed it is measured at. |
| A run that did not use the asked parameters fails a check and reports no measurements. | Its numbers belong to another configuration. |
| A failed step is charged to the candidate only if an attempt of it was recorded. | The best available signal for "the tool ran". See the upstream gap. |
| The environment is what SiPath recorded, obtained by running the first step. | What was configured is a claim. What a run recorded is evidence. |
| Every job's provenance is compared with the probe's. | Preflight alone would not notice an image that changed between two jobs. |
| A task may not limit CPU time against a worker that reports none. | A limit that can never be reached is worse than no limit. |
| With a real worker, a cited tolerance report must be shown and must fit. | Otherwise the tolerance is an unverified number. |
| A state the worker wrote is final, enforced by a lock and an ownership check in the runner. | Telling that a process is gone can go wrong. Being wrong must not let a lost job come back or run beside its retry. |
| Not knowing whether a runner lives is an error, not a loss. | Giving up a live job costs a run. Waiting costs a poll. |
| The calibration report states ranges and tolerances, and the contract's rules recompute all of them from the listed runs with the function that wrote them. | A report that states anything its own runs do not support is refused. |
| A report records the worker's setup and the scorer, and a campaign's worker is probed for the same setup. | A tolerance is evidence about one design, one flow and one scorer. Nothing else may borrow it. |
| The task's source, constraints and workload digests are looked for in what SiPath recorded, at preflight and in every job. | The manifest's digests are claims until a run is shown to have read those files. |
| Cleanup counts only when a listing shows no container left, and a job is not lost before that. | A retry beside the tools of the job it replaces would be two runs on one lease's behalf. |
| Evidence that is not about the job fails the job as a tool error. | Measuring another job's attempt would be worse than measuring nothing. |
| Calibration refuses a worker that applies no seed and checks the seed every run recorded. | A seed range over runs that did not vary the seed is zero and means nothing. |
| The selected chain must be in the graph SiPath stored, attempt for attempt, and the outputs reply must state the head as selected. | The server's summaries, its stored graph and its outputs reply are three accounts of one run. A run they disagree about measured nothing that can be named. |
| Only a plain `true` confirms the PDK lock. | An unknown is not a confirmation. |
| A worker probes once; the campaign's own worker is the one held to the report. | A check made on one worker says nothing about another, however alike their settings. |
| The stored graph is compared as JSON: `true` is not 1, and an attempt kept under another identifier is not that attempt. | Python's equality would let a graph that records a seed as `true` agree with a report of seed 1. |
| A calibration job is a sample only if the journal records that it ended in time; a lease is recorded as started before its job is, and as overdue before the job is stopped. | A job may answer the stop with a success, and a process may end at any point. Eligibility that is recorded as it is established cannot be lost to a failed write or an interrupted message. |
| Nothing is started while a job an earlier command left unfinished may still run, in any thread profile. | A new run beside an old one is not the measurement the schedule describes. |
| One calibration at a time works in a directory. A second one is refused before it reads anything, by an operating-system lock on the directory that ends with its process. | A worker hands back the job a lease already holds, so two commands that found the same lease empty would both take one job for their own. No order of file writes can prevent that; one writer can. |
| Every lease a scheduled run may use is looked at before anything is started, not only the leases up to the first unused one. | A command that ended between recording a lease and starting its job leaves a gap, and a job may be running behind it. |
| A settled lease is a sample only for the specification it was recorded with, and only while the worker holds its job. A lease name is never used for a second job. | The journal is the only record that a job ended in time. An entry for another specification, or for a job that is gone, records nothing about the job that is there. |
| A setup is compared as JSON, member by member, and what differs is named by its path. | Python's equality takes `true` for 1, so a report could state a boolean where the worker requires a number. |
| A code that is not a code makes a run unusable. | What it was meant to say is not known. Erasing it would turn the run into a sample. |
| A report binds only under the contracts it was written with, and only if no sample took longer than the campaign's step limit. | A tolerance from other schemas, or from runs the campaign would have stopped, is not this campaign's. |
| The worker's own waits are bounded numbers, and a refusal of settings repeats nothing that was supplied. | A wait that cannot be slept fails after work started. A settings file may hold what should not be in a log. |
| A report binds only to the campaign's baseline, and its fixture must say of source and platform what the manifest says. | A noise floor measured at other knob settings is the floor of another run. |
| Calibration times a run as the engine does: waits end at the step limit, and an overdue run is unusable however it ended. | Otherwise the poll interval would decide which runs are samples. |

## Upstream gaps

None of these blocks Phase A. Each is recorded as an issue labelled `upstream-gap`, holding the text to file against SiPath.

| Gap | Effect here | Issue |
| --- | --- | --- |
| No MCP tool reports a run's provenance before a step has run. | Preflight runs the first step of the flow to learn the environment. | #26 |
| A step's job ends `failed` both when every attempt failed and when the step could not be run, with no classification. | The worker infers which from whether an attempt was recorded. | #27 |
| No process exit status of a tool over MCP. | `exit_code` is never reported. | #27 |
| SiPath adjusts a parameter it cannot honour without reporting it as such. | The worker compares asked, recorded and used values for the parameters it knows an echo metric for. Only `place.density` has one. | #28 |
| No CPU time per attempt. | `cpu_seconds` is unreported, and a CPU-time budget is refused. | #29 |
| The MCP server goes on running a step after its client disconnects. | The runner ends the server's process group and the run's containers itself. | #29 |
| `fork_run` refuses a run that records an input SiPath could not verify, and every run on IHP SG13G2 records four rule deck files so. | No L1 grade on IHP: the checks cannot be run again on the stored layout. | not filed yet |
| No tool runs the equivalence check again on a stored netlist; it is part of the synthesis step. | A regrade runs synthesis again from the frozen inputs and holds its netlist to the digest the run recorded. | not filed yet |
| The GDS writer stamps the time into the stream. | Two streams of one layout differ, so a regrade compares the DEF and the netlist and not the GDS. | not filed yet |
| An attempt graph records absolute paths, and a run that was copied cannot be forked. | An L1 grade needs the run where it was made; it cannot be made from a bundle. | not filed yet |

## Known limitations

- **One job at a time.** The worker would run jobs side by side, and the engine does not ask it to.
- **Two designs.** The manifest builders cover the two SKY130 GCD8 fixtures and, from PR A4, [one IHP SG13G2 fixture](ihp-fixture.md).
- **Docker only.** See above.
- **POSIX only.** Process groups, `flock`, hard links and the proc filesystem or `ps` are used.
- **A runner that was wrongly given up on stops at its next write**, which is at most one poll interval away while a step runs. Until then its step and the retry's can overlap. They run in separate run directories, so neither can change the other's result.
- **The `applied` check knows one echo metric.** A parameter SiPath adjusts without recording the change, other than placement density, is not caught.
- **A failed attempt is assumed to be the design's failure.** See the upstream gap.
- **The probe costs the first step of the flow** at every `run` and `resume`, and `run` pays it twice, with or without `--calibration`: once for the early refusal, in a scratch directory, and once for the campaign's own worker. `calibrate` pays one more than it has thread profiles. A probe is a worker's own and is not handed from one worker to the next.
- **The profile is held in what it states.** The binding shows that the PDK, the release, the decks and the named library and rule files are the ones the run was made from. It does not show that the profile lists every file a result depends on; every job is held to every input file of the probe all the same. The corners, units and knobs of the profile are not compared with anything SiPath states, except that a knob must be a parameter of a step that is run.
- **The stored graph is compared in five members.** Step, status, parent, parameters and metrics of every selected attempt, and the step's selected attempt. Other members of the graph are SiPath's own and are not compared.
- **A calibration run that was running when its command ended is made again.** Nobody timed the rest of it, so it is stopped and never used, also if it ended in time.
- **The calibration journal lives in the worker's directory.** A worker with no directory of its own keeps it for one call only, so nothing it made before is used again. Both workers here have one. A directory whose journal was deleted loses its samples: every run is made again.
- **The hold on a calibration directory is advisory and local to one host.** It excludes commands of this program on the same machine. A program that does not take it is not stopped by it, and on a network file system `flock` may not reach other hosts, or may be refused, in which case nothing is started. Run the calibrations of one directory from one machine.
- **A job nobody records is looked for under the leases of the schedule being run.** With the journal gone, a job started earlier with other settings, seeds or thread counts is under other lease names and is not found. Its directory's journal is the record of it. Those names depend on what the worker reports of its environment, so with the journal gone the worker is also probed before such a job is found.
- **A calibration whose worker keeps answering about another job for one of its leases cannot be continued in that directory.** Whether that lease's job has stopped cannot be told, so every later command refuses. Start again in a new directory.
- **A sample with no recorded wall time is not held to the step limit at binding.** Both workers here report one for every job.
- **Input files are matched on 64 bits.** SiPath records the first 16 hexadecimal digits of a file's digest. Only the workload's testbench is recorded in full.
- **A calibration report is bound to its checkout.** SiPath's digest of the design description covers resolved paths, so the same design under another path is another setup and needs its own calibration.
- **The other corroboration is by name and content, not by role.** The worker shows that files with the task's digests were among the run's inputs. SiPath does not say which input was the RTL and which the constraints.
- **Job directories are kept.** About 26 MB per GCD8 job. Nothing is cleaned up, because a campaign's evidence must not depend on a cleanup having been correct.
- **Readable reports are filtered by location only.** Paths of this machine are replaced. Nothing else in a tool report is redacted. Phase A runs public designs.
- **The regrade uses SiPath's own engines.** `pilot grade` runs the nominated attempt's checks again in a new server process on the stored layout (L1), on SKY130. It is the same tools deciding again, not a second engine, and it is not available on IHP SG13G2 (the upstream gap above).
- **A regrade's evidence still names where SiPath and the PDK are installed.** Only the paths of the campaign, the worker and the home directory are replaced.
- **A restarted policy still loses its search position**, as described for the engine.
