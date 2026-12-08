#!/usr/bin/env bash
# Kept for older instructions: the installer is now setup.sh (it detects one or two dongles
# and the ESP32 boards). install.sh always adds the aircraft map, like the original two-radio
# layout did.
exec "$(cd "$(dirname "$0")" && pwd)/setup.sh" install --adsb "$@"
