# Policies

A policy is a separate process that speaks the wire protocol in [`docs/contracts.md`](../docs/contracts.md#policy-wire-protocol). It never imports the controller: the two here use only the Python standard library, and a test checks that.

| Policy | What it does |
| --- | --- |
| [`scripted/policy.py`](scripted/policy.py) | Plays back a fixed list of actions from a JSON file, one per request, then stops. It never sends an action the observation does not list as legal. |
| [`grid/policy.py`](grid/policy.py) | Tries a fixed set of values for each legal knob, one change at a time against the current incumbent, then stops. |

Neither uses a model or the network.

Both take `--name` and `--build`. The controller refuses a policy that does not announce the name and build its campaign manifest pins.

Check any policy command, including one of your own, before integrating it:

```bash
pilot conformance -- python policies/grid/policy.py
```

[`docs/engine.md`](../docs/engine.md#policy-conformance) lists what the suite probes.
