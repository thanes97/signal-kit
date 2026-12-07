"""Helpers shared by the built-in apps."""
from __future__ import annotations

import json
import math
import shlex
import shutil
import subprocess
import threading
import time
from typing import Callable, Iterator

EARTH_KM = 6371.0


def distance_bearing(lat1, lon1, lat2, lon2) -> tuple[float, float]:
    """Great-circle distance (km) and initial bearing (deg) from point 1 to point 2."""
    p1, p2, dl = math.radians(lat1), math.radians(lat2), math.radians(lon2 - lon1)
    c = math.sin(p1) * math.sin(p2) + math.cos(p1) * math.cos(p2) * math.cos(dl)
    d = EARTH_KM * math.acos(max(-1.0, min(1.0, c)))
    b = math.degrees(math.atan2(math.sin(dl) * math.cos(p2),
                                math.cos(p1) * math.sin(p2) - math.sin(p1) * math.cos(p2) * math.cos(dl)))
    return d, b % 360


def have(program: str) -> bool:
    return shutil.which(program) is not None


def require_programs(*programs: str) -> None:
    missing = [p for p in programs if not have(p)]
    if missing:
        raise RuntimeError(f"missing program(s): {', '.join(missing)} (see README, 'Extras')")


def format_cmd(template: str | list, **values) -> list[str]:
    if isinstance(template, str):
        return [part.format(**values) for part in shlex.split(template)]
    return [str(part).format(**values) for part in template]


def supervise(cmd: list[str], ctx, on_line: Callable[[str], None], stdin=None,
              env: dict | None = None) -> int:
    """Run an external program until it exits or the app's window ends; feed each stdout line."""
    ctx.log.info("starting: %s", " ".join(cmd))
    proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, stdin=stdin,
                            text=True, bufsize=1, env=env)

    def reader():
        for line in proc.stdout:
            line = line.rstrip("\n")
            if line:
                try:
                    on_line(line)
                except Exception as ex:                       # a bad line must not kill the feed
                    ctx.log.debug("line handler failed: %s", ex)

    th = threading.Thread(target=reader, daemon=True)
    th.start()
    while proc.poll() is None:
        if not ctx.sleep(1):
            proc.terminate()
            try:
                proc.wait(10)
            except subprocess.TimeoutExpired:
                proc.kill()
            break
    th.join(timeout=5)
    return proc.returncode or 0


def json_or_text(line: str) -> dict:
    try:
        v = json.loads(line)
        return v if isinstance(v, dict) else {"value": v}
    except json.JSONDecodeError:
        return {"text": line}


def tail_lines(path, ctx, poll_s: float = 1.0, from_end: bool = True) -> Iterator[str]:
    """Follow a growing text file (handles rotation by reopening when it shrinks)."""
    import os
    f = None
    pos = 0
    while ctx.running():
        try:
            if f is None:
                f = open(path)
                if from_end:
                    f.seek(0, os.SEEK_END)
                pos = f.tell()
            size = os.path.getsize(path)
            if size < pos:                                    # rotated/truncated
                f.close(); f = None; from_end = False
                continue
            line = f.readline()
            if line:
                pos = f.tell()
                yield line.rstrip("\n")
                continue
        except FileNotFoundError:
            pass
        if not ctx.sleep(poll_s):
            break
    if f:
        f.close()


def utc_iso(ts: float | None = None) -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(ts or time.time()))
