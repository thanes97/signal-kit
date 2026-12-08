#!/usr/bin/env bash
# Signal Kit setup for Linux (Debian, Ubuntu, Raspberry Pi OS; a Linux VM works too).
#
#   sudo ./setup.sh               install everything, detect the hardware, write the config
#   sudo ./setup.sh flash-sdr     put ESP-SDR (raw I/Q) on one XIAO ESP32-C5  (browser flasher)
#   sudo ./setup.sh flash-csi     put esp-csi (Wi-Fi sensing) on the other one (Docker build)
#   sudo ./setup.sh detect        re-detect hardware and rewrite /etc/signalkit.toml
#   sudo ./setup.sh doctor        check dependencies, devices, firmware and services
#   sudo ./setup.sh update [REF]  pull the latest Signal Kit (or a tag, e.g. v0.6.1) and reinstall
#
# Options:  --adsb  also install readsb + tar1090 (aircraft map), even with a single dongle
#           --port DEV  (flash-*) which ESP32 to flash
#
# Plug in everything first: the RTL-SDR dongle and both XIAO boards. A board that's new out of
# the bag has no Signal Kit firmware yet; setup says so and tells you which flash step to run.
set -euo pipefail

REPO="$(cd "$(dirname "$0")" && pwd)"
VENV=/opt/signalkit/venv
SK="$VENV/bin/signalkit"
CONF=/etc/signalkit.toml
CACHE=/var/cache/signalkit
ESP_CSI_REPO=https://github.com/espressif/esp-csi
ESP_CSI_REF=8633d67152db2808f141cc1595970aa9cf406045        # tested layout of csi_recv_router
IDF_IMAGE=espressif/idf:release-v5.5                          # ESP32-C5 is supported from v5.5
ESPSDR_FLASHER=https://espargos.net/espsdr/app/flash.html

CMD=install; ADSB=0; PORT=""; REF=""
while [[ $# -gt 0 ]]; do
  case "$1" in
    install|flash-sdr|flash-csi|detect|doctor) CMD=$1 ;;
    update) CMD=update; [[ -n "${2:-}" && "${2:0:1}" != "-" ]] && { REF="$2"; shift; } ;;
    --adsb) ADSB=1 ;;
    --port) PORT="$2"; shift ;;
    -h|--help) sed -n '2,17p' "$0"; exit 0 ;;
    *) echo "unknown argument: $1 (try --help)"; exit 2 ;;
  esac
  shift
done

say()  { printf '\n\033[1m==> %s\033[0m\n' "$*"; }
note() { printf '    %s\n' "$*"; }
die()  { printf '\n!! %s\n' "$*" >&2; exit 1; }
interactive() { [[ -t 0 ]]; }

[[ "$(uname -s)" == Linux ]] || die "Linux only. On a Mac or Windows box, run a Linux VM and pass the USB devices through to it."
[[ $EUID -eq 0 ]] || die "Run with sudo: sudo ./setup.sh $CMD"
REAL_USER="${SUDO_USER:-root}"

# ---------------------------------------------------------------- helpers
board_json() {   # all ESP32 boards, probed: "device role family" per line
  # The daemon holds the boards' serial ports exclusively; probing needs them for a moment.
  systemctl stop signalkit 2>/dev/null || true
  "$SK" devices --probe 2>/dev/null | "$VENV/bin/python" -c '
import json, sys
d = json.load(sys.stdin)
for b in d["esp32"]:
    print(b["device"], b["role"], b.get("family") or "-")'
}

rtl_serials() {
  "$SK" devices 2>/dev/null | "$VENV/bin/python" -c '
import json, sys
for r in json.load(sys.stdin)["rtl_sdr"]:
    print(r.get("serial") or "")'
}

pick_port() {    # $1 = wanted role to replace ("unknown" first, then anything else after a prompt)
  [[ -n "$PORT" ]] && { echo "$PORT"; return; }
  mapfile -t boards < <(board_json)
  [[ ${#boards[@]} -gt 0 ]] || die "No ESP32 boards found. Plug the XIAO in with a USB-C *data* cable."
  local blank=() i
  for i in "${boards[@]}"; do [[ "$(cut -d' ' -f2 <<<"$i")" == unknown ]] && blank+=("$i"); done
  if [[ ${#blank[@]} -eq 1 ]]; then cut -d' ' -f1 <<<"${blank[0]}"; return; fi
  interactive || die "Several boards to choose from; re-run with --port DEVICE (see: signalkit devices --probe)"
  echo "Which board?" >&2
  for i in "${!boards[@]}"; do echo "  [$i] ${boards[$i]}" >&2; done
  read -rp "number: " i
  [[ "$i" =~ ^[0-9]+$ && -n "${boards[$i]:-}" ]] || die "no such board"
  cut -d' ' -f1 <<<"${boards[$i]}"
}

write_config() {
  say "Detecting hardware and writing $CONF"
  local station=()
  if ! grep -q '^lat' "$CONF" 2>/dev/null && interactive; then
    read -rp "    Station location as LAT,LON (e.g. 51.48,-0.00; Enter to skip): " ll
    [[ -n "$ll" ]] && station=(--station "$ll")
  fi
  "$SK" setup --write "$CONF" --force "${station[@]}"
}

rtl433_unit() {   # single-dongle and two-dongle layouts both put rtl_433 on one serial
  local serial; serial="$("$VENV/bin/python" -c '
import tomllib
c = tomllib.load(open("'"$CONF"'", "rb"))
for spec in c.get("radios", {}).values():
    if spec.get("resident") == "rtl433":
        print(spec.get("serial") or ""); break')"
  local dev="-d 0"; [[ -n "$serial" ]] && dev="-d :$serial"
  cat > /etc/systemd/system/rtl433.service <<EOF
[Unit]
Description=Signal Kit resident: rtl_433 sensor feed (433 MHz)
After=network.target

[Service]
ExecStart=/usr/bin/rtl_433 $dev -f 433.92M -M time:iso -M level -F json:/var/log/rtl433.jsonl
Restart=always
RestartSec=5

[Install]
WantedBy=multi-user.target
EOF
  systemctl daemon-reload
}

# ---------------------------------------------------------------- install
do_install() {
  say "Packages"
  apt-get update -q
  apt-get install -y -q rtl-sdr rtl-433 python3 python3-venv python3-pip libusb-1.0-0 git usbutils

  say "Keep the kernel TV-tuner driver off the dongle"
  echo 'blacklist dvb_usb_rtl28xxu' > /etc/modprobe.d/blacklist-rtl.conf
  modprobe -r dvb_usb_rtl28xxu 2>/dev/null || true

  say "USB permissions (RTL-SDR, ESP32) and keep ModemManager off the ESP32 boards"
  install -m 644 "$REPO/udev/60-signalkit.rules" /etc/udev/rules.d/60-signalkit.rules
  udevadm control --reload-rules && udevadm trigger
  for g in plugdev dialout; do getent group $g >/dev/null && usermod -aG $g "$REAL_USER" || true; done

  say "Signal Kit (venv in /opt/signalkit)"
  python3 -m venv "$VENV"
  "$VENV/bin/pip" install -q --upgrade pip
  "$VENV/bin/pip" install -q "$REPO[agent,flash]"
  ln -sf "$SK" /usr/local/bin/signalkit
  ln -sf "$VENV/bin/signalkit-mcp" /usr/local/bin/signalkit-mcp
  mkdir -p /var/lib/signalkit/data "$CACHE"
  touch /var/log/rtl433.jsonl && chmod 644 /var/log/rtl433.jsonl
  install -m 644 "$REPO/udev/signalkit.logrotate" /etc/logrotate.d/signalkit

  write_config

  if lsusb -d 0456:b673 >/dev/null 2>&1; then
    say "ADALM-Pluto found: libiio + pyadi-iio"
    apt-get install -y -q libiio-utils || note "libiio-utils not packaged here; see https://github.com/analogdevicesinc/libiio"
    "$VENV/bin/pip" install -q "$REPO[pluto]" || note "pyadi-iio install failed; Pluto apps will say so"
  fi

  local n; n=$(rtl_serials | wc -l)
  if [[ $ADSB == 1 || $n -ge 2 ]]; then
    say "Aircraft: readsb + tar1090"
    bash -c "$(wget -qO - https://github.com/wiedehopf/adsb-scripts/raw/master/readsb-install.sh)"
    bash -c "$(wget -nv -O - https://github.com/wiedehopf/tar1090/raw/master/install.sh)"
    local s; s="$("$VENV/bin/python" -c '
import tomllib
c = tomllib.load(open("'"$CONF"'", "rb"))
print(next((r.get("serial") or "" for r in c["radios"].values() if r.get("resident") == "readsb"), ""))')"
    [[ -n "$s" ]] && ! grep -q -- "--device $s" /etc/default/readsb && \
      sed -i "s/^RECEIVER_OPTIONS=\"/RECEIVER_OPTIONS=\"--device $s /" /etc/default/readsb
    systemctl restart readsb || true
  fi

  say "Services"
  rtl433_unit
  install -m 644 "$REPO/systemd/signalkit.service" /etc/systemd/system/signalkit.service
  systemctl daemon-reload
  [[ $n -ge 1 ]] && systemctl enable --now rtl433 || note "no dongle yet: rtl433 not started"
  systemctl enable signalkit

  next_steps
  systemctl start signalkit
}

next_steps() {
  local need_sdr=1 need_csi=1 blank=0 line
  while read -r line; do
    case "$(cut -d' ' -f2 <<<"$line")" in
      espsdr) need_sdr=0 ;; csi) need_csi=0 ;; unknown) blank=$((blank+1)) ;;
    esac
  done < <(board_json)
  "$SK" doctor --hardware || true
  if [[ $blank -gt 0 ]]; then
    say "Next: firmware for the XIAO boards ($blank without Signal Kit firmware)"
    [[ $need_sdr == 1 ]] && note "sudo ./setup.sh flash-sdr   # raw I/Q 'eyes' board (2 minutes, browser)"
    [[ $need_csi == 1 ]] && note "sudo ./setup.sh flash-csi   # Wi-Fi sensing board (needs Docker; ~10 min first time)"
  fi
  say "Done"
  note "Status:  signalkit doctor --hardware   |   signalkit events --hours 1   |   journalctl -u signalkit -f"
  note "Enroll your own gadgets:  signalkit run tx_fingerprint --arg enroll=\"My phone\""
  [[ "$REAL_USER" != root ]] && note "(log out and back in once so $REAL_USER picks up the dialout/plugdev groups)"
}

# ---------------------------------------------------------------- ESP-SDR (browser flasher)
do_flash_sdr() {
  [[ -x "$SK" ]] || die "Run sudo ./setup.sh first."
  local port; port="$(pick_port)"
  say "Flash ESP-SDR onto $port"
  systemctl stop signalkit 2>/dev/null || true
  note "ESP-SDR ships as a browser flasher (Chrome, Edge or Chromium; Web Serial)."
  note "1. Open: $ESPSDR_FLASHER"
  note "2. Pick the ESP32-C5 profile, Connect, choose the port that matches:"
  note "     $(readlink -f "$port")  ($port)"
  note "3. Install, wait for it to finish, then come back here."
  if [[ "$REAL_USER" != root ]] && command -v xdg-open >/dev/null; then
    sudo -u "$REAL_USER" xdg-open "$ESPSDR_FLASHER" >/dev/null 2>&1 || true
  fi
  interactive && read -rp "    Press Enter when the flasher says it's done... "
  sleep 2
  local role; role="$(board_json | awk -v p="$port" '$1==p{print $2}')"
  [[ "$role" == espsdr ]] && note "ESP-SDR answers on $port." || note "!! $port does not answer as ESP-SDR yet (re-plug it, then: sudo ./setup.sh detect)"
  write_config
  systemctl restart signalkit
}

# ---------------------------------------------------------------- esp-csi (Docker build + esptool)
do_flash_csi() {
  [[ -x "$SK" ]] || die "Run sudo ./setup.sh first."
  if ! command -v docker >/dev/null; then
    interactive || die "Docker is needed to build the firmware: apt-get install docker.io"
    read -rp "    Docker is needed to build the Wi-Fi sensing firmware. Install docker.io now? [Y/n] " a
    [[ "${a:-y}" =~ ^[Yy] ]] || die "Skipped."
    apt-get install -y -q docker.io && systemctl enable --now docker
  fi
  local port; port="$(pick_port)"
  local role; role="$(board_json | awk -v p="$port" '$1==p{print $2}')"
  if [[ "$role" == espsdr ]]; then
    interactive || die "$port runs ESP-SDR; refusing to overwrite without a prompt."
    read -rp "    $port is your ESP-SDR board. Overwrite it with Wi-Fi sensing firmware? [y/N] " a
    [[ "${a:-n}" =~ ^[Yy] ]] || die "Left it alone."
  fi

  say "esp-csi source (pinned)"
  if [[ ! -d "$CACHE/esp-csi/.git" ]]; then
    git clone -q "$ESP_CSI_REPO" "$CACHE/esp-csi"
  fi
  git -C "$CACHE/esp-csi" fetch -q origin "$ESP_CSI_REF" 2>/dev/null || git -C "$CACHE/esp-csi" fetch -q origin
  git -C "$CACHE/esp-csi" checkout -q "$ESP_CSI_REF"

  # The board joins your Wi-Fi and pings the router 100x/s; the CSI rides on the replies.
  # The credentials end up inside the board's firmware (that's how it connects). They are never
  # written to Signal Kit's config: the only copy on disk is in a private temp dir that is wiped
  # as soon as the build finishes, even if it fails.
  interactive || die "flash-csi needs to ask for your Wi-Fi name and password; run it in a terminal."
  local work; work="$(mktemp -d)"; chmod 700 "$work"
  trap 'rm -rf "$work"' EXIT
  say "Wi-Fi for the sensing board (2.4 or 5 GHz, WPA2/WPA3-personal)"
  local ssid pass
  read -rp  "    Network name (SSID): " ssid
  read -rsp "    Password (hidden, not saved): " pass; echo
  [[ -n "$ssid" ]] || die "empty SSID"
  esc() { sed -e 's/\\/\\\\/g' -e 's/"/\\"/g' <<<"$1"; }
  umask 077
  printf 'CONFIG_EXAMPLE_WIFI_SSID="%s"\nCONFIG_EXAMPLE_WIFI_PASSWORD="%s"\n' "$(esc "$ssid")" "$(esc "$pass")" > "$work/wifi.defaults"
  unset pass
  cp "$REPO/firmware/csi/sdkconfig.signalkit" "$work/"
  chown -R "${SUDO_UID:-0}:${SUDO_GID:-0}" "$work"

  say "Building csi_recv_router for esp32c5 in $IDF_IMAGE (first run downloads ~4 GB)"
  docker run --rm -u "${SUDO_UID:-0}:${SUDO_GID:-0}" -e HOME=/tmp \
    -v "$CACHE/esp-csi":/src:ro -v "$work":/work "$IDF_IMAGE" bash -c '
      set -e
      cp -r /src/examples/get-started/csi_recv_router /work/proj
      cd /work/proj
      idf.py -B /work/build -D SDKCONFIG=/work/sdkconfig \
        -D "SDKCONFIG_DEFAULTS=sdkconfig.defaults;/work/sdkconfig.signalkit;/work/wifi.defaults" \
        set-target esp32c5 build' \
    || die "Firmware build failed (see above)."

  say "Flashing $port"
  systemctl stop signalkit 2>/dev/null || true
  ( cd "$work/build" && "$VENV/bin/python" -m esptool --chip esp32c5 -p "$port" -b 460800 \
      --before default-reset --after hard-reset write-flash @flash_args ) \
    || die "Flashing failed. Hold BOOT, tap RESET, release BOOT, then re-run with --port $port"
  rm -rf "$work"; trap - EXIT

  say "Waiting for CSI to flow (the board has to join Wi-Fi first)"
  local i role2=""
  for i in 1 2 3 4 5 6; do
    sleep 5
    role2="$(board_json | awk -v p="$port" '$1==p{print $2}')"
    [[ "$role2" == csi ]] && break
  done
  [[ "$role2" == csi ]] && note "CSI is streaming from $port." \
    || note "!! No CSI yet. Most often: wrong Wi-Fi password, or the router is out of range. Re-run flash-csi to fix."
  write_config
  systemctl restart signalkit
}

# ---------------------------------------------------------------- update
do_update() {
  [[ -d "$REPO/.git" ]] || die "This copy isn't a git clone (zip download?). Clone it instead:
    git clone https://github.com/thanes97/signal-kit && cd signal-kit && sudo ./setup.sh"
  [[ -x "$SK" ]] || die "Run sudo ./setup.sh first."
  local git=(git -C "$REPO" -c safe.directory="$REPO")
  [[ "$REAL_USER" != root ]] && git=(sudo -u "$REAL_USER" git -C "$REPO")
  if [[ -n "$("${git[@]}" status --porcelain --untracked-files=no)" ]]; then
    die "You have local edits in $REPO. Commit or stash them (git stash), then update again."
  fi
  local before; before="$("${git[@]}" describe --tags --always)"
  say "Fetching"
  "${git[@]}" fetch -q --tags origin
  if [[ -n "$REF" ]]; then
    "${git[@]}" checkout -q "$REF" || die "No such version: $REF (see: git -C $REPO tag)"
  else
    "${git[@]}" checkout -q main && "${git[@]}" merge -q --ff-only origin/main \
      || die "main has diverged from GitHub; sort it out with git, then update again"
  fi
  local after; after="$("${git[@]}" describe --tags --always)"
  if [[ "$before" == "$after" ]]; then note "Already at $after."; return; fi
  say "Reinstalling ($before -> $after)"
  local extras="agent,flash"; "$VENV/bin/python" -c "import adi" 2>/dev/null && extras="$extras,pluto"
  "$VENV/bin/pip" install -q "$REPO[$extras]"
  install -m 644 "$REPO/udev/60-signalkit.rules" /etc/udev/rules.d/60-signalkit.rules
  udevadm control --reload-rules
  install -m 644 "$REPO/systemd/signalkit.service" /etc/systemd/system/signalkit.service
  systemctl daemon-reload
  systemctl stop signalkit 2>/dev/null || true
  "$SK" doctor --hardware || true
  systemctl start signalkit
  note "Updated to $after. What changed: $REPO/CHANGELOG.md   (roll back: sudo ./setup.sh update $before)"
}

case "$CMD" in
  install)   do_install ;;
  update)    do_update ;;
  flash-sdr) do_flash_sdr ;;
  flash-csi) do_flash_csi ;;
  detect)    write_config; rtl433_unit; systemctl restart rtl433 signalkit 2>/dev/null || true ;;
  doctor)    systemctl stop signalkit 2>/dev/null || true
             "$SK" doctor --hardware || true
             systemctl start signalkit ;;
esac
