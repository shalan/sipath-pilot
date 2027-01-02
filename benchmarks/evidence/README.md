# Recorded runs of Phase A

The records of the runs that were made on real SiPath. Each file is what a command wrote, with no editing other than one: the directory a command was given is written as `build/<fixture>`. They are kept as evidence and are not inputs: a manifest freezes the identities of the installation it was built on, so these cannot be run elsewhere. [`../README.md`](../README.md) has the commands that produce the same kind of record on another installation.

All of them were made again for PR A4 on 2027-01-02, under contract revision 7 and on the code of that pull request. The records PR A3 kept here were of revision 6 and are replaced; nothing in this folder is of an earlier revision.

## Where they were made

| | |
| --- | --- |
| SiPath | commit `5d7c2aa8ce5a036eebf5262ee31ac2356ca4a794`, version 0.1.0, code digest `b299c9be30e65acb` |
| Tool image | `sha256:adf95721a20bbd0f2088ffc8c440780bf373f03687522f2f1e616398435b51bc`, `linux/arm64`, Docker runtime |
| OpenROAD | `26Q4-2853-g93e80ffb10` |
| SKY130 | `sky130A`, open_pdks `8afc8346a57fe1ab7934ba5a6056ea8b43078e71`, matching SiPath's lock |
| IHP | `ihp-sg13g2`, IHP-Open-PDK `e73adb4045731ddec21634146d536380057f6a26`, matching SiPath's lock |
| Host | arm64, 18 cores, not emulated. It was running other work throughout, so every wall time is an upper figure |
| Threads per job | 12; 6 in the alternative calibration profile |
| Contracts | v1 revision 7, `sha256:4577e95d66e11ac18ec21cd99fa9a8cfc1655d08f701d435eefc26dfc9d463f7` |

The same facts are in the `execution` member of each manifest and of each calibration profile, as SiPath recorded them.

## Files

Each of `gcd8`, `gcd8-power` and `ihp-add8` holds:

| File | What wrote it |
| --- | --- |
| `campaign.json` | `benchmarks/sky130.py` or `benchmarks/ihp.py` with `--calibration`: the scored manifest |
| `calibration.json` | `pilot calibrate`: 18 runs in two thread profiles |
| `placement-comparison.json`, `power-comparison.json`, `comparison.json` | `benchmarks/summarize.py` on the campaign |
| the same name with `.ledger.txt` | `pilot inspect --events` on the same campaign, after its final grade |
| `final-grade.txt` | what `pilot grade` printed |
| `bundle-index.json` | the `bundle.json` that `pilot export` wrote |
| `review-record.json` | the review record `pilot export` wrote beside the bundle |
| `verify.json` | `pilot verify --review … --format json`, run in a directory that held the bundle and the review record and nothing else |
| `resources.json` | the exit status, wall time, processor time and peak memory of each command, and the size of the campaign, bundle and calibration directories |

And in one folder only:

| File | What wrote it |
| --- | --- |
| `gcd8/recovery.json` | `benchmarks/recovery.py`: the interruption demonstration's own verdict |
| `gcd8/recovery-comparison.json`, `gcd8/recovery.ledger.txt` | the two views of the interrupted campaign |
| `ihp-add8/final-grade-l1-refused.txt` | what `pilot grade --level L1` said of the IHP campaign, with exit status 2 |

The bundles themselves are not kept here: they hold layouts, 3.6 MB to 7.8 MB each. Their indexes name every file by digest and length.

## What they show

### Noise floor

Each fixture ran 18 times: five times at seed 1 and once at each of seeds 2 to 5, at 12 threads and again at 6. All 54 runs succeeded with a clean exit, passed every required check, and recorded the placement seed they were scheduled at (`applied_seed` in each run). Each report also records the scorer and the worker's setup it was measured with, and validates: every gain, range and tolerance in it is the one its listed runs give.

| Fixture | Repeat range of the log gain | Seed range | Resolution | Gating tolerance |
| --- | --- | --- | --- | --- |
| GCD8 | 0 | 0.04825 | 0.00008 | 0.04825 |
| GCD8 with a workload | 0 | 0.03542 | 0.00016 | 0.03542 |
| IHP add8 | 0 | 0.00751 | 0.00002 | 0.00751 |

Three things follow, and they hold for these small designs only:

- **The same seed gives the same result.** Five repeats agreed on every cost to the last reported digit, in both profiles and on both PDKs. Only tool run time differed.
- **The thread count did not change the result.** The 6-thread reference equals the 12-thread one; the log gain between the profiles is 0.
- **The placement seed moves the GCD8 result by about 5 % and the IHP adder's by under 1 %.** On GCD8, between seeds the slow-corner period ranged over 0.447 ns and the cell area over 35 µm². On the adder the area did not move at all and the wirelength ranged over 39.7 µm. That range is the tolerance.

The figures for both GCD8 fixtures are the ones PR A3 recorded under revision 6, digit for digit. So are the costs of the two comparisons below.

### Placement comparison

The grid policy proposed five placement densities. Baseline: effective period 6.1464 ns at `ss_max`, cell area 1690.37 µm².

| Attempt | `place.density` | Period (ns) | Area (µm²) | Log gain | Outcome |
| --- | --- | --- | --- | --- | --- |
| `var.1` | 0.45 | | | | `check_failed`: `applied` |
| `var.2` | 0.55 | 6.1464 | 1690.37 | 0.00000 | neutral |
| `var.3` | 0.65 | 5.6767 | 1662.84 | 0.04796 | neutral |
| `var.4` | 0.75 | 5.7124 | 1667.85 | 0.04332 | neutral |
| `var.5` | 0.85 | 5.6686 | 1661.59 | 0.04905 | improved |

- SiPath ran the 0.45 candidate at 0.46, the lowest density the design fits in. The worker's `applied` check caught it and no measurement of that run was reported.
- 0.55 is SiPath's default, so that candidate reproduced the baseline exactly.
- 0.65 and 0.75 gained about as much as changing the seed does, and were held neutral. Without the calibration they would have counted as improvements.
- 0.85 cleared the tolerance by 0.0008 and was nominated. That margin is far too small to call density 0.85 better than 0.65 on this design. What the run shows is the harness drawing the line where the measured noise puts it.

Six jobs, 420 s of job time. The five that reported measurements spent 322 s in the tools; the job that failed `applied` reports none.

### Interruption and recovery

`recovery.json` is the script's verdict; it exited 0, with `"demonstration": "complete"`. The script itself checks each of the points below, including that the lost candidate was run again under another lease to a result.

1. The controller was killed with `SIGKILL` while the baseline job was in `route_digital`. Two seconds later the job's runner was alive and the job was still running.
2. `pilot resume` found the job, adopted it (event 5, `reconciliation`) and recorded its completion. The baseline ran once, under one lease, by the process that started it.
3. The runner of the next job was killed during `cts`. The worker found it gone, ended its server and containers, and reported `infrastructure.worker_lost`. The engine recorded an infrastructure error, charged nothing to the candidate, and ran the candidate again as `var.1.r1` under a new lease, in a run of its own. That run completed, and its result names `var.1` as the attempt it replaces. (The candidate is the 0.45 density SiPath raises, so the result is `check_failed` on `applied`, as in the placement comparison.)
4. The campaign went on to a nomination. Four leases, four run directories, 27 events, and the chain verifies.

### Activity and power

The power fixture adds SiPath's power plugin: a gate-level simulation of a stimulus on the extracted netlist, and a power profile from the activity it produced. The stimulus annotated every pin of the layout (`activity_coverage` 1.0), so the measurements were accepted.

| Attempt | `place.density` | Period (ns) | Area (µm²) | Energy per cycle (pJ) | Log gain | Outcome |
| --- | --- | --- | --- | --- | --- | --- |
| `base.0` | default | 6.1464 | 1690.37 | 3.1814 | | baseline |
| `var.1` | 0.45 | | | | | `check_failed`: `applied` |
| `var.2` | 0.65 | 5.6767 | 1662.84 | 3.1528 | 0.03498 | neutral |
| `var.3` | 0.85 | 5.6686 | 1661.59 | 3.1461 | 0.03642 | improved |

Energy per cycle is the average power under the stimulus at the typical corner (318.1 µW at baseline) times the 10 ns clock period. It carries its workload identity, `gcd8-power-tb`, on every measurement.

Four jobs, 347 s of job time. The three that reported measurements spent 243 s in the tools.

### IHP add8

SiPath's `ihp_add8` example on IHP SG13G2, a netlist on a fixed floorplan ([the fixture's page](../../docs/ihp-fixture.md)). The objective is cell area and wirelength, because a fixture without synthesis has no clock period to report. Baseline: cell area 2053.90 µm², wirelength 2640.4 µm.

| Attempt | `place.density` | Area (µm²) | Wirelength (µm) | Log gain | Outcome |
| --- | --- | --- | --- | --- | --- |
| `var.1` | 0.45 | 2053.90 | 2616.6 | 0.00453 | neutral |
| `var.2` | 0.65 | 2053.90 | 2644.9 | -0.00085 | neutral |
| `var.3` | 0.85 | 2053.90 | 2659.5 | -0.00360 | neutral |

All three are inside the tolerance of 0.00751, so the baseline was nominated. Four jobs, 229 s of job time of which 204 s in the tools. The campaign was recorded twice, before and after a change to the worker's platform check, and every cost was the same to the last digit.

### Grades and bundles

Each campaign was graded once in the development scope, exported whole, and verified from the bundle and its review record alone.

| | GCD8 | GCD8 with a workload | IHP add8 |
| --- | --- | --- | --- |
| Nominated attempt | `var.5` | `var.3` | `base.0` |
| Level asked and reached | L1, L1 | L1, L1 | L0, L0; `--level L1` refused, exit 2 |
| Checks | 12 pass at L1 | 13 pass at L1 | 11 pass at L0 |
| Eligible | yes | yes, with a score: gain 1.0371 | yes |
| The rerun | 37.6 s: synthesis 26.0 s, signoff 7.9 s, 259 MB at its peak | 45.4 s: synthesis 22.4 s, activity 9.9 s, power profile 3.5 s, signoff 6.3 s, 259 MB at its peak | none |
| Ledger | 38 events | 29 events | 29 events |
| Bundle | 82 files, 7.8 MB, nothing withheld | 62 files, 5.5 MB, nothing withheld | 50 files, 3.6 MB, nothing withheld |
| `pilot verify` | verified, anchored, a full audit | verified, anchored, a full audit | verified, anchored, a full audit |

- **GCD8 at L1.** The worker forked the nominated attempt's own run at extraction, ran signoff again, and ran synthesis again from the frozen inputs so that equivalence was decided again. The rerun's DEF and netlist are the candidate's artifacts byte for byte. Both costs of the verdict equal the stored report's.
- **IHP at L0.** SiPath does not continue a run from its checkpoints when it could not verify every input, and every run on this PDK records four rule deck files so (`6_10_sealring.drc`, `density.drc`, `ihp-sg13g2.drc`, `sg13g2.lvs`). `final-grade-l1-refused.txt` is the refusal: nothing was written. The grade that was recorded recomputes the eleven checks from the stored reports and runs no tool.
- **GCD8 with a workload at L1.** The fork ran the gate-level simulation and the power profile again on the stored extraction, and then signoff. Activity coverage was decided again and passed, and the energy per cycle of the rerun is the stored one to the last digit, 3.1460903119 pJ. The objective has one cost each of energy, time and area, so the verdict carries a score: a gain of 1.0371, the log gain 0.03642 of the comparison.
- **What a rerun measured again.** GCD8: 33 of the stored report's 36 measurements, 32 of them with equal values. With a workload: 37 of 40, 36 equal. The one that differs is the tool time, which is the rerun's own. The three not taken again are the power estimates at default activity: extraction reports them, and extraction is what the fork starts from.
- **Which code.** The campaigns, the IHP grade and the GCD8 grade were made at commit `a66b6b6`. The grade of the fixture with a workload was made on the regrade code of `171811a`, which holds more of the tool's answers to the recorded graphs.

### Resources

Job time is the wall time of a job as the worker reports it. Tool time is what SiPath records for the steps. The peak is the largest resident memory SiPath records for one step's tool container; in every job it was the routing step.

| | GCD8 | GCD8 with a workload | IHP add8 |
| --- | --- | --- | --- |
| One job: job time | 64 to 75 s | 85 to 91 s | 53 to 60 s |
| One job: tool time | 59 to 70 s | 79 to 84 s | 47 to 53 s |
| One job: peak memory | 489 MB | 489 MB | 512 MB |
| Calibration, 18 jobs: job time at 12 and at 6 threads | 1011 s and 619 s | 837 s and 748 s | 438 s and 483 s |
| Calibration: wall time of the command | 1736 s | 1673 s | 942 s |
| Campaign: wall time of `pilot run` | 472 s for 6 jobs | 398 s for 4 jobs | 238 s for 4 jobs |
| Final grade: wall time of `pilot grade` | 38.2 s at L1 | 45.9 s at L1 | 0.5 s at L0 |
| `pilot export`, `pilot verify` | 0.5 s, 0.6 s | 0.3 s, 0.5 s | 0.5 s, 0.5 s |
| Campaign directory | 1883 files, 166 MB | 1383 files, 122 MB | 835 files, 48 MB |
| Bundle | 82 files, 7.8 MB | 62 files, 5.5 MB | 50 files, 3.6 MB |
| Calibration directory | 5531 files, 496 MB | 6071 files, 544 MB | 3623 files, 213 MB |

The calibrations of the two GCD8 fixtures ran their 12-thread profiles while the machine was at its busiest, which is why those took longer than the 6-thread ones; the power fixture's ran beside the other two chains. The commands themselves are light: `pilot` stayed under 45 MB, and the largest process any command waited for was SiPath's server at under 300 MB.

## What they do not show

- **Insufficient activity coverage on real SiPath.** The rule that a power profile covering too little of the design reports no power is tested against the stand-in server only. A real stimulus that annotates part of this design could not be produced without changing the fixture: narrowing the testbench's dump scope still gave full coverage.
- **A tool-side failure on real SiPath.** The classification of a failed step is tested live for the design-side case (a placement that cannot succeed). The infrastructure-side cases are tested against the stand-in server.
- **Anything about a larger design.** GCD8 has 565 placed instances and the adder fewer. The noise figures and the times above say nothing about a design where the router or the thread count matters.
- **A second engine.** An L1 grade is SiPath's own tools deciding again, in another process, on the stored objects. No check here was decided by a different tool.
- **An L1 grade on IHP**, for the reason above.
- **A restricted bundle.** Every bundle here was exported whole from a worker that keeps its files. Withheld artifacts are tested against the simulated worker.
