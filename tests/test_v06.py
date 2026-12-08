"""v0.6: the stoke build (one Nooelec SMArt v5 + two XIAO ESP32-C5). Config that really is
one radio, hardware detection and firmware probing, generated config, time-sliced schedules,
dongle identity / bias-tee guard, and the setup script's static checks."""
import subprocess
import tomllib
from pathlib import Path

import numpy as np
import pytest

from signalkit.apps.wifi_csi import split_serial_spec
from signalkit.core import Config, load_apps
from signalkit.core.app import Continuous, Every, OnDemand, effective_schedule
from signalkit.core.devices import EspBoard, RtlDongle, plan_config, probe, probe_port, to_toml
from signalkit.hal import Radio
from signalkit.hal.radio import dongle_capabilities
from signalkit.ll import SimTransport
from signalkit.ll.espsdr import SimEspSdrPort
from signalkit.ll.rtl2832u import build_eeprom, parse_eeprom_strings

REPO = Path(__file__).resolve().parents[1]
CSI_PORT = "/dev/serial/by-id/usb-Espressif_USB_JTAG_serial_debug_unit_AA:BB:CC:DD:EE:02-if00"
SDR_PORT = "/dev/serial/by-id/usb-Espressif_USB_JTAG_serial_debug_unit_AA:BB:CC:DD:EE:01-if00"


# ---------------------------------------------------------------- config
def test_user_radios_replace_defaults():
    c = Config.from_dict({"radios": {"A": {"serial": "38923712", "resident": "rtl433"}}})
    assert list(c["radios"]) == ["A"]                          # no phantom radio B
    assert c["radios"]["A"]["ppm"] == 0 and c["radios"]["A"]["antenna"] == "vhf"
    assert c["arbiter"]["borrow_order"] == ["A"]
    assert Config()["radios"].keys() == {"A", "B"}              # defaults untouched


def test_schedule_overrides():
    apps = load_apps()
    ar = apps["appliance_radar"]
    assert isinstance(effective_schedule(ar, {}), Continuous)
    s = effective_schedule(ar, {"every_minutes": 10, "duration_s": 240})
    assert isinstance(s, Every) and s.minutes == 10 and s.duration_s == 240
    assert isinstance(effective_schedule(ar, {"on_demand": True}), OnDemand)


def test_serial_spec_with_colons_in_stable_path():
    assert split_serial_spec(f"{CSI_PORT}:921600") == (CSI_PORT, 921600)
    assert split_serial_spec(CSI_PORT) == (CSI_PORT, 921600)    # MAC colons aren't a baud rate
    assert split_serial_spec("/dev/ttyACM1:115200") == ("/dev/ttyACM1", 115200)


# ---------------------------------------------------------------- dongle identity
def test_eeprom_strings_roundtrip_and_capabilities():
    ee = build_eeprom("Nooelec", "NESDR SMArt v5", "38923712")
    s = parse_eeprom_strings(ee)
    assert (s["manufacturer"], s["product"], s["serial"]) == ("Nooelec", "NESDR SMArt v5", "38923712")
    assert (s["vid"], s["pid"]) == (0x0BDA, 0x2838)
    assert parse_eeprom_strings(bytes(256)) == {}
    assert dongle_capabilities(s)["bias_tee"] is False
    assert dongle_capabilities({"manufacturer": "RTL-SDR Blog"})["bias_tee"] is True
    assert dongle_capabilities({})["bias_tee"] is None


def test_bias_tee_refused_on_nooelec_allowed_elsewhere():
    r = Radio(SimTransport(eeprom=build_eeprom("Nooelec", "NESDR SMArt v5", "38923712")))
    with pytest.raises(RuntimeError, match="no bias tee"):
        r.set_bias_tee(True)
    r.set_bias_tee(False)                                       # turning it off is always fine
    for maker in ("RTL-SDR Blog", "Generic"):
        r2 = Radio(SimTransport(eeprom=build_eeprom(maker, "Blog V3", "00000001")))
        r2.set_bias_tee(True)
        assert r2.bias_tee


# ---------------------------------------------------------------- probing
class FakeClock:
    def __init__(self):
        self.t = 0.0

    def __call__(self):
        self.t += 0.05
        return self.t


class CsiPort:
    """A board running esp-csi: ignores input, prints CSI lines forever."""
    def __init__(self):
        self.n = 0

    def write(self, data):
        return len(data)

    def readline(self):
        self.n += 1
        return f'CSI_DATA,{self.n},aa:bb:cc:dd:ee:ff,-40,11,-96,0,0,36,{self.n},100,0,0,0,"[1,2,3,4]"\n'.encode()

    def close(self):
        pass


class SilentPort:
    def write(self, data):
        return len(data)

    def readline(self):
        return b""

    def close(self):
        pass


def test_probe_identifies_firmware():
    sdr = SimEspSdrPort(lambda c, fs, n, t0: np.zeros(n, complex))
    role, detail = probe_port(sdr, clock=FakeClock())
    assert role == "espsdr" and detail == {"family": "C5SDR", "max_samples": 16380}
    assert any(c.startswith("SYNC ") for c in sdr.log) and "INFO" in sdr.log
    assert probe_port(CsiPort(), clock=FakeClock())[0] == "csi"
    assert probe_port(SilentPort(), clock=FakeClock())[0] == "unknown"


def test_probe_reports_busy_port():
    def opener(dev):
        raise OSError(11, "Could not exclusively lock port: Resource temporarily unavailable")
    b = probe(EspBoard(SDR_PORT), opener=opener)
    assert b.role == "busy"


# ---------------------------------------------------------------- the stoke plan
def stoke_hw():
    rtl = [RtlDongle(0, "Nooelec", "NESDR SMArt v5", "38923712")]
    boards = [EspBoard(SDR_PORT, role="espsdr", family="C5SDR"), EspBoard(CSI_PORT, role="csi")]
    return rtl, boards


def test_stoke_plan_is_a_working_config():
    rtl, boards = stoke_hw()
    plan, notes = plan_config(rtl, boards, 51.48, -0.0015, platform="linux")
    cfg = Config.from_dict(tomllib.loads(to_toml(plan)))        # through TOML and back
    assert list(cfg["radios"]) == ["A"] and cfg["radios"]["A"]["resident"] == "rtl433"
    assert cfg["radios"]["A"]["serial"] == "38923712"
    assert cfg.data["espsdr"]["port"] == SDR_PORT
    assert split_serial_spec(cfg.data["apps"]["wifi_csi"]["source"][len("serial:"):])[0] == CSI_PORT
    en = cfg["daemon"]["enabled"]
    for app in ("feeds", "wifi_csi", "appliance_radar", "wifi_weather", "tx_fingerprint",
                "rf_nervous_system", "detect"):
        assert app in en
    assert "basics" not in en and "adsb_weather" not in en     # no readsb on this station
    apps = load_apps()
    for a in en:
        assert a in apps
    # the three ESP-SDR apps take turns instead of all claiming Continuous()
    burst = [a for a in en if apps[a].needs.burst]
    assert sorted(burst) == ["appliance_radar", "tx_fingerprint", "wifi_weather"]
    for a in burst:
        assert isinstance(effective_schedule(apps[a], cfg.app_config(a, apps[a].defaults)), Every)
    assert cfg.app_config("feeds", apps["feeds"].defaults)["aircraft_url"] == ""
    assert any("no bias tee" in n for n in notes)
    assert cfg.station["lat"] == 51.48


def test_plan_flags_blank_boards_and_two_dongles():
    rtl = [RtlDongle(0, "RTL-SDR Blog", "Blog V3", "00001090"), RtlDongle(1, "RTL-SDR Blog", "Blog V3", "00000433")]
    plan, notes = plan_config(rtl, [EspBoard("/dev/ttyACM0")], platform="linux")
    assert plan["radios"]["A"]["resident"] == "readsb" and plan["radios"]["B"]["resident"] == "rtl433"
    assert any("flash" in n and "/dev/ttyACM0" in n for n in notes)
    assert any("lat/lon" in n for n in notes)
    assert "espsdr" not in plan


def test_setup_cli_writes_and_preserves(tmp_path, monkeypatch):
    import signalkit.core.devices as dev
    from signalkit.cli import main
    rtl, boards = stoke_hw()
    monkeypatch.setattr(dev, "list_rtl", lambda: rtl)
    monkeypatch.setattr(dev, "list_esp_ports", lambda: [EspBoard(b.device) for b in boards])
    roles = {b.device: b for b in boards}
    monkeypatch.setattr(dev, "probe", lambda b, opener=None: roles[b.device])
    out = tmp_path / "signalkit.toml"
    assert main(["setup", "--write", str(out), "--station", "40.0,-105.3"]) == 0
    first = tomllib.loads(out.read_text())
    assert first["station"] == {"lat": 40.0, "lon": -105.3}
    assert main(["setup", "--write", str(out)]) == 1           # refuses to clobber
    text = out.read_text().replace('serial = "38923712"', 'serial = "38923712"\nppm = 1.3')
    out.write_text(text)
    assert main(["setup", "--write", str(out), "--force"]) == 0
    again = tomllib.loads(out.read_text())
    assert again["station"] == {"lat": 40.0, "lon": -105.3}    # location kept
    assert again["radios"]["A"]["ppm"] == 1.3                   # measured ppm kept
    assert (tmp_path / "signalkit.toml.bak").exists()


# ---------------------------------------------------------------- setup script
def test_setup_script_static():
    sh = REPO / "setup.sh"
    assert subprocess.run(["bash", "-n", str(sh)]).returncode == 0
    text = sh.read_text()
    assert "read -rsp" in text and "rm -rf \"$work\"" in text   # password hidden, temp wiped
    assert "do_update" in text and "--ff-only" in text                # update never rewrites history
    assert "CONFIG_EXAMPLE_WIFI_PASSWORD" not in (REPO / "firmware/csi/sdkconfig.signalkit").read_text()
    rules = (REPO / "udev/60-signalkit.rules").read_text()
    assert "ID_MM_DEVICE_IGNORE" in rules and '"303a"' in rules and '"2838"' in rules
    overlay = (REPO / "firmware/csi/sdkconfig.signalkit").read_text()
    assert "CONFIG_ESP_CONSOLE_USB_SERIAL_JTAG=y" in overlay


def test_cli_run_daemon_pause_only_for_esp32_apps(monkeypatch):
    import argparse
    import signalkit.cli as cli
    apps = load_apps()
    calls = []
    monkeypatch.setattr(cli.subprocess, "run", lambda *a, **k: calls.append(a) or subprocess.CompletedProcess(a, 1))
    monkeypatch.setattr(cli.shutil, "which", lambda prog: "/bin/" + prog)
    sim = argparse.Namespace(sim=True)
    real = argparse.Namespace(sim=False)
    assert cli._pause_daemon_for(apps["appliance_radar"], sim) is False
    assert cli._pause_daemon_for(apps["detect"], real) is False          # RTL app: arbiter's job
    assert cli._pause_daemon_for(apps["wifi_csi"], real) is False        # daemon not active (rc=1)
    assert calls and calls[-1][0][:2] == ["systemctl", "is-active"]
