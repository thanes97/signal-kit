"""Signal Kit: two RTL-SDR radios, one agent.

Layers, bottom to top:
  signalkit.ll     raw register access (RTL2832U demod + R820T2 tuner over USB/I2C)
  signalkit.hal    Radio: tune / rate / gain / stream / sweep, built only on ll
  signalkit.dsp    demodulators, wavelets, SAME, GPS acquisition
  signalkit.core   plugin apps, schedules, radio arbiter, event store, daemon
  signalkit.apps   the built-in apps (one module each)
"""
__version__ = "0.3.0"
