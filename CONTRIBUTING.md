# Contributing

One `main`, many radios. Signal Kit is radio-agnostic (see [docs/DEVICES.md](docs/DEVICES.md)),
so everyone works on the same branch whatever hardware they own: your config says which devices
you have, apps say what they need, and the arbiter matches them.

## Workflow

1. Branch from `main`: `git checkout -b pluto-backend`.
2. Make the change, with tests. Every driver has a simulator, so a change that touches apps or
   the framework is tested against all of them, not just the hardware on your desk.
3. `pytest` must pass (CI runs it on every push and pull request).
4. Open a pull request; the other person reviews. Say what hardware you tried it on, if any.

## Rules of thumb

- **Apps state requirements, never hardware.** Use `Needs(freq_hz=..., rate_hz=...)` or
  `freq_range_hz`, `channels`, `coherent`; don't check `ctx.caps.driver` to branch behaviour
  unless there's no capability that expresses the difference (and then add one).
- **Declare where an app tunes.** That's what lets it run on a Pluto as well as a dongle.
- **New hardware = a driver + capabilities + a simulator** (checklist in docs/DEVICES.md).
- **Receive only.** Signal Kit never transmits. Pluto TX stays off.
- **Privacy:** apps never decode other people's traffic content; fingerprints are for your own
  devices, strangers are counted only.
- Numpy only in `signalkit/dsp` (no scipy), so it installs anywhere, including a Pi.

## Running things

```bash
python -m venv .venv && . .venv/bin/activate
pip install -e '.[dev]'
pytest -q                                        # all simulated, no hardware needed
signalkit devices                                # your configured devices + capabilities
signalkit run <app> --sim                        # an app against the simulator
```
