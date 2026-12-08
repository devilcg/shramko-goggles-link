#!/usr/bin/env bash
# Shramko Goggles Link on a Raspberry Pi (experimental): a small, battery-powered box that feeds an
# analog 5.8 GHz receiver into a rooted DJI Goggles 3 over USB - no laptop in the field.
#
#   receiver (USB, or AV + capture stick) -> Pi (x264 1080p30) -> Goggles 3
#
# Usage:
#   bash scripts/run_pi.sh                 # auto-pick the capture device
#   bash scripts/run_pi.sh --analog-device /dev/video0
#
# First run installs what's missing (asks via apt). Needs a Pi 4 or newer (x264 1080p30 on the CPU).
# This is route 3 of shramko-analog-fpv-link; the goggles are temporarily rooted (clears on reboot).
set -e

HERE="$(cd "$(dirname "$0")/.." && pwd)"
cd "$HERE"

say() { printf '\n== %s ==\n' "$1"; }

# 1) Dependencies (Debian / Raspberry Pi OS)
need=()
for pkg in ffmpeg adb v4l-utils python3 python3-venv libusb-1.0-0; do
    dpkg -s "$pkg" >/dev/null 2>&1 || need+=("$pkg")
done
if [ "${#need[@]}" -gt 0 ]; then
    say "Installing: ${need[*]}"
    sudo apt-get update
    sudo apt-get install -y "${need[@]}"
fi

# 2) Python venv with pyusb (for the DUML ADB-enable over USB)
VENV="$HERE/work/venv-pi"
if [ ! -d "$VENV" ]; then
    say "Python venv"
    python3 -m venv "$VENV"
    "$VENV/bin/pip" install --upgrade pip
    "$VENV/bin/pip" install pyusb
fi

# 3) USB permissions: the goggles need libusb access without sudo. Add a udev rule once (DJI vendor 2ca3).
RULE=/etc/udev/rules.d/51-dji-goggles.rules
if [ ! -f "$RULE" ]; then
    say "USB permission rule for the goggles (one-time, needs sudo)"
    echo 'SUBSYSTEM=="usb", ATTR{idVendor}=="2ca3", MODE="0660", GROUP="plugdev"' | sudo tee "$RULE" >/dev/null
    sudo udevadm control --reload-rules && sudo udevadm trigger || true
    echo "If the goggles were already plugged in, unplug and replug them."
fi

# 4) Show what capture devices are present, as a hint
say "Capture devices (/dev/video*)"
ls /dev/video* 2>/dev/null || echo "  none yet - plug in the receiver / capture stick"

# 5) Run: deploy to Goggles 3 and stream the receiver
say "Starting (Ctrl+C to stop)"
exec "$VENV/bin/python" shramko_goggles_link.py --analog "$@"
