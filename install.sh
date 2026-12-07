#!/usr/bin/env bash
# Signal Kit installer for Debian, Ubuntu and Raspberry Pi OS.
#   sudo ./install.sh            core: radios, readsb, rtl_433, signalkit daemon, MCP server
#   sudo ./install.sh --extras   also redsea, multimon-ng, skyfield, faster-whisper (bigger)
# Label the radios first (README, "Quick start") so both serials exist.
set -euo pipefail

if [[ $EUID -ne 0 ]]; then echo "Run with sudo: sudo ./install.sh"; exit 1; fi
REPO="$(cd "$(dirname "$0")" && pwd)"
EXTRAS=0; [[ "${1:-}" == "--extras" ]] && EXTRAS=1

echo "==> Packages"
apt-get update -q
apt-get install -y -q rtl-sdr rtl-433 python3 python3-venv python3-pip libusb-1.0-0 wget

echo "==> Keep the kernel TV-tuner driver off the radios"
echo 'blacklist dvb_usb_rtl28xxu' > /etc/modprobe.d/blacklist-rtl.conf
modprobe -r dvb_usb_rtl28xxu 2>/dev/null || true

echo "==> Radio A resident: readsb + tar1090 (aircraft)"
bash -c "$(wget -qO - https://github.com/wiedehopf/adsb-scripts/raw/master/readsb-install.sh)"
bash -c "$(wget -nv -O - https://github.com/wiedehopf/tar1090/raw/master/install.sh)"
if ! grep -q -- '--device 00001090' /etc/default/readsb; then
  sed -i 's/^RECEIVER_OPTIONS="/RECEIVER_OPTIONS="--device 00001090 /' /etc/default/readsb
fi
systemctl restart readsb

echo "==> Radio B resident: rtl_433 (sensors)"
install -m 644 "$REPO/systemd/rtl433.service" /etc/systemd/system/rtl433.service
touch /var/log/rtl433.jsonl && chmod 644 /var/log/rtl433.jsonl

echo "==> Signal Kit (venv in /opt/signalkit)"
python3 -m venv /opt/signalkit/venv
/opt/signalkit/venv/bin/pip install -q --upgrade pip
/opt/signalkit/venv/bin/pip install -q "$REPO[agent]"
ln -sf /opt/signalkit/venv/bin/signalkit /usr/local/bin/signalkit
ln -sf /opt/signalkit/venv/bin/signalkit-mcp /usr/local/bin/signalkit-mcp
mkdir -p /var/lib/signalkit/data
[[ -f /etc/signalkit.toml ]] || install -m 644 "$REPO/config.example.toml" /etc/signalkit.toml

if [[ $EXTRAS == 1 ]]; then
  echo "==> Extras"
  apt-get install -y -q multimon-ng || true
  apt-get install -y -q redsea || echo "redsea not packaged here; build from https://github.com/windytan/redsea"
  /opt/signalkit/venv/bin/pip install -q "$REPO[all]"
fi

install -m 644 "$REPO/systemd/signalkit.service" /etc/systemd/system/signalkit.service
systemctl daemon-reload
systemctl enable --now rtl433 signalkit

echo
echo "Done."
echo "  Live aircraft map:  http://$(hostname -I | awk '{print $1}')/tar1090"
echo "  Next: edit /etc/signalkit.toml ([station] lat/lon), then: sudo systemctl restart signalkit"
echo "  Check:  signalkit doctor   |   signalkit apps   |   signalkit events --hours 1"
