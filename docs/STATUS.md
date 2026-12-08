# Status

Updated: 2026-11-30, version 1.3.0 (source; the published installer is still 1.2.0).

## In short

**Works today on DJI Goggles 3:** the PC screen shows inside the goggles over the USB cable, 1080p, about 100 frames per second on a graphics-card encoder (60 on the processor), with head tracking forwarded to opentrack. One file, `ShramkoGogglesLink-Setup-1.2.0.exe`, does everything and needs nothing else installed.

- Download (e-mail gate): https://drony-bydgoszcz.flyreelstudio.eu/en/dji-goggles/
- 35 s demo: https://youtu.be/kaMC9F0RkKg

**DJI Goggles 2:** confirmed working on macOS (2026-11-30, Intel MacBook Pro) - the picture shows in the goggles, smoothly. **Integra:** built, not yet run. See below.

## 1.3.0: macOS (Goggles 2 confirmed; Goggles 3 experimental)

- **Seen working live, 2026-11-30:** DJI Goggles 2 (firmware 01.11, identity `E3T ZV900 AC`) on an Intel MacBook Pro (Touch Bar, macOS 26.5.2, no Homebrew), USB-A to USB-C cable through a USB 2.0 hub. ScreenCaptureKit + VideoToolbox, 100 fps target, 20 Mbps; the picture shows in the goggles. Largest frame seen 333 KB (goggles-bridge reports freezes above ~65 KB on Windows) - watch for freezes on busy scenes.
- Over USB-C to USB-C the Mac saw no device at all (`ioreg -p IOUSB` empty); with A to C the goggles appear as `e3t`.

- Start: `scripts/run_mac.command` (installs Homebrew libusb / ffmpeg / android-platform-tools on request, `pyusb` in `work/venv-mac`, goggles-bridge via `scripts/fetch_upstreams.sh`).
- USB: `goggles_usb` libusb-1.0 path, with Homebrew library lookup and read timeouts recognised on macOS (ETIMEDOUT is 60 there, libusb says "timed out") - before this every timeout looked like an unplug. Launcher: `reach_service_mode_posix` (no Windows driver handling).
- Goggles 2 / Integra: goggles-bridge's ScreenCaptureKit helper, else AVFoundation + ffmpeg, VideoToolbox 20 Mbps (goggles-bridge's tested Mac settings).
- Goggles 3: AVFoundation + `h264_videotoolbox` (AUD added with `h264_metadata`), x264 fallback. VideoToolbox cannot be told 1 reference frame / 4-bit `frame_num`; whether the goggles decode it is **unchecked** - if they show nothing, the sender moves on to x264, which is known to work.
- **Goggles 2 on macOS is confirmed** (the live run above): the launcher, the USB link and the goggles-bridge Virtual Flight path work on a Mac, and the picture shows in the goggles, smoothly. Still checked only offline: the Goggles 3 enable/deploy flow on a Mac, and the x264 sender self-test.
- Also fixed: `eyepiece-pc/selftest.py` (crashed on missing `encoder` / `on_goggles_log`; looked only for `ffprobe.exe`).

## Analog in (experimental) - route 3 of shramko-analog-fpv-link

The Eyepiece sender can take a **5.8 GHz analog receiver / AV-to-USB capture device** instead of the PC
screen: `python eyepiece-pc/eyepiece_pc.py --source analog` (device auto-picked, or `--analog-device 0`
on macOS / `--analog-device "USB Video"` on Windows). The analog 4:3 480p picture is fitted into 1080p
and goes through the **same strict Eyepiece encoder** (1 ref, no B-frames, Annex-B AUD, keyint 30), so a
rooted Goggles 3 shows it exactly like the PC screen.

This is **route 3** ("feed analog into the existing Goggles Link bridge through a small USB receiver") of
[AndriiShramko/shramko-analog-fpv-link](https://github.com/AndriiShramko/shramko-analog-fpv-link). It needs
root on the goggles (temporary, clears on reboot) - unlike the stock-goggles phone app for Goggles 2. The
project's routes 1-2 (the goggles' own radio as an SDR) stay blocked and out of scope: no authorized raw-I/Q
channel, the rate is too high for USB, and the signed-firmware check is not to be bypassed.

- **Checked offline:** the analog ffmpeg command builds with the Eyepiece encoder settings for
  videotoolbox (macOS) and dshow/x264 (Windows); the loopback sender self-test still passes.
- **Not checked yet:** on a Mac with a real receiver, and on real Goggles 3. macOS (avfoundation) is this
  side's part; Windows (dshow) is Andrii's and is written but unrun here.
- **Launcher:** `python shramko_goggles_link.py --analog` (optionally `--analog-device 0`) deploys to a
  rooted Goggles 3 and streams the receiver instead of the screen (no head tracking). Auto-picks the device.
- **Raspberry Pi box (no laptop):** `bash scripts/run_pi.sh` on a Pi 4 - V4L2 receiver input, x264 1080p30
  with the Eyepiece settings, deploy + stream to a rooted Goggles 3. See [docs/PI.md](PI.md). Offline-checked;
  not yet run on a real Pi + receiver + Goggles 3.
- **Next:** try it on a Mac or a Pi with a real receiver and real Goggles 3; measure the delay.

## 1.3.0: Goggles 2 / Integra path (experimental)

- The launcher tells the models apart: the Goggles 3 handshake answer (`id="zv90x"`), and when that gets no answer, a read-only V1 heartbeat + identity exchange (`E3T ZV900` / `ZV901`). The simulator-mode command is not part of the probe.
- Goggles 2 / Integra are **never** put into service mode. The picture goes through their own Virtual Flight mode with goggles-bridge (pinned `b307f4d`): handshake `00/00` → `00/ff` → `0b/1a`, video `0b/53`. If Virtual Flight is not open, the window says to open More > DJI Virtual Flight and keeps waiting.
- goggles-bridge talks to the goggles through our USB link (`orchestrator/bridge_goggles2.py`, `LinkTransport`), so the driver handling of 1.1.0 (new / old DJI driver, libusb-win32, WinUSB bound by the program, DJI Assistant closed) applies here too. goggles-bridge alone accepts only DJI driver 5.0.0.7.
- Encoder: NVIDIA (NVENC) or AMD (AMF) with Graphics Capture or Desktop Duplication, whichever the bundled ffmpeg can test-encode. No Intel / processor fallback on this path, and no head tracking (Virtual Flight sends no pose).
- Checked: `python scripts/simulate_goggles2.py` - model probe for ZV900 / ZV901 / ZV902, Virtual Flight closed then opened, simulator mode acknowledged, video packets sent, READY shown. All PASS.
- **Goggles 2 confirmed on macOS** (2026-11-30, firmware 01.11, identity `E3T ZV900 AC`): the picture shows, smoothly, over the USB link. **Still untested:** Integra, and on Windows the WinUSB / old-driver links and whether the Goggles 3 handshake gets an answer from Goggles 2. goggles-bridge's author reports it live on Goggles 2 firmware 01.11 / 01.12 / 01.14 and Integra 01.09 with DJI driver 5.0.0.7.

## Why 1.2.0 exists

1.1.0 passed every PC state we could think of and still showed its owner one line, `Waiting for the goggles...`, and nothing else - on two computers. The program was right: Windows did not see the goggles at all. It was useless anyway, because it did not say so and did not say why.

The cause was read out of the goggles' own logs (kernel log and boot log of each start, `/blackbox/system/kmsg.log*`, `lk_log_*`), not guessed:

| Time that night | What the goggles did | What the PC saw |
|---|---|---|
| 02:41 | switched on with no cable in (`vbus: 0`); 13 s later their USB-C port went into host role - the mode for a phone | nothing |
| 02:45, 02:52 | cable plugged into a PC; the port stayed in host role | nothing |
| 02:53 - 03:03 | nobody wore them: deep sleep for exactly 10 minutes | nothing |
| 03:03 | woke up by timer, switched themselves off and, having USB power, restarted into charging mode | all USB interfaces, but no answer to any command |
| 03:05 | switched on by the power button with the cable in: port in device role | goggles; 1.1.0 went on to the picture by itself |

Checked afterwards on purpose: with the port forced into host role while the cable to the PC was connected, the goggles did not return to device role by themselves in 75 seconds.

What 1.2.0 does about it:

- After 12 seconds without goggles it says what the PC sees right now (no DJI device at all; a DJI device that is not goggles, by name; a USB device Windows could not identify, which means cable or port; whether these goggles worked on this PC before) and what to do, in the order of likelihood. Then one line every minute. Everything goes to the log too.
- A USB device that appears while it waits and is not the goggles is named at once.
- Goggles that are on USB but silent (switched off, charging) no longer end the program after a while: it explains and keeps waiting.
- It no longer mistakes a DJI drone on another port for the goggles: DJI gives the same USB id (2CA3:0020) to several products, so the device is picked by the name it reports (`Goggles3-...`).
- Right after plugging in it waits for Windows to finish attaching the interfaces before it decides that a driver is missing.
- The version is in the file name, in the file properties, in the window title and in the first line. The file has its own icon.

1.1.0 (same day) fixed three other-PC failures of 1.0, each reproduced first: an open DJI Assistant 2 that keeps the goggles to itself; DJI's renamed USB driver (`libusb0_device.dll` since August 2023); no NVIDIA card. It also removed the need for any DJI software (Windows' own WinUSB driver is bound on the first run, one Windows confirmation).

## Tested 2026-11-29, version 1.2.0

The file that is published: `ShramkoGogglesLink-Setup-1.2.0.exe`. Every row ended with the goggles' own report of frames on their display (the `READY` line is printed only then). PC: Windows 10 22H2, RTX 4090; goggles: DJI Goggles 3, firmware 01.00.1400.

| What | Result |
|---|---|
| Goggles in stock mode (freshly restarted), new DJI driver 5.0.0.7 (`libusb0_device`) | READY in 23 s, 942 frames shown in the next 10 s |
| Goggles taken off USB for 40 s while streaming (their port switched off from inside the goggles) | "connection ended", the explanation after 12 s, picture back by itself 56 s after the port went off |
| Goggles restarted while streaming (as switched off and on with the window open) | picture back by itself in 34 s |
| Program started first, goggles invisible for 60 s (port in host role, as when they are switched on before the cable) | explanation after 12 s, picture as soon as the goggles appeared |
| Encoder forced to the processor (`--encoder=libx264`) | READY, 60 fps, 0 frames dropped by the goggles |
| Picture itself: `scripts/roundtrip_frame.py` sends test frames and reads the decoded picture back from the goggles | NVIDIA (1 slice) and x264 (17 slices) both come back complete and correct |

Tested on 1.1.0 the same day and **not repeated on 1.2.0** (they need administrator rights on the test PC to swap drivers): old DJI driver 4.8.13 (`libusb0_dji`); no DJI driver at all, WinUSB bound by the program; WinUSB already on the interface; DJI Assistant 2 open; `--restore-usb`; a temp folder with non-English letters; the SELinux address search. In 1.2.0 these branches are the same code, with one addition: before deciding that a driver is missing the program now waits about 6 seconds for Windows to finish attaching the goggles (that wait is checked in the simulation, not on hardware).

The messages for states that cannot be produced on a desk are checked with made-up USB pictures: `python scripts/simulate_waiting.py` (nothing on USB, a device Windows cannot identify, a drone instead of goggles, goggles charging and silent, goggles appearing late, no driver, interfaces not attached yet).

## Not tested, said plainly

- The cable was not pulled by hand and the power button was not pressed by hand in the 1.2.0 runs: the goggles were taken off USB, put into host role and restarted from inside (root shell). What a hand does was seen once, by accident, in the night described above.
- Goggles in charging mode (switched off, on USB power) with 1.2.0: the new message is checked only in the simulation. 1.1.0 met this state live and went on when the goggles were switched on; that code path is the same.
- AMD (`h264_amf`) and Intel (`h264_qsv`) encoders: built in, never run on real AMD or Intel hardware. If one fails to start or the goggles show nothing with it, the program moves on to the next encoder by itself.
- A second physical PC. The other-PC states were produced on one machine by installing and removing the real driver packages.
- Other goggles firmware than 01.00.1400. For unknown firmware the SELinux address is searched for; the search finds the right address on 01.00.1400.
- Windows 11 and Windows 10 older than 2004.

## What changes on the PC and on the goggles

PC: nothing is installed. On a PC where the goggles' control interface has no driver, Windows' in-box WinUSB driver is assigned to that one interface. `ShramkoGogglesLink-Setup-1.2.0.exe --restore-usb` undoes it; installing DJI Assistant 2 later also takes the interface back.

Goggles: service mode (ADB, root) and SELinux permissive last until the goggles are switched off. The receiver files are copied to `/vendor/natartos/` (the `/system` partition is never written); they stay there after a reboot but are only started by this program.

## Not yet

1. Integra / Goggles 2 path: run on real goggles (built in 1.3.0, see above).
2. Latency measured end to end (not measured; do not quote a number).
3. macOS, Linux.
4. Code signing of the installer (Windows SmartScreen shows "unknown publisher": More info, Run anyway).

## Build

- Goggles side: `bash goggles-mods/build.sh` (unmodified natartos PR #5 sources, pinned in `scripts/fetch_upstreams.ps1`).
- Installer: `powershell -ExecutionPolicy Bypass -File scripts\build_onefile.ps1` (PyInstaller, spec in `packaging/`). The version is written once, as `__version__` in `shramko_goggles_link.py`; the build puts it into the file name and the file properties.
- Icon: `python packaging/icon/make_icon.py` draws `packaging/icon/shramko-goggles-link.ico` (16 to 256 px) and the 1024 px PNG.
- From source: `python shramko_goggles_link.py`.
