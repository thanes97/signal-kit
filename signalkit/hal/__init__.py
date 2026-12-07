"""High-level layer: a `Radio` object built entirely from `signalkit.ll` register calls."""
from .radio import DEFAULT_RATE, Radio

__all__ = ["Radio", "DEFAULT_RATE"]
