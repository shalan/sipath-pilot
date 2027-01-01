# Recorded runs for PR A3

The records of the runs that were made on real SiPath for this increment. Each file is what a command wrote, with no editing. They are kept as evidence and are not inputs: a manifest freezes the identities of the installation it was built on, so these cannot be run elsewhere. [`../README.md`](../README.md) has the commands that produce the same kind of record on another installation.

## Where they were made

| | |
| --- | --- |
| SiPath | commit `5d7c2aa8ce5a036eebf5262ee31ac2356ca4a794`, version 0.1.0, code digest `b299c9be30e65acb` |
| Tool image | `sha256:adf95721a20bbd0f2088ffc8c440780bf373f03687522f2f1e616398435b51bc`, `linux/arm64`, Docker runtime |
| OpenROAD | `26Q4-2853-g93e80ffb10` |
| PDK | `sky130A`, open_pdks `8afc8346a57fe1ab7934ba5a6056ea8b43078e71`, matching SiPath's lock |
| Host | arm64, 18 cores, not emulated |
| Threads per job | 12; 6 in the alternative calibration profile |
| Contracts | v1 revision 6, digest `sha256:d26210ac602f8d8beb94f39b34bd84f3dee9b18649258917293ad5ebec1c81bd` |

The same facts are in the `execution` member of each manifest and of each calibration profile, as SiPath recorded them.

## Files

| File | What wrote it |
| --- | --- |
| `gcd8/campaign.json` | `benchmarks/sky130.py gcd8 --calibration …`: the scored manifest |
| `gcd8/calibration.json` | `pilot calibrate`: 18 runs in two thread profiles |
| `gcd8/placement-comparison.json` | `benchmarks/summarize.py` on the campaign that compared five placement densities |
| `gcd8/placement-comparison.ledger.txt` | `pilot inspect --events` on the same campaign |
| `gcd8/recovery.json` | `benchmarks/recovery.py`: the interruption demonstration's own verdict |
| `gcd8/recovery-comparison.json`, `gcd8/recovery.ledger.txt` | The same two views of the interrupted campaign |
| `gcd8-power/campaign.json`, `gcd8-power/calibration.json` | The same for the fixture with a workload |
| `gcd8-power/power-comparison.json`, `gcd8-power/power-comparison.ledger.txt` | The campaign whose objective includes energy per cycle |

## What they show

### Noise floor

Each fixture ran 18 times: five times at seed 1 and once at each of seeds 2 to 5, at 12 threads and again at 6. All 36 runs succeeded with a clean exit, passed every required check, and recorded the placement seed they were scheduled at (`applied_seed` in each run). Each report also records the scorer and the worker's setup it was measured with, and validates: every gain, range and tolerance in it is the one its listed runs give.

| Fixture | Repeat range of the log gain | Seed range | Resolution | Gating tolerance |
| --- | --- | --- | --- | --- |
| GCD8 | 0 | 0.04825 | 0.00008 | 0.04825 |
| GCD8 with a workload | 0 | 0.03542 | 0.00016 | 0.03542 |

Three things follow, and they hold for this small design only:

- **The same seed gives the same result.** Five repeats agreed on every cost to the last reported digit, in both profiles. Only tool run time differed.
- **The thread count did not change the result.** The 6-thread reference equals the 12-thread one; the log gain between the profiles is 0.
- **The placement seed moves the result by about 5 %.** Between seeds the slow-corner period ranged over 0.447 ns and the cell area over 35 µm². That range is the tolerance.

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

Six jobs, 373 s of tool wall time, about seven minutes in all. The two fixtures were run at the same time, so the times say little.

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

## What they do not show

- **Insufficient activity coverage on real SiPath.** The rule that a power profile covering too little of the design reports no power is tested against the stand-in server only. A real stimulus that annotates part of this design could not be produced without changing the fixture: narrowing the testbench's dump scope still gave full coverage.
- **A tool-side failure on real SiPath.** The classification of a failed step is tested live for the design-side case (a placement that cannot succeed). The infrastructure-side cases are tested against the stand-in server.
- **Anything about a larger design.** GCD8 has 565 placed instances. The noise figures above say nothing about a design where the router or the thread count matters.
- **An independent regrade.** Every check is SiPath's own verdict, plus the worker's three. Regrading is PR A4.
