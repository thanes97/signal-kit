"""Low-level driver for ESP32 boards running ESPARGOS ESP-SDR firmware (raw I/Q from the Wi-Fi radio).

ESP-SDR (github.com/ESPARGOS/esp-sdr, GPL-3.0) points the ESP32's factory-test "dump engine" at
on-chip SRAM, so the Wi-Fi receiver's baseband samples can be read out: bursts of up to 16,380
complex samples at up to 80 MS/s, around 2.4 GHz (and 4.8-6.0 GHz on the ESP32-C5). Firmware is
flashed from the browser at espargos.net/espsdr/app/flash.html.

This module speaks its line protocol (docs/protocol.md in that repo), one method per command:

    SYNC <nonce>                    -> SYNC <nonce>                 resynchronise after a reset
    INFO                            -> "<family> <proto> <mode> <max_capture>"
    CAPS / LIMITS? / GAIN? / TRANSPORT? / VERSION?
    FREQ <MHz>                      whole MHz, 100-6000 (PLL lock not guaranteed)
    GAIN HARDWARE | GAIN MANUAL <i> PHY gain-table index, not dB
    BANDWIDTH <MHz>                 0 = widest
    CAP16 <n> <rate_code>           -> "DATA <n> <crc32-hex> <capture-us>" + n*2 bytes  (int8 I, int8 -Q)
    CAP20 <n> <rate_code>           -> same header + ceil(n*20/8) bytes (10-bit I, 10-bit -Q, LSB-first packed)
    RELEASE                         give up the receiver lease

Q arrives negated; `decode_cap16` / `decode_cap20` return standard I + jQ. Errors start with ERR.

`SimEspSdrPort` emulates the firmware for tests and `--sim` runs: same protocol, samples from a
scene function like `SimTransport`.
"""
from __future__ import annotations

import json
import secrets
import time
import zlib
from dataclasses import dataclass, field
from typing import Callable, Protocol

import numpy as np

RATE_CODES_MSPS = {0: 80.0, 1: 40.0, 2: 20.0, 3: 10.0, 4: 8.0, 5: 4.0, 6: 16.0, 7: 32.0,
                   8: 32.0 / 3, 9: 6.4}


class EspSdrError(RuntimeError):
    pass


class Port(Protocol):
    """What the driver needs from a serial port (pyserial's Serial satisfies it)."""

    def write(self, data: bytes) -> int: ...
    def read(self, n: int) -> bytes: ...
    def readline(self) -> bytes: ...
    def close(self) -> None: ...


def rate_code_for(msps: float) -> int:
    """Closest rate code for a requested rate in MS/s."""
    return min(RATE_CODES_MSPS, key=lambda c: abs(RATE_CODES_MSPS[c] - msps))


def decode_cap16(payload: bytes, n: int) -> np.ndarray:
    raw = np.frombuffer(payload[: 2 * n], dtype=np.int8).astype(np.float32)
    return ((raw[0::2] - 1j * raw[1::2]) / 128.0).astype(np.complex64)


def encode_cap16(iq: np.ndarray) -> bytes:
    i = np.clip(np.round(iq.real * 128), -128, 127).astype(np.int8)
    q = np.clip(np.round(-iq.imag * 128), -128, 127).astype(np.int8)
    out = np.empty(2 * len(iq), dtype=np.int8)
    out[0::2], out[1::2] = i, q
    return out.tobytes()


def decode_cap20(payload: bytes, n: int) -> np.ndarray:
    """10-bit I then 10-bit -Q per sample, packed LSB-first with no padding."""
    bits = np.unpackbits(np.frombuffer(payload, dtype=np.uint8), bitorder="little")[: 20 * n]
    words = bits.reshape(n, 2, 10).astype(np.int32)
    vals = (words * (1 << np.arange(10))).sum(axis=2)
    vals = np.where(vals >= 512, vals - 1024, vals).astype(np.float32)
    return ((vals[:, 0] - 1j * vals[:, 1]) / 512.0).astype(np.complex64)


def encode_cap20(iq: np.ndarray) -> bytes:
    i = np.clip(np.round(iq.real * 512), -512, 511).astype(np.int32) & 0x3FF
    q = np.clip(np.round(-iq.imag * 512), -512, 511).astype(np.int32) & 0x3FF
    words = np.stack([i, q], axis=1)
    bits = ((words[..., None] >> np.arange(10)) & 1).astype(np.uint8).reshape(-1)
    return np.packbits(bits, bitorder="little").tobytes()


class EspSdr:
    """One ESP-SDR board. Every method is one protocol exchange."""

    def __init__(self, port: Port, timeout_s: float = 3.0):
        self.port = port
        self.timeout_s = timeout_s
        self.family = self.mode = None
        self.proto = 0
        self.max_samples = 16380
        self.freq_mhz: int | None = None

    # ---------------------------------------------------------------- framing
    def _line(self) -> str:
        line = self.port.readline()
        if not line:
            raise EspSdrError("timeout waiting for reply")
        return line.decode(errors="replace").strip()

    def command(self, cmd: str) -> str:
        """Send one command and return its reply line (raises on ERR)."""
        self.port.write((cmd + "\n").encode())
        reply = self._line()
        if reply.startswith("ERR"):
            raise EspSdrError(f"{cmd!r}: {reply}")
        return reply

    def sync(self, attempts: int = 50) -> None:
        """Discard boot chatter until our nonce comes back (opening a port can reset the board)."""
        nonce = secrets.token_hex(4)
        self.port.write(f"SYNC {nonce}\n".encode())
        for _ in range(attempts):
            line = self.port.readline().decode(errors="replace").strip()
            if line == f"SYNC {nonce}":
                return
        raise EspSdrError("no SYNC echo: is ESP-SDR firmware flashed and the port right?")

    # ---------------------------------------------------------------- session
    def info(self) -> dict:
        parts = self.command("INFO").split()
        self.family, self.proto, self.mode = parts[0], int(parts[1]), parts[2]
        self.max_samples = int(parts[3]) if len(parts) > 3 else self.max_samples
        return {"family": self.family, "protocol": self.proto, "mode": self.mode,
                "max_samples": self.max_samples}

    def caps(self) -> list[str]:
        return self.command("CAPS").split()[1:]

    def limits(self) -> dict:
        reply = self.command("LIMITS?")
        return json.loads(reply.split(" ", 1)[1])

    def transport(self) -> str:
        return self.command("TRANSPORT?").split(" ", 1)[1]

    def release(self) -> None:
        self.command("RELEASE")

    # ---------------------------------------------------------------- receiver
    def set_freq(self, mhz: int) -> None:
        mhz = int(round(mhz))
        if not 100 <= mhz <= 6000:
            raise ValueError("FREQ takes whole MHz, 100-6000")
        self.command(f"FREQ {mhz}")
        self.freq_mhz = mhz

    def set_gain(self, index: int | None) -> None:
        """None = hardware AGC (default). An index freezes the PHY gain table entry."""
        self.command("GAIN HARDWARE" if index is None else f"GAIN MANUAL {int(index)}")

    def gain(self) -> str:
        return self.command("GAIN?")

    def set_bandwidth(self, mhz: int) -> None:
        self.command(f"BANDWIDTH {int(mhz)}")

    # ---------------------------------------------------------------- captures
    def capture(self, n: int, rate_code: int = 0, bits: int = 8) -> tuple[np.ndarray, float]:
        """One burst: (complex64 I+jQ scaled to about [-1, 1), capture microseconds)."""
        n = int(min(n, self.max_samples))
        cmd = "CAP16" if bits == 8 else "CAP20"
        header = self.command(f"{cmd} {n} {int(rate_code)}").split()
        if header[0] != "DATA":
            raise EspSdrError(f"unexpected reply {header}")
        got, crc, us = int(header[1]), int(header[2], 16), float(header[3])
        nbytes = 2 * got if bits == 8 else -(-got * 20 // 8)
        payload = b""
        deadline = time.monotonic() + self.timeout_s
        while len(payload) < nbytes:
            chunk = self.port.read(nbytes - len(payload))
            if not chunk and time.monotonic() > deadline:
                raise EspSdrError("capture payload timed out")
            payload += chunk
        if zlib.crc32(payload) & 0xFFFFFFFF != crc:
            self.sync()
            raise EspSdrError("capture CRC mismatch")
        iq = decode_cap16(payload, got) if bits == 8 else decode_cap20(payload, got)
        return iq, us


def open_esp_port(device: str, baud: int = 2_000_000, timeout_s: float = 2.0):
    try:
        import serial  # type: ignore
    except ImportError as ex:
        raise RuntimeError("ESP-SDR boards need pyserial: pip install pyserial") from ex
    # exclusive: a second opener (a probe, a monitor) gets a clean "busy" instead of
    # silently stealing half the bytes of a capture.
    return serial.Serial(device, baud, timeout=timeout_s, exclusive=True)


# ------------------------------------------------------------------------------- simulator
EspScene = Callable[[float, float, int, float], np.ndarray]


@dataclass
class SimEspSdrPort:
    """Speaks the ESP-SDR protocol over an in-memory 'serial port'. Scene: (center_hz, fs, n, t0)
    -> complex samples. Simulated time advances by `snapshot_gap_s` between captures (the
    real firmware cannot sample between bursts either)."""
    scene: EspScene
    family: str = "C5SDR"
    max_samples: int = 16380
    snapshot_gap_s: float = 0.05
    boot_chatter: bool = True

    def __post_init__(self):
        self.out = bytearray(b"ESP-ROM:esp32c5\r\nboot: ok\r\n" if self.boot_chatter else b"")
        self.freq_mhz = 2437
        self.t = 0.0
        self.gain = "HARDWARE"
        self.inbuf = b""
        self.log: list[str] = []
        self.corrupt_next = False

    def write(self, data: bytes) -> int:
        self.inbuf += data
        while b"\n" in self.inbuf:
            line, self.inbuf = self.inbuf.split(b"\n", 1)
            self._handle(line.decode().strip())
        return len(data)

    def _reply(self, text: str, payload: bytes = b"") -> None:
        self.out += text.encode() + b"\n" + payload

    def _handle(self, cmd: str) -> None:
        self.log.append(cmd)
        p = cmd.split()
        if not p:
            return
        op = p[0]
        if op == "SYNC":
            self._reply(cmd)
        elif op == "INFO":
            self._reply(f"{self.family} 6 burst {self.max_samples}")
        elif op == "CAPS":
            self._reply("CAPS CAP16 CAP20 SPEC")
        elif op == "LIMITS?":
            self._reply('LIMITS {"gain":[0,63,1],"bandwidth":null,"rates":[0,1,2,3,4,5],"bits":[8,10]}')
        elif op == "TRANSPORT?":
            self._reply("TRANSPORT USB 0")
        elif op == "FREQ":
            f = int(p[1])
            if not 100 <= f <= 6000:
                self._reply("ERR range")
                return
            self.freq_mhz = f
            self._reply("OK")
        elif op == "GAIN":
            self.gain = " ".join(p[1:]) or self.gain
            self._reply("OK")
        elif op == "GAIN?":
            self._reply(f"GAIN {self.gain}")
        elif op in ("BANDWIDTH", "RELEASE"):
            self._reply("OK")
        elif op in ("CAP16", "CAP20"):
            n, code = min(int(p[1]), self.max_samples), int(p[2])
            fs = RATE_CODES_MSPS[code] * 1e6
            iq = self.scene(self.freq_mhz * 1e6, fs, n, self.t)
            self.t += n / fs + self.snapshot_gap_s
            payload = encode_cap16(iq) if op == "CAP16" else encode_cap20(iq)
            crc = zlib.crc32(payload) & 0xFFFFFFFF
            if self.corrupt_next:
                payload = bytes([payload[0] ^ 1]) + payload[1:]
                self.corrupt_next = False
            self._reply(f"DATA {n} {crc:08x} {n / fs * 1e6:.1f}", payload)
        else:
            self._reply("ERR unknown")

    def readline(self) -> bytes:
        i = self.out.find(b"\n")
        if i < 0:
            out, self.out = bytes(self.out), bytearray()
            return out
        line, self.out = bytes(self.out[: i + 1]), self.out[i + 1:]
        return line

    def read(self, n: int) -> bytes:
        out, self.out = bytes(self.out[:n]), self.out[n:]
        return out

    def close(self) -> None:
        pass
