# Raspberry Pi box: analog into Goggles 3, no laptop

A small, battery-powered Pi replaces the PC in the Goggles 3 analog path, so there is nothing to carry
to the field but the Pi, the receiver and a power bank.

```
drone VTX (5.8 GHz)
  -> analog receiver (USB, or AV output + an AV-to-USB capture stick)
  -> Raspberry Pi 4  (reads /dev/video0, encodes x264 1080p30 with the Eyepiece settings)
  -> USB cable -> rooted DJI Goggles 3
  -> the goggles show the analog picture
```

This is **route 3** of [shramko-analog-fpv-link](https://github.com/AndriiShramko/shramko-analog-fpv-link):
an external receiver fed through the existing bridge. The goggles are **temporarily rooted** (it clears on
reboot); the Pi does not touch the goggles' own radio.

## What you need

- **Raspberry Pi 4** (or newer). The Pi encodes 1080p30 with x264 on the CPU; a Pi 3 is too slow.
- A **5.8 GHz analog receiver**. If it has a USB (UVC) output it plugs straight into the Pi; if it has
  only an AV output, add an **AV-to-USB capture stick** (MacroSilicon MS210x).
- A **USB cable** from the Pi to the Goggles 3, and a **power bank** for the Pi (and the receiver).
- DJI **Goggles 3** on a supported firmware (01.00.1300 / 1400 / 1600).

## Run

```bash
bash scripts/run_pi.sh                        # auto-picks the capture device
bash scripts/run_pi.sh --analog-device /dev/video0
```

The first run installs `ffmpeg`, `adb`, `v4l-utils`, `pyusb` and a udev rule so the goggles are reachable
without `sudo`. Then it roots the goggles, deploys the receiver into them, and streams. Put the goggles on
when it says **READY**.

To start it automatically on boot, add the same command as a `systemd` service or an `@reboot` cron line.

## Status

- **Built and offline-checked**: the Pi ffmpeg command uses V4L2 input and the strict Eyepiece encoder
  (x264, 1080p, 1 ref, no B-frames, Annex-B AUD, keyint 30). The loopback self-test passes.
- **Not yet run on a real Pi with a receiver and real Goggles 3.** Measure the glass-to-glass delay when
  the hardware is in hand; a Pi 4 at 1080p30 x264 should keep up, but this needs confirming.
- **Later:** the Pi's hardware encoder (`h264_v4l2m2m`) could cut CPU load, but it can't be told the
  Eyepiece 1-reference / 4-bit `frame_num` constraints, so it stays out until checked on live goggles.
