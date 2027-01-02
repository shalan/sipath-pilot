# Benchmarks

What is needed to run the fixtures on SiPath, and the runs recorded for Phase A.

| File | Purpose |
| --- | --- |
| [`sky130.py`](sky130.py) | Builds the campaign manifest and the worker settings of a SKY130 fixture from what is installed |
| [`ihp.py`](ihp.py) | The same for the IHP SG13G2 fixture |
| [`manifests.py`](manifests.py) | The builder the two share. Each of them is a platform table and a fixture table |
| [`recovery.py`](recovery.py) | Kills a real campaign's controller, then a job's runner, and checks that both are recovered from |
| [`summarize.py`](summarize.py) | Prints what a campaign compared, from its directory |
| [`evidence/`](evidence) | The records of the runs made for Phase A, under contract revision 7 |

A manifest is built and not stored, because it freezes the identities of this installation: the digests of the design sources, of the PDK files the flow reads and of the tool image, the architecture and the thread count. A manifest built elsewhere differs wherever the installation differs, and that is the point. The ones under `evidence/` are kept as records of what was run, not as inputs.

The campaign under [`schemas/examples`](../schemas/examples) is still an illustration with placeholder digests. It runs on the simulated worker only.

## Requirements

SiPath at the commit the plan cites, installed in a Python environment of its own. Docker, SiPath's pinned tool image and the open_pdks SKY130 release SiPath locks.

```bash
/path/to/sipath-venv/bin/python -m sipath toolchain --check
```

Every command below names that interpreter as `$SIPATH`.

## GCD8

The fixture is SiPath's own `gcd8` example: an 8-bit GCD, 10 ns clock, through signoff on `sky130A` with the high-density library. One job takes about a minute.

The task lets a policy change one knob, `place.density`, between 0.45 and 0.85. The objective is the mean log ratio of two costs: the effective clock period at the slow corner with the largest parasitics (`ss_max`), and the cell area.

```bash
python benchmarks/sky130.py gcd8 --sipath-python $SIPATH --threads 12 --out build/gcd8
```

```bash
pilot calibrate build/gcd8/campaign.json --dir build/gcd8-noise --worker sipath --worker-config build/gcd8/worker.json --alternative 6
```

```bash
python benchmarks/sky130.py gcd8 --sipath-python $SIPATH --threads 12 --calibration build/gcd8-noise/calibration.json --out build/gcd8-scored
```

```bash
pilot run build/gcd8-scored/campaign.json --dir build/gcd8-run --worker sipath --worker-config build/gcd8-scored/worker.json --calibration build/gcd8-noise/calibration.json -- python policies/grid/policy.py --name grid-density --build 0.1.0a1 --points 5
```

```bash
python benchmarks/summarize.py build/gcd8-run
```

## GCD8 with a workload

Plain GCD8 has no workload, so its power figure is an estimate at default switching activity and cannot stand in an objective. SiPath's power plugin adds two steps that simulate a stimulus on the extracted netlist and profile the power it causes.

It needs the plugin installed beside SiPath, its image, and the image identifier beside the fixture, as the plugin's own instructions describe:

```bash
$SIPATH -m pip install -e /path/to/sipath/plugins/power
```

```bash
docker image inspect --format '{{.Id}}' sipath-power:0.1.0 > /path/to/sipath/plugins/power/examples/power-image.id
```

The objective then has a third cost, the energy of one clock cycle of the stimulus at the typical corner.

```bash
python benchmarks/sky130.py gcd8_power --sipath-python $SIPATH --threads 12 --design-file /path/to/sipath/plugins/power/examples/gcd8_power.yaml --out build/gcd8-power
```

Calibrate, bind and run as above, with `build/gcd8-power` in place of `build/gcd8`.

## IHP add8

SiPath's `ihp_add8` example on IHP SG13G2: a gate-level netlist on a fixed floorplan, through signoff with the PDK's own decks. It needs the IHP-Open-PDK release SiPath locks. One job takes under a minute.

```bash
python benchmarks/ihp.py add8 --sipath-python $SIPATH --threads 12 --out build/ihp-add8
```

The objective is the cell area and the wirelength. There is no synthesis, so no clock period is reported and none is ranked, and the task requires no `equivalence` check. [The fixture's page](../docs/ihp-fixture.md) gives the reasons, what was measured and the limitations.

It is calibrated and run with the commands of [GCD8](#gcd8), with `benchmarks/ihp.py add8` in the place of `benchmarks/sky130.py gcd8`.

## Grade, export and verify

A campaign that has ended with a nomination is graded by a command of its own. On SKY130 the nominated attempt's checks are run again on the layout it left, which takes under a minute for GCD8. On IHP SiPath does not allow that, and the grade is made from the stored reports.

```bash
pilot grade build/gcd8-run
```

```bash
pilot export --dir build/gcd8-run --out build/gcd8-bundle
```

The bundle and its review record are all that verification needs. Copy the two elsewhere and run it there:

```bash
pilot verify build/gcd8-bundle --review build/gcd8-bundle.review.json
```

[`docs/grader.md`](../docs/grader.md) and [`docs/bundle.md`](../docs/bundle.md) describe what each establishes.

## Interruption and recovery

```bash
python benchmarks/recovery.py --manifest build/gcd8-scored/campaign.json --worker-config build/gcd8-scored/worker.json --calibration build/gcd8-noise/calibration.json --dir build/gcd8-recovery
```

The script starts a campaign, kills the controller with `SIGKILL` while the baseline job is routing, checks that the job is still running, and resumes. It then kills the runner of the next job during clock tree synthesis and lets the resumed controller deal with it. It exits 0 only if the baseline ran exactly once and was adopted, the lost job was recorded as an infrastructure failure, the same candidate was then run again in a fresh run under another lease and that run reached a result naming the lost attempt as the one it replaces, and the campaign reached a nomination. The script checks the retry itself: a campaign whose budget leaves no room for it (`max_trials` of 2, say) loses the job, recovers nothing, and the script exits 1 with `"demonstration": "incomplete"`.

## Tests against SiPath

```bash
PILOT_SIPATH_PYTHON=$SIPATH pytest tests/test_sipath_live.py
```

Nine tests. One runs a campaign, grades it at L1, exports it and verifies the bundle. The last builds the IHP fixture, runs its baseline and checks that a regrade of it is refused, so it needs the IHP tree as well. `-k "not ihp"` leaves it out.

The builders themselves are tested without SiPath in `tests/test_benchmarks.py`, against a pretend installation and the stand-in server. Those tests also hold `sky130.py` to the manifests it made for the runs recorded here: byte for byte from the pretend installation, and member for member against the recorded manifests.
