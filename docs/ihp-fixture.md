# The IHP SG13G2 fixture

The second platform of Phase A (plan §4 A6): the same worker, the same job report and the same ledger as the SKY130 fixtures, on another PDK. It shows that nothing in the controller or the worker is SKY130's. It is not a second ranking benchmark.

## What it is

SiPath's own `ihp_add8` example, unchanged:

- a gate-level netlist of a registered 8-bit adder, with two analog nets that the flow's `route_analog` step routes;
- a fixed floorplan, in `macro` mode, with routing up to Metal4;
- IHP-Open-PDK's `sg13g2_stdcell` library at three corners, `tt_nom` (1.20 V, 25 C), `ss_nom` (1.08 V, 125 C) and `ff_nom` (1.32 V, -40 C). The PDK ships one extraction rule set, so the three share it;
- a flow of ten steps: `floorplan`, `physical`, `place`, `cts`, `route_analog`, `route_digital`, `route_repair`, `fill`, `extract`, `signoff`. There is no synthesis;
- signoff with the PDK's own KLayout DRC and LVS decks.

## Building and running it

It needs what the SKY130 fixtures need ([benchmarks](../benchmarks/README.md#requirements)) and the IHP-Open-PDK release SiPath locks:

```bash
$SIPATH -m sipath install-pdk ihp-sg13g2
```

```bash
python benchmarks/ihp.py add8 --sipath-python $SIPATH --threads 12 --out build/ihp-add8
```

Calibrating it and running a campaign on it take the commands of [GCD8](../benchmarks/README.md#gcd8) with these two files. Both were done, and the campaign was graded, exported and verified: see [what was measured](#measured) and [the records](../benchmarks/evidence/README.md#ihp-add8).

`benchmarks/ihp.py` and `benchmarks/sky130.py` are two tables over one builder, `benchmarks/manifests.py`. A platform table names the PDK tree, the library files the flow reads, the corners, the extraction rules and the decks. A fixture table names the design's sources, interface, clock, checks and objective. Everything that is a digest is read from the installation, as for SKY130.

| In the platform profile | Read from |
| --- | --- |
| `version`, `pdk.revision` | SiPath's toolchain lock. The tree is refused unless it is that release |
| `libraries[0].digest` | The three Liberty files, the technology LEF and the cell LEF of `sg13g2_stdcell` |
| `extraction.rules` | `libs.tech/librelane/openrcx/IHP_rcx_patterns.rules` |
| `decks.drc`, `decks.lvs` | `libs.tech/klayout/tech/drc/ihp-sg13g2.drc`, `libs.tech/klayout/tech/lvs/sg13g2.lvs` |

An open_pdks tree states its release in a `SOURCES` file. The IHP tree has none: its release is the `versions/<release>` directory it is installed under, which is also where SiPath reads it.

## What is required and what is ranked

| | SKY130 GCD8 | IHP add8 |
| --- | --- | --- |
| Source | RTL | Gate-level netlist |
| Required checks | `flow`, `applied`, `equivalence`, `drc`, `density`, `lvs`, `antenna`, `setup`, `hold`, `drv` | The same without `equivalence` |
| Objective | `effective_period` at `ss_max`, `cell_area`; with a workload also `energy_per_cycle` | `cell_area`, `wirelength_hpwl` |
| Verdict score (§15) | `null`: no energy term without a workload | `null`: no performance and no energy term |

**No `equivalence`.** The check compares the netlist SiPath synthesized with the RTL it came from. Here the source is the netlist and nothing is synthesized, so SiPath states no such check, and the task does not list one. Listing it as required would make every result ineligible.

**No period.** The worker reports `clock_period` and `effective_period` from the period SiPath's synthesis step records. Without a synthesis SiPath records none (an upstream gap, below), so the fixture's reports carry setup and hold slack at the three corners and no period. Setup and hold are required checks against the 10 ns clock of the fixture's constraints; they gate a result and do not rank it.

**No energy.** The fixture has no workload. Its power figures are estimates at default switching activity, which stand in no objective on any platform.

**What is ranked** is the cell area and the half-perimeter wirelength, which placement moves. The plan implies no RTL or energy ranking on IHP (§4 A6), and nothing here adds one. A result on this fixture is graded for eligibility, and its final grade records the two costs as the grader recomputed them ([contracts](contracts.md#after-the-nomination-revision-7)).

SiPath states no verdict of its `harness` check on this macro, which the worker reports as inconclusive. The task does not list it.

## Measured

One baseline job, through signoff, on the machine the A3 runs were recorded on (arm64, 18 cores, not emulated), tool image `sha256:adf95721a20bbd0f2088ffc8c440780bf373f03687522f2f1e616398435b51bc`, IHP-Open-PDK `e73adb4045731ddec21634146d536380057f6a26`, 4 threads:

| | |
| --- | --- |
| Cell area | 2053.9008 um^2, 698 instances, utilization 0.227 |
| Wirelength (HPWL) | 2640.4 um |
| Setup slack | 8.453 ns at `tt_nom`, 7.615 ns at `ss_nom`, 8.640 ns at `ff_nom` |
| Required checks | All nine pass. `annotation` and `unconstrained` pass; `harness` is inconclusive |
| Time | 31 s of tool time and 39 s of wall time in one run; 118 s and 131 s in another, made while the machine ran other test suites |
| Memory | About 0.5 GB at the peak of the tool containers |

The two values of the objective were the same in both runs. The manifest built twice on that machine had the same digest.

### Noise floor and a campaign

Recorded under contract revision 7 at 12 threads ([records](../benchmarks/evidence/README.md#ihp-add8)).

| | |
| --- | --- |
| Calibration | 18 runs: five at seed 1 and one at each of seeds 2 to 5, at 12 threads and again at 6. All usable. |
| Repeat range | 0: the same seed gave the same two costs every time, in both profiles |
| Between thread profiles | 0 |
| Seed range of the log gain | 0.00751, which is the gating tolerance. The cell area did not move with the seed; the wirelength did |
| Campaign | Baseline and three placement densities (0.45, 0.65, 0.85), four jobs, 229 s of job time of which 204 s in the tools, and 512 MB at the peak of the largest step (routing) |
| Result | All three candidates neutral: log gains 0.0045, -0.0008 and -0.0036, inside the tolerance. The baseline was nominated |
| Final grade | L0, eligible; every one of the eleven checks passed as stored; `--level L1` refused with SiPath's reason |
| Bundle | 29 events, 50 files, 3.6 MB; integrity, anchor and evidence `ok`, a full audit with nothing withheld |

So the knob does not move this objective beyond the noise: the area is fixed by the netlist and the wirelength changes by less than a seed changes it. That is what a portability fixture is for. It shows the harness, the worker, calibration, grading and the bundle working on a second PDK, and it is not a design the search can improve.

## Tests

`tests/test_benchmarks.py` builds the manifest from a pretend IHP tree and runs its baseline against the stand-in server, which serves another PDK name, the three corners, the flow without synthesis and a signoff without `equivalence`. The last test of `tests/test_sipath_live.py` does the same on real SiPath and prints what it measured. It is skipped unless `PILOT_SIPATH_PYTHON` is set.

## Limitations

- **The tool image is qualified for SKY130 only.** SiPath's qualification record of its image lists the two SKY130 variants. IHP is locked as a PDK release and is not in that suite. The run's provenance states the release and that it matches the lock, and that is all that is claimed.
- **No clock period** for a fixture without synthesis, as above. A campaign that declared `effective_period` as a cost on this fixture would find no such measurement, and its baseline would not qualify.
- **The search has nothing to find here.** The calibration and the campaign above show the one knob moving the objective by less than the noise floor. Every proposal is neutral and the baseline is nominated.
- **The platform profile is held to the run in what it states.** The worker's probe compares the profile's PDK, release, decks and the named library and rule files with what SiPath resolved, on either platform ([`docs/sipath-worker.md`](sipath-worker.md#the-platform-is-the-manifests)). An IHP design under a SKY130 profile is refused before a campaign directory exists, and the reverse. The four rule decks the two IHP decks include are inputs of the run and are held from job to job; the profile states the two top-level decks.
- **The final grade is an L0 grade.** SiPath refuses to fork a run of this design, which is how the checks are run again on the stored layout: every run on this PDK records four rule deck files as inputs it could not verify. `pilot grade` therefore grades an IHP campaign from its stored reports, says why it did not ask higher, and refuses `--level L1` with that reason before anything is written ([`docs/grader.md`](grader.md#which-level-is-asked)). Running the whole flow again is not offered as a regrade: it would be another run.

## Upstream gaps

Each is for a report against SiPath. None is filed yet, and none blocks the fixture.

| Gap | Effect here |
| --- | --- |
| A design without a synthesis step records no clock period. | No `clock_period` or `effective_period` on this fixture. |
| The image qualification record does not cover `ihp-sg13g2`. | The limitation above. |
| `fork_run` is refused for a run that records an unverified input, which every run on this PDK does. | No grade above L0, as above. |
