#!/usr/bin/env bash
# Signal Kit installer for Debian, Ubuntu and Raspberry Pi OS.
# Run from the repo folder:  sudo ./install.sh
# Label the radios first (see README, "Label the radios"), so both serials exist.
set -euo pipefail

if [[ $EUID -ne 0 ]]; then echo "Run with sudo: sudo ./install.sh"; exit 1; fi
USER_NAME="${SUDO_USER:-$(logname)}"
USER_HOME="$(getent passwd "$USER_NAME" | cut -d: -f6)"
REPO="$(cd "$(dirname "$0")" && pwd)"

echo "==> Packages"
apt-get update -q
apt-get install -y -q rtl-sdr rtl-433 python3 python3-pip python3-matplotlib wget

echo "==> Stop the kernel TV-tuner driver from grabbing the radios"
echo 'blacklist dvb_usb_rtl28xxu' > /etc/modprobe.d/blacklist-rtl.conf
modprobe -r dvb_usb_rtl28xxu 2>/dev/null || true

echo "==> Radio A: readsb + tar1090 (aircraft)"
bash -c "$(wget -qO - https://github.com/wiedehopf/adsb-scripts/raw/master/readsb-install.sh)"
bash -c "$(wget -nv -O - https://github.com/wiedehopf/tar1090/raw/master/install.sh)"
if ! grep -q -- '--device 00001090' /etc/default/readsb; then
  sed -i 's/^RECEIVER_OPTIONS="/RECEIVER_OPTIONS="--device 00001090 /' /etc/default/readsb
fi
systemctl restart readsb

echo "==> Radio B: rtl_433 service (sensors)"
install -m 644 "$REPO/systemd/rtl433.service" /etc/systemd/system/rtl433.service
touch /var/log/rtl433.jsonl && chmod 644 /var/log/rtl433.jsonl

echo "==> Ingester service"
sed -e "s|__USER__|$USER_NAME|" -e "s|__HOME__|$USER_HOME|" -e "s|__REPO__|$REPO|" \
  "$REPO/systemd/signal-ingest.service" > /etc/systemd/system/signal-ingest.service

systemctl daemon-reload
systemctl enable --now rtl433 signal-ingest

echo
echo "Done. Live map: http://$(hostname -I | awk '{print $1}')/tar1090"
echo "Database: $USER_HOME/signals.db   Check radios: rtl_test -t"
echo "Agent hookup: see README, 'Connect your agent'."
