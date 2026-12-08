"""USB transports for the RTL2832U.

Everything above this file talks to the chip through four primitives:

    ctrl_in(value, index, length) -> bytes      vendor control read  (bmRequestType 0xC0)
    ctrl_out(value, index, data)                vendor control write (bmRequestType 0x40)
    bulk_read(length, timeout_ms) -> bytes      IQ samples from endpoint 0x81
    notify(event, **info)                       optional hook for simulators and tracers

`UsbTransport` drives real hardware through pyusb/libusb. `SimTransport` emulates the
register file, the R820T2 on the I2C bus, and an IQ "scene", so the whole stack runs and is
testable without a radio. `TracingTransport` wraps either one and records every transfer.
"""
from __future__ import annotations

import time
from dataclasses import dataclass, field
from typing import Callable, Protocol

import numpy as np

KNOWN_IDS = [(0x0BDA, 0x2838), (0x0BDA, 0x2832)]
CTRL_IN, CTRL_OUT = 0xC0, 0x40
BULK_EP = 0x81
CTRL_TIMEOUT_MS = 300


class Transport(Protocol):
    serial: str | None

    def ctrl_in(self, value: int, index: int, length: int) -> bytes: ...
    def ctrl_out(self, value: int, index: int, data: bytes) -> None: ...
    def bulk_read(self, length: int, timeout_ms: int = 1000) -> bytes: ...
    def notify(self, event: str, **info) -> None: ...
    def close(self) -> None: ...


# --------------------------------------------------------------------------- real hardware
class UsbTransport:
    """libusb access through pyusb. Claims interface 0 and detaches the DVB kernel driver."""

    def __init__(self, serial: str | None = None, index: int = 0):
        import usb.core
        import usb.util

        self._usb = usb
        devices = []
        for vid, pid in KNOWN_IDS:
            devices += list(usb.core.find(find_all=True, idVendor=vid, idProduct=pid))
        if serial is not None:
            devices = [d for d in devices if _safe_serial(d) == serial]
        if len(devices) <= index:
            raise RuntimeError(f"No RTL2832U device found (serial={serial!r}, index={index})")
        self.dev = devices[index]
        self.serial = _safe_serial(self.dev)
        try:
            if self.dev.is_kernel_driver_active(0):
                self.dev.detach_kernel_driver(0)
        except (NotImplementedError, usb.core.USBError):
            pass
        self.dev.set_configuration()
        usb.util.claim_interface(self.dev, 0)

    def ctrl_in(self, value, index, length):
        return bytes(self.dev.ctrl_transfer(CTRL_IN, 0, value, index, length, CTRL_TIMEOUT_MS))

    def ctrl_out(self, value, index, data):
        n = self.dev.ctrl_transfer(CTRL_OUT, 0, value, index, bytes(data), CTRL_TIMEOUT_MS)
        if n != len(data):
            raise IOError(f"short control write ({n}/{len(data)} bytes)")

    def bulk_read(self, length, timeout_ms=1000):
        return bytes(self.dev.read(BULK_EP, length, timeout_ms))

    def notify(self, event, **info):
        pass

    def close(self):
        self._usb.util.release_interface(self.dev, 0)
        self._usb.util.dispose_resources(self.dev)


def _safe_serial(dev) -> str | None:
    try:
        return dev.serial_number
    except Exception:
        return None


def list_usb_devices() -> list[dict]:
    """Every RTL2832U on the bus, with its serial string."""
    import usb.core

    out = []
    for vid, pid in KNOWN_IDS:
        for d in usb.core.find(find_all=True, idVendor=vid, idProduct=pid):
            out.append({"vid": vid, "pid": pid, "serial": _safe_serial(d),
                        "bus": d.bus, "address": d.address})
    return out


# --------------------------------------------------------------------------- tracing
@dataclass
class TraceEntry:
    t: float
    op: str
    value: int
    index: int
    data: bytes


class TracingTransport:
    """Wraps a transport and records every control transfer (see `signalkit regs trace`)."""

    def __init__(self, inner: Transport):
        self.inner = inner
        self.serial = inner.serial
        self.log: list[TraceEntry] = []

    def ctrl_in(self, value, index, length):
        data = self.inner.ctrl_in(value, index, length)
        self.log.append(TraceEntry(time.time(), "in", value, index, data))
        return data

    def ctrl_out(self, value, index, data):
        self.inner.ctrl_out(value, index, data)
        self.log.append(TraceEntry(time.time(), "out", value, index, bytes(data)))

    def bulk_read(self, length, timeout_ms=1000):
        return self.inner.bulk_read(length, timeout_ms)

    def notify(self, event, **info):
        self.inner.notify(event, **info)

    def close(self):
        self.inner.close()


# --------------------------------------------------------------------------- simulator
def _bitrev(b: int) -> int:
    return int(f"{b:08b}"[::-1], 2)


# A scene maps (center_hz, rate_hz, n_samples, t0_seconds) -> complex baseband samples in [-1, 1].
Scene = Callable[[float, float, int, float], np.ndarray]


def noise_scene(level: float = 0.02) -> Scene:
    rng = np.random.default_rng(0)

    def scene(center, rate, n, t0):
        return (rng.normal(0, level, n) + 1j * rng.normal(0, level, n)).astype(np.complex64)
    return scene


@dataclass
class SimTransport:
    """Emulates an RTL2832U + R820T2 well enough to run the full driver and stream IQ.

    The R820T2 model answers chip-ID probes, reports PLL lock, VCO fine-tune 2 and a filter
    calibration code, exactly the fields the driver reads back. IQ comes from `scene`, using the
    center frequency and rate the high-level layer announces through `notify`.
    """
    serial: str | None = "SIM00001"
    scene: Scene = field(default_factory=noise_scene)
    tuner_i2c_addr: int = 0x34
    drop_bytes_every: int | None = None      # test mode: lose 300 bytes every N bytes (USB overflow)
    xtal_ppm_error: float = 0.0              # how fast this simulated crystal runs, in ppm
    eeprom: bytes | None = None              # 256-byte EEPROM image (see ll.rtl2832u.build_eeprom)

    def __post_init__(self):
        self.blocks: dict[tuple[int, int], int] = {}
        self.demod: dict[tuple[int, int], int] = {}
        self.i2c_regs = {self.tuner_i2c_addr: [0] * 32,
                         0xA0: list(self.eeprom) if self.eeprom else list(range(256))}
        self.i2c_ptr = {self.tuner_i2c_addr: 0, 0xA0: 0}
        # Status registers as the chip returns them (bit-reversed on the wire).
        r = self.i2c_regs[self.tuner_i2c_addr]
        r[0] = 0x69                 # chip ID as read raw (bitrev -> 0x96)
        r[2] = _bitrev(0x40)        # PLL locked
        r[4] = _bitrev(0x28)        # VCO fine tune = 2, filter cal code = 8
        self.center_hz = 100e6
        self.rate_hz = 2.048e6
        self.ppm_corr = 0.0
        self.t = 0.0
        self.writes: list[tuple] = []
        self._counter = 0
        self._since_drop = 0

    # control transfers ------------------------------------------------------------
    def ctrl_in(self, value, index, length):
        block = index >> 8
        if block == 6:                                   # I2C read
            addr = value
            regs, ptr = self.i2c_regs.setdefault(addr, [0xFF] * 256), self.i2c_ptr.get(addr, 0)
            if addr == self.tuner_i2c_addr and length > 1:
                ptr = 0                                  # R82xx block reads start at reg 0
            data = bytes(regs[(ptr + i) % len(regs)] for i in range(length))
            if addr != self.tuner_i2c_addr:              # 24Cxx EEPROM: address auto-increments
                self.i2c_ptr[addr] = (ptr + length) % len(regs)
            return data
        if block == 0:                                   # demodulator page read
            page, addr = index & 0x0F, value >> 8
            v = self.demod.get((page, addr), 0)
            return bytes([v & 0xFF, (v >> 8) & 0xFF])[:length]
        v = self.blocks.get((block, value), 0)           # USB/SYS block read
        return bytes([v & 0xFF, (v >> 8) & 0xFF])[:length]

    def ctrl_out(self, value, index, data):
        data = bytes(data)
        self.writes.append((value, index, data))
        block = index >> 8
        if block == 6:                                   # I2C write: [reg, payload...]
            addr = value
            regs = self.i2c_regs.setdefault(addr, [0xFF] * 256)
            self.i2c_ptr[addr] = data[0]
            if addr == self.tuner_i2c_addr:
                for i, b in enumerate(data[1:]):
                    reg = data[0] + i
                    if reg >= 5:                         # status regs 0-4 are read-only
                        regs[reg] = b
            return
        val = int.from_bytes(data, "big")
        if block == 0 and index & 0x10:
            self.demod[(index & 0x0F, value >> 8)] = val
        else:
            self.blocks[(block, value)] = val

    def bulk_read(self, length, timeout_ms=1000):
        if self.demod.get((0, 0x19)) == 0x03:                    # RTL2832U counter test mode
            out = (self._counter + np.arange(length)) % 256
            self._counter = int(out[-1]) + 1
            self._since_drop += length
            if self.drop_bytes_every and self._since_drop >= self.drop_bytes_every:
                self._counter += 300                              # bytes the host never saw
                self._since_drop = 0
            return out.astype(np.uint8).tobytes()
        n = length // 2
        # A crystal running fast by e ppm puts the real LO at f*(1 + e - correction).
        true_center = self.center_hz * (1 + (self.xtal_ppm_error - self.ppm_corr) / 1e6)
        iq = self.scene(true_center, self.rate_hz, n, self.t)
        self.t += n / self.rate_hz
        out = np.empty(2 * n, dtype=np.uint8)
        out[0::2] = np.clip(np.round(iq.real * 127.5 + 127.5), 0, 255)
        out[1::2] = np.clip(np.round(iq.imag * 127.5 + 127.5), 0, 255)
        return out.tobytes()

    def notify(self, event, **info):
        if event == "tuned":
            self.center_hz = info["freq"]
        elif event == "rate":
            self.rate_hz = info["rate"]
        elif event == "ppm":
            self.ppm_corr = info["ppm"]

    def close(self):
        pass

    # helpers for tests -------------------------------------------------------------
    def tuner_reg(self, reg: int) -> int:
        return self.i2c_regs[self.tuner_i2c_addr][reg]
