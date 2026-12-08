"""Shramko Goggles Link - one launcher: plug in the goggles, see your monitor.

Run it and it does the rest, whatever the PC looks like:

  1. waits for DJI Goggles 3, Goggles 2 or Goggles Integra on USB (no need to start it in any
     particular order);
  2. reaches the goggles through whichever USB driver the PC already has - DJI Assistant 2
     old or new - and on a PC with no DJI software at all it binds Windows' own WinUSB
     driver by itself (one Windows confirmation, first run only);
  3. closes DJI Assistant 2 if it is open, because it keeps the goggles to itself;
  4. Goggles 3: turns on the goggles' service mode (temporary, gone after a power cycle),
     installs the receiver and starts streaming the desktop;
     Goggles 2 / Integra: nothing is changed on the goggles - they take the picture in their own
     Virtual Flight mode (More > DJI Virtual Flight), through goggles-bridge;
  5. picks an encoder that works on this PC (NVIDIA, AMD, Intel or the processor) and only
     says "ready" once the goggles report frames on their display;
  6. keeps a log of every run in %LOCALAPPDATA%\\ShramkoGogglesLink\\logs
     (macOS: ~/Library/Logs/ShramkoGogglesLink).

macOS (experimental): the same paths without the Windows driver handling - libusb-1.0 from Homebrew
talks to the goggles, AVFoundation / ScreenCaptureKit grab the screen, VideoToolbox encodes.
Start it with scripts/run_mac.command.

    python shramko_goggles_link.py            # the normal run
    python shramko_goggles_link.py --selfcheck

AGPL-3.0-or-later.
"""
import os
import platform
import subprocess
import sys
import time
from pathlib import Path

__version__ = '1.3.0'

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE / 'orchestrator'))
sys.path.insert(0, str(HERE / 'eyepiece-pc'))

ISSUES = 'https://github.com/AndriiShramko/shramko-goggles-link/issues'
PAGE = 'https://drony-bydgoszcz.flyreelstudio.eu/en/dji-goggles/'
DJI_ASSISTANT = 'https://www.dji.com/downloads/softwares/dji-assistant-2-consumer-drones-series'


# ---------------------------------------------------------------------------------------------
# Log: everything the window shows also goes to a file, so a failed run can be read afterwards
# ---------------------------------------------------------------------------------------------

class Tee:
    def __init__(self, stream, fh):
        self.stream, self.fh = stream, fh

    def write(self, s):
        try:
            self.stream.write(s)
        except Exception:  # noqa: BLE001
            pass
        try:
            self.fh.write(s)
            self.fh.flush()
        except Exception:  # noqa: BLE001
            pass
        return len(s)

    def flush(self):
        try:
            self.stream.flush()
        except Exception:  # noqa: BLE001
            pass

    def reconfigure(self, **_kw):
        pass

    def isatty(self):
        return False


LOG = {'path': None, 'fh': None, 'console': None}


def start_log():
    if sys.platform == 'darwin':
        base = Path.home() / 'Library' / 'Logs' / 'ShramkoGogglesLink'
    else:
        base = Path(os.environ.get('LOCALAPPDATA') or Path.home()) / 'ShramkoGogglesLink' / 'logs'
    try:
        base.mkdir(parents=True, exist_ok=True)
        old = sorted(base.glob('run-*.log'))
        for f in old[:-19]:
            f.unlink(missing_ok=True)
        path = base / time.strftime('run-%Y%m%d-%H%M%S.log')
        fh = open(path, 'w', encoding='utf-8', errors='replace')
    except OSError:
        return
    for s in (sys.stdout, sys.stderr):
        try:
            s.reconfigure(encoding='utf-8', errors='replace', line_buffering=True)
        except Exception:  # noqa: BLE001
            pass
    LOG.update(path=path, fh=fh, console=sys.stdout)
    sys.stdout = Tee(sys.stdout, fh)
    sys.stderr = Tee(sys.stderr, fh)


def log_only(text):
    """Details for the log file that would only be noise in the window."""
    if LOG['fh']:
        try:
            LOG['fh'].write(text.rstrip('\n') + '\n')
            LOG['fh'].flush()
        except Exception:  # noqa: BLE001
            pass


def console_status(line):
    """A status line that overwrites itself in the window (and is not written to the log)."""
    out = LOG['console'] or sys.stdout
    try:
        out.write('\r' + line[:118].ljust(118))
        out.flush()
    except Exception:  # noqa: BLE001
        pass


def say(text=''):
    print(text, flush=True)


# ---------------------------------------------------------------------------------------------

def selfcheck():
    """Print one PASS/FAIL line per prerequisite. Return 0 if all pass else 1."""
    ok = True
    import eyepiece_pc
    import deploy_goggles3 as deploy
    import goggles_usb
    try:
        ff = eyepiece_pc.find_ffmpeg()
        enc = subprocess.run([ff, '-hide_banner', '-encoders'], capture_output=True, text=True).stdout or ''
        have = [e for e in eyepiece_pc.ENCODERS if e in enc]
        if 'libx264' in have:
            print('PASS  ffmpeg: %s (encoders: %s)' % (ff, ', '.join(have)))
        else:
            ok = False
            print('FAIL  ffmpeg: %s has no software encoder (found: %s)' % (ff, ', '.join(have)))
    except BaseException as e:  # noqa: BLE001
        ok = False
        print('FAIL  ffmpeg: %s' % e)
    try:
        adb = deploy.find_adb()
        r = subprocess.run([adb, 'version'], capture_output=True, text=True, env=deploy.ADB_ENV)
        print('PASS  adb: %s (%s)' % (adb, (r.stdout or '').splitlines()[0].strip()))
    except BaseException as e:  # noqa: BLE001
        ok = False
        print('FAIL  adb: %s' % e)
    try:
        mods = [m for m in deploy.MODS + ['natartos_loader.so', 'eyepiece_bridge', 'inject.sh']
                if not (deploy.DIST / m).is_file()]
        if mods:
            ok = False
            print('FAIL  receiver files missing: %s' % ', '.join(mods))
        else:
            print('PASS  receiver files for the goggles: %s' % deploy.DIST)
    except BaseException as e:  # noqa: BLE001
        ok = False
        print('FAIL  receiver files: %s' % e)
    try:
        import bridge_goggles2 as bridge
        _c, eng, _s, _u = bridge.load()
        import goggles_bridge
        print('PASS  goggles-bridge %s (Goggles 2 / Integra path): %s'
              % (goggles_bridge.__version__, os.path.dirname(goggles_bridge.__file__)))
    except BaseException as e:  # noqa: BLE001
        ok = False
        print('FAIL  goggles-bridge (Goggles 2 / Integra path): %s' % e)
    if os.name == 'nt':
        import winpnp
        nodes = winpnp.list_goggles()
        m = winpnp.mode(nodes)
        if m == 'absent':
            print('INFO  goggles: not connected right now (connect them and run the program)')
        else:
            print('PASS  goggles on USB, mode: %s' % m)
            print(winpnp.describe(nodes))
            try:
                g = goggles_usb.Goggles.open()
                print('PASS  USB link: %s' % g.driver)
            except goggles_usb.NoDriver as e:
                print('INFO  USB link: %s - the program sets it up on the first run' % e)
            except BaseException as e:  # noqa: BLE001
                print('INFO  USB link: %s' % e)
        print('INFO  DJI USB libraries on this PC: %s' % (', '.join(goggles_usb.libusb0_dlls()) or 'none (not needed)'))
    print('selfcheck: %s' % ('PASS' if ok else 'FAIL'))
    return 0 if ok else 1


def bind_winusb_elevated(argv):
    """Entry point of the elevated copy: `--bind-winusb <instance id> <model> <result file>`."""
    inst, model, result = argv[0], argv[1], argv[2]
    lines = []
    code = 0
    try:
        import winpnp
        winpnp.bind_winusb(inst, model=model, log=lines.append)
        lines.append('OK')
    except BaseException as e:  # noqa: BLE001
        code = 1
        lines.append('ERROR: %s' % e)
    try:
        with open(result, 'w', encoding='utf-8') as f:
            f.write('\n'.join(lines))
    except OSError:
        pass
    return code


def setup_winusb(instance_id, model, why):
    """Bind Windows' own WinUSB driver to one interface of the goggles (asks for administrator rights)."""
    import tempfile
    import winpnp
    say()
    say('First run on this PC: the goggles need a one-time USB setup in Windows (no DJI software required).')
    say('Windows will now ask "Do you want to allow this app to make changes?" - choose Yes.')
    log_only('driver setup for %s (%s): %s' % (instance_id, model, why))
    result = os.path.join(tempfile.gettempdir(), 'shramko-goggles-driver-%d.txt' % os.getpid())
    try:
        os.remove(result)
    except OSError:
        pass
    args = ['--bind-winusb', instance_id, model, result]
    if winpnp.is_admin():
        code = bind_winusb_elevated(args[1:])
    else:
        code = winpnp.run_elevated(args)
    text = ''
    try:
        text = open(result, encoding='utf-8').read()
        os.remove(result)
    except OSError:
        pass
    log_only('driver setup: exit=%r\n%s' % (code, text))
    if code == 0 and 'OK' in text:
        say('Driver is set up.')
        time.sleep(2)
        return True
    if code is None:
        say('The Windows confirmation was declined, so the driver was not set up.')
    else:
        say('Driver setup did not work: %s' % (text.strip().splitlines() or ['no details'])[-1])
    return False


def restore_usb():
    """Undo setup_winusb: give the goggles' control interface back to Windows' normal driver choice.

    Needed only when DJI Assistant 2 is installed AFTER this program set up WinUSB and then does not
    see the goggles: with the node removed, Windows picks DJI's own driver on the next scan.
    """
    import winpnp
    nodes = [n for n in winpnp.list_goggles() if n['mi'] in (3, 4, 5, 6, 7) and (n['service'] or '').upper() == 'WINUSB']
    if not nodes:
        say('Nothing to undo: the goggles are not connected in their normal mode, or their USB interface is\n'
            'not on the WinUSB driver. Switch the goggles off and on, connect them and run this again.')
        return 0
    if not winpnp.is_admin():
        say('Windows will ask "Do you want to allow this app to make changes?" - choose Yes.')
        code = winpnp.run_elevated(['--restore-usb'])
        say('Done. DJI Assistant 2 can use the goggles again.' if code == 0 else
            'Not changed (the Windows confirmation was declined or the step failed).')
        return 0 if code == 0 else 1
    for n in nodes:
        subprocess.run(['pnputil', '/remove-device', n['id']], capture_output=True)
    time.sleep(1.5)
    subprocess.run(['pnputil', '/scan-devices'], capture_output=True)
    time.sleep(4)
    left = [n for n in winpnp.list_goggles() if n['mi'] == 4 and (n['service'] or '').upper() == 'WINUSB']
    return 1 if left else 0


class Fatal(Exception):
    """A problem the person has to act on; the message says what to do."""


HINT_AFTER_S = 12          # no goggles for this long: say what the PC sees and what to do
REMIND_EVERY_S = 60        # then one line every minute, so the window never looks dead
SILENT_HINT_S = 25         # on USB but not answering for this long: most likely switched off, charging

POWER_ON = 'press the power button once, then press it again and hold for 2 seconds'


def _ago(seconds):
    return '%d min' % (seconds // 60) if seconds >= 60 else '%d s' % seconds


class AbsentWait:
    """The goggles are not on USB. Keep the person informed instead of showing one line forever.

    Found out the hard way (2026-11-29): goggles that sleep, that are switched off, or that were
    switched on before the cable went in are completely silent on USB - Windows shows nothing at
    all, so the only thing a program can do is say so and say what to do.
    """

    def __init__(self, winpnp, first=True):
        self.winpnp = winpnp
        self.t0 = time.monotonic()
        self.hinted = False
        self.last_line = self.t0
        self.last_scan = 0.0
        self.baseline = {}
        self.told = {}
        try:
            self.baseline = winpnp.usb_devices()
        except Exception as e:  # noqa: BLE001
            log_only('USB list failed: %r' % e)
        say('Waiting for the goggles: switch DJI Goggles 3, Goggles 2 or Goggles Integra on and connect '
            'them to this PC with the USB-C cable...' if first else
            'Waiting for the goggles to appear on USB again...')
        log_only('USB devices at this moment: %s'
                 % ('; '.join(winpnp.usb_label(n) for n in self.baseline.values()) or 'none'))

    def _new_devices(self, nodes):
        """Say once about every USB device that appeared while waiting and is not the goggles."""
        devs = self.winpnp.usb_devices(nodes)
        for key in [k for k in self.told if k not in devs]:
            del self.told[key]                      # unplugged: a new attempt is reported again
        for key, n in devs.items():
            if key in self.baseline or key in self.told:
                continue
            self.told[key] = n
            if self.winpnp.usb_failed(n):
                say('Windows noticed a device on a USB port just now but could not identify it ("%s").\n'
                    '  That is what a charge-only or damaged cable, a loose plug or a weak port looks like.\n'
                    '  Use the USB-C cable from the goggles\' box and a port on the PC itself.' % n['name'])
            elif n['vid'] == 0x2CA3:
                say('A DJI device appeared on USB, but it is not the goggles: %s.\n'
                    '  This program works with DJI Goggles 3, Goggles 2 and Goggles Integra.'
                    % self.winpnp.usb_label(n))
            else:
                say('A USB device appeared, but it is not the goggles: %s.' % self.winpnp.usb_label(n))
        for key in [k for k in self.baseline if k not in devs]:
            del self.baseline[key]                  # was there at the start, gone now: report if it returns

    def _sees(self, nodes):
        """Lines describing what this PC sees on USB right now."""
        w = self.winpnp
        devs = w.usb_devices(nodes)
        lines = []
        dji = w.other_dji(nodes)
        if dji:
            lines.append('a DJI device that is not the goggles: %s' % ', '.join(w.usb_label(n) for n in dji))
        else:
            lines.append('no DJI device on any USB port')
        failed = [n for n in devs.values() if w.usb_failed(n)]
        if failed:
            lines.append('%d USB device(s) that Windows could not identify - a cable or port problem'
                         % len(failed))
        try:
            known = w.known_goggles()
        except Exception:  # noqa: BLE001
            known = []
        if known:
            lines.append('%s worked on this PC before, so the drivers are fine' % ' and '.join(known))
        else:
            lines.append('this PC has never seen DJI goggles on USB yet')
        return lines

    def tick(self):
        now = time.monotonic()
        if now - self.last_scan < 2.0:
            return
        self.last_scan = now
        try:
            nodes = self.winpnp.usb_nodes()
            self._new_devices(nodes)
            waited = now - self.t0
            if not self.hinted and waited >= HINT_AFTER_S:
                self.hinted = True
                self.last_line = now
                say()
                say('No goggles on USB after %d seconds. This PC sees right now:' % waited)
                for line in self._sees(nodes):
                    say('  - ' + line)
                say('What to do - leave the cable connected and put the goggles on:')
                say('  1. Their screen stays dark: they are switched off (goggles that nobody wears fall asleep\n'
                    '     and switch off after 10 minutes). Switch them on:\n'
                    '     %s.' % POWER_ON)
                say('  2. Their screen is lit, but this window still waits: switch the goggles off and on again\n'
                    '     with the cable connected. Goggles that were switched on before the cable went in keep\n'
                    '     their USB port in "phone" mode, and a PC does not see them at all.')
                say('  3. Still nothing: the cable or the port. Use the USB-C cable from the goggles\' box (a\n'
                    '     charge-only cable gives power and nothing else) and a port on the PC itself, not a hub.')
                say('This window keeps waiting and goes on by itself as soon as the goggles appear.')
                say()
            elif self.hinted and now - self.last_line >= REMIND_EVERY_S:
                self.last_line = now
                say('Still waiting for the goggles (%s). This PC sees %s.' % (_ago(waited), self._sees(nodes)[0]))
        except Exception as e:  # noqa: BLE001 - explaining must never stop the waiting
            log_only('wait hint failed: %r' % e)


BRIDGE_PROBE_EVERY_S = 10  # how often silent goggles are asked over V1 whether they are Goggles 2 / Integra


def _bridge_target(model, firmware):
    say('%s, firmware %s - nothing will be changed on the goggles: they take the picture in their own\n'
        '  Virtual Flight mode.' % (model, firmware or 'unknown'))
    return {'path': 'bridge', 'model': model, 'firmware': firmware}


def _probe_bridge(g):
    """Ask silent goggles over V1 (read-only) whether they are Goggles 2 / Integra. Target or None."""
    import bridge_goggles2 as bridge
    import goggles_usb
    try:
        identity = bridge.probe_identity(g, log=log_only)
    except bridge.BridgeMissing as e:
        log_only('V1 probe skipped: %s' % e)
        return None
    except goggles_usb.UsbBusy as e:
        log_only('V1 probe: link busy: %s' % e)
        return None
    except Exception as e:  # noqa: BLE001 - the probe must never stop the waiting
        log_only('V1 probe failed: %r' % e)
        return None
    log_only('V1 identity: %r' % identity)
    model = bridge.model_for(identity)
    return _bridge_target(model, None) if model else None


def reach_service_mode(adb, first=True):
    """Bring the goggles into service (ADB) mode whatever state the PC and goggles are in.

    Returns None when Goggles 3 are in service mode, or {'path': 'bridge', 'model', 'firmware'} for
    Goggles 2 / Integra, which are never put into service mode (they use Virtual Flight instead).
    """
    if sys.platform != 'win32':
        return reach_service_mode_posix(adb, first)
    import bridge_goggles2 as bridge
    import goggles_usb
    import winpnp
    wait = None
    last_probe = 0.0
    seen = False               # the goggles were on USB at least once during this call
    absent_since = None
    busy_rounds = 0
    silent_since = None
    silent_line = 0.0
    driver_tries = 0
    unsettled = 0
    odd_said = False
    adb_since = None
    adb_bound = False
    while True:
        if adb.find_goggles():
            if wait is not None:
                say('The goggles are back on USB.')
            return
        nodes = winpnp.list_goggles()
        m = winpnp.mode(nodes)
        if m == 'absent':
            now = time.monotonic()
            if absent_since is None:
                absent_since = now
            # The goggles leave USB for a few seconds on their own when they change mode; only a
            # longer absence (or never having seen them) is worth a line in the window.
            if wait is None and (not seen or now - absent_since > 5):
                wait = AbsentWait(winpnp, first and not seen)
            if wait is not None:
                wait.tick()
            adb_since = silent_since = None
            unsettled = 0
            time.sleep(1.0)
            continue
        absent_since = None
        seen = True
        if wait is not None:
            say('Goggles found on USB (%s).' % (winpnp.goggles_name(nodes) or 'DJI device 2CA3:0020'))
            wait = None
            time.sleep(2.0)            # let Windows finish attaching the interfaces
            continue
        if m == 'adb':
            if adb_since is None:
                adb_since = time.monotonic()
                say('Service mode is on. Waiting for Windows to attach it (the first time can take a minute)...')
            waited = time.monotonic() - adb_since
            node = next((n for n in nodes if n['mi'] == 2), None)
            if node and waited > 20 and not adb_bound and (node['problem'] or not node['service']):
                adb_bound = True       # older Windows without the in-box ADB entry: bind WinUSB ourselves
                log_only('ADB interface has no driver:\n' + winpnp.describe(nodes))
                setup_winusb(node['id'], 'ADB Device', 'service-mode interface')
                adb.kill_server()
            elif waited > 45 and int(waited) % 30 == 0:
                adb.kill_server()      # a stale adb server sometimes misses a new device
            if waited > 150:
                log_only(winpnp.describe(nodes))
                raise Fatal('The goggles are in service mode but Windows did not attach them.\n'
                            '  Unplug the USB cable, plug it in again and run this program again.')
            time.sleep(1.0)
            continue
        # stock mode: send the enable command over the control interface
        adb_since = None
        try:
            g = goggles_usb.Goggles.open()
        except goggles_usb.NotConnected:
            continue
        except goggles_usb.NoDriver as e:
            # Right after plugging in, Windows is still attaching the interfaces and installing its
            # own drivers (on a PC that sees the goggles for the first time this takes a while).
            # Acting on a half-built device list would ask for a driver setup nobody needs.
            unsettled += 1
            if unsettled <= (20 if e.instance_id is None else 4):
                if unsettled == 6:
                    say('Windows is still setting up the goggles\' USB connection. Waiting...')
                time.sleep(1.5)
                continue
            log_only('no usable driver: %s\n%s' % (e, winpnp.describe(nodes)))
            if e.instance_id is None:
                # on USB for half a minute, but the control interface never showed up
                if not odd_said:
                    odd_said = True
                    say('Windows shows the goggles on USB, but without the interface this program talks to.\n'
                        '  Pull the USB-C cable out, wait 5 seconds and plug it in again.\n'
                        '  This window continues by itself.')
                time.sleep(3.0)
                continue
            driver_tries += 1
            if driver_tries <= 2 and setup_winusb(e.instance_id, 'WinUsb Device', str(e)):
                unsettled = 0
                continue
            raise Fatal('Windows has no working USB driver for the goggles and it could not be set up.\n'
                        '  Either run this program again and choose Yes in the Windows confirmation,\n'
                        '  or install DJI Assistant 2 (Consumer Drones Series) and run this program again:\n'
                        '  %s' % DJI_ASSISTANT)
        unsettled = 0
        if g.adb_mode:
            time.sleep(1.0)
            continue
        log_only('USB link: %s; interfaces: %s' % (g.driver, '; '.join(g.iface_summary)))
        try:
            info = g.detect()
        except goggles_usb.UsbBusy as e:
            busy_rounds += 1
            log_only('USB link busy: %s' % e)
            procs = winpnp.dji_assistant_processes()
            if procs and busy_rounds <= 3:
                say('DJI Assistant 2 is open and keeps the goggles to itself. Closing it...')
                closed, left = winpnp.close_dji_assistant()
                log_only('closed %d DJI Assistant process(es), %d left' % (closed, left))
                time.sleep(2.0)
                continue
            if busy_rounds == 1 or busy_rounds % 10 == 0:
                say('Another program is using the goggles over USB. Close DJI Assistant 2 and any other DJI '
                    'program - this window continues by itself.')
            if busy_rounds > 150:
                raise Fatal('Another program keeps the goggles busy. Close DJI Assistant 2, or restart the PC, '
                            'and run this program again.')
            time.sleep(2.0)
            continue
        if not info.get('handshake_ok'):
            # Goggles 2 / Integra may not answer the Goggles 3 handshake: ask them over V1 (read-only).
            model = bridge.model_for(info.get('device_id'))
            if model:
                return _bridge_target(model, info.get('firmware'))
            now = time.monotonic()
            if now - last_probe >= BRIDGE_PROBE_EVERY_S:
                last_probe = now
                target = _probe_bridge(g)
                if target:
                    return target
            # On USB but silent. Seen live: goggles that are switched off while the cable is in sit in
            # a charging mode that still shows all the USB interfaces - and answers nothing.
            now = time.monotonic()
            if silent_since is None:
                silent_since = now
                silent_line = 0.0
                say('The goggles are connected but not answering yet (they may still be starting up). Waiting...')
            quiet = now - silent_since
            if quiet >= SILENT_HINT_S and not silent_line:
                silent_line = now
                say()
                say('The goggles are on USB but have been silent for %d seconds.' % quiet)
                say('  Most likely they are switched off and only charging: goggles that were left alone fall\n'
                    '  asleep and switch off after 10 minutes, and off-but-charging still looks connected.\n'
                    '  Switch them on: %s.\n'
                    '  If they are on and show their normal view, switch them off and on again.' % POWER_ON)
                log_only(winpnp.describe(nodes))
                say('This window keeps waiting and goes on by itself.')
                say()
            elif silent_line and now - silent_line >= REMIND_EVERY_S:
                silent_line = now
                say('Still no answer from the goggles (%s). Switch them on:\n  %s.' % (_ago(quiet), POWER_ON))
            time.sleep(2.0)
            continue
        silent_since = None
        if bridge.model_for(info.get('device_id')):
            # Goggles 2 / Integra: never service mode - the picture goes through Virtual Flight
            return _bridge_target(bridge.model_for(info.get('device_id')), info.get('firmware'))
        model = info.get('model') or ('DJI goggles (%s)' % info.get('device_id'))
        say('%s, firmware %s - turning on service mode (temporary, until the goggles are switched off)...'
            % (model, info.get('firmware')))
        if 'Goggles 3' not in model:
            say('Note: this version is tested on DJI Goggles 3. Trying anyway.')
        try:
            ok = g.enable(log=lambda s: log_only('    ' + s))
        except goggles_usb.UsbBusy:
            continue
        if not ok:
            raise Fatal('The goggles refused the service-mode command (firmware %s).\n'
                        '  Tell us the firmware version: %s' % (info.get('firmware'), ISSUES))
        time.sleep(2.0)


MAC_CABLE = ('On a Mac use a USB-A to USB-C cable (with a USB-C to USB-A adapter if the Mac has only USB-C):\n'
             '  over a USB-C to USB-C cable the goggles act as the USB host and the Mac cannot see them.')


def reach_service_mode_posix(adb, first=True):
    """macOS / Linux version of reach_service_mode: libusb-1.0, no Windows drivers to set up."""
    import bridge_goggles2 as bridge
    import goggles_usb
    waiting = None
    dji_said = None
    last_probe = 0.0
    silent_since = None
    silent_line = 0.0
    adb_since = None
    busy_rounds = 0
    while True:
        if adb.find_goggles():
            if waiting is not None:
                say('The goggles are back on USB.')
            return None
        try:
            g = goggles_usb.Goggles.open()
        except goggles_usb.NotConnected as e:
            now = time.monotonic()
            if 'DJI device on USB' in str(e) and str(e) != dji_said:
                dji_said = str(e)
                say('%s.\n  If only the SD card shows up: switch the goggles off and on, wait until they have\n'
                    '  started, then plug the cable in. Goggles 2 / Integra: open More > DJI Virtual Flight.' % e)
            if waiting is None:
                waiting = now
                say('Waiting for the goggles: switch DJI Goggles 3, Goggles 2 or Goggles Integra on and connect '
                    'them to this computer...' if first else 'Waiting for the goggles on USB...')
                if sys.platform == 'darwin':
                    say('  ' + MAC_CABLE)
            elif now - waiting > 60 and int(now - waiting) % 60 == 0:
                say('Still no goggles on USB (%s). %s' % (_ago(now - waiting),
                                                         MAC_CABLE if sys.platform == 'darwin' else ''))
            adb_since = silent_since = None
            time.sleep(1.0)
            continue
        except goggles_usb.NoDriver as e:
            raise Fatal(str(e))
        except goggles_usb.UsbBusy as e:
            raise Fatal('%s\n  Close DJI Assistant 2 and other DJI programs and run this program again.' % e)
        if waiting is not None:
            say('Goggles found on USB.')
            waiting = None
            time.sleep(1.5)
            continue
        if g.adb_mode:
            if adb_since is None:
                adb_since = time.monotonic()
                say('Service mode is on. Waiting for adb to see the goggles...')
            waited = time.monotonic() - adb_since
            if waited > 20 and int(waited) % 20 == 0:
                adb.kill_server()      # a stale adb server sometimes misses a new device
            if waited > 120:
                raise Fatal('The goggles are in service mode but adb does not see them.\n'
                            '  Unplug the USB cable, plug it in again and run this program again.')
            time.sleep(1.0)
            continue
        adb_since = None
        log_only('USB link: %s; interfaces: %s' % (g.driver, '; '.join(g.iface_summary)))
        try:
            info = g.detect()
        except goggles_usb.UsbBusy as e:
            busy_rounds += 1
            log_only('USB link busy: %s' % e)
            if busy_rounds == 1 or busy_rounds % 10 == 0:
                say('Another program is using the goggles over USB. Close DJI Assistant 2 and any other DJI '
                    'program - this window continues by itself.')
            time.sleep(2.0)
            continue
        model = bridge.model_for(info.get('device_id'))
        if model:
            return _bridge_target(model, info.get('firmware'))
        if not info.get('handshake_ok'):
            now = time.monotonic()
            if now - last_probe >= BRIDGE_PROBE_EVERY_S:
                last_probe = now
                target = _probe_bridge(g)
                if target:
                    return target
            if silent_since is None:
                silent_since = now
                say('The goggles are connected but not answering yet (they may still be starting up). Waiting...')
            if now - silent_since >= SILENT_HINT_S and (not silent_line or now - silent_line >= REMIND_EVERY_S):
                silent_line = now
                say('The goggles are on USB but silent (%s). Switch them on: %s.\n'
                    '  Goggles 2 / Integra: open More > DJI Virtual Flight.' % (_ago(now - silent_since), POWER_ON))
            time.sleep(2.0)
            continue
        silent_since = None
        model = info.get('model') or ('DJI goggles (%s)' % info.get('device_id'))
        say('%s, firmware %s - turning on service mode (temporary, until the goggles are switched off)...'
            % (model, info.get('firmware')))
        if 'Goggles 3' not in model:
            say('Note: this version is tested on DJI Goggles 3. Trying anyway.')
        try:
            ok = g.enable(log=lambda s: log_only('    ' + s))
        except goggles_usb.UsbBusy:
            continue
        if not ok:
            raise Fatal('The goggles refused the service-mode command (firmware %s).\n'
                        '  Tell us the firmware version: %s' % (info.get('firmware'), ISSUES))
        time.sleep(2.0)


def environment_report():
    lines = ['Shramko Goggles Link %s%s' % (__version__, ' (single file)' if getattr(sys, 'frozen', False) else ''),
             'System: %s' % platform.platform(),
             'Processor: %s (%s logical cores)' % (platform.processor(), os.cpu_count())]
    if os.name == 'nt':
        try:
            import goggles_usb
            import winpnp
            lines.append('Graphics: %s' % '; '.join(winpnp.display_adapters()))
            lines.append('DJI USB libraries: %s' % (', '.join(goggles_usb.libusb0_dlls()) or 'none'))
            lines.append('DJI Assistant running: %s'
                         % (', '.join(n for _p, n, _x in winpnp.dji_assistant_processes()) or 'no'))
            everything = winpnp.usb_nodes()
            nodes = winpnp.list_goggles(everything)
            lines.append('Goggles on USB: %s %s\n%s' % (winpnp.mode(nodes), winpnp.goggles_name(nodes),
                                                        winpnp.describe(nodes)))
            lines.append('Other DJI devices on USB: %s'
                         % (', '.join(winpnp.usb_label(n) for n in winpnp.other_dji(everything)) or 'none'))
            lines.append('Goggles seen on this PC before: %s' % (', '.join(winpnp.known_goggles()) or 'none'))
        except Exception as e:  # noqa: BLE001
            lines.append('environment probe failed: %r' % e)
    return '\n'.join(lines)


def main():
    argv = sys.argv[1:]
    if argv[:1] == ['--bind-winusb']:
        raise SystemExit(bind_winusb_elevated(argv[1:]))
    start_log()
    if '--restore-usb' in argv:
        raise SystemExit(restore_usb())
    if '--selfcheck' in argv:
        raise SystemExit(selfcheck())
    if '--version' in argv:
        say(__version__)
        return

    import deploy_goggles3 as deploy
    import eyepiece_pc

    say('== Shramko Goggles Link %s ==' % __version__)
    if os.name == 'nt':
        try:
            import ctypes
            ctypes.windll.kernel32.SetConsoleTitleW('Shramko Goggles Link %s' % __version__)
        except Exception:  # noqa: BLE001
            pass
    log_only(environment_report())
    adb = deploy.Adb(deploy.find_adb())
    # --analog: feed a 5.8 GHz analog receiver / AV-to-USB capture device instead of the PC screen
    # (route 3 of shramko-analog-fpv-link). No head tracking for a plain video feed.
    analog = '--analog' in argv or '--source' in argv and 'analog' in argv
    if analog:
        stream_args = ['--source', 'analog', '--keyframe-seconds', '1', '--quiet']
        dev = next((argv[i + 1] for i, a in enumerate(argv)
                    if a == '--analog-device' and i + 1 < len(argv)), None)
        if dev:
            stream_args += ['--analog-device', dev]
    else:
        stream_args = ['--source', 'desktop', '--keyframe-seconds', '1', '--headtrack', '--quiet']
    stream_args += [a for a in argv if a.startswith('--encoder') or a.startswith('--capture')
                    or a.startswith('--fps') or a.startswith('--frames')]
    args = eyepiece_pc.parse_args(stream_args)
    state = {'n': 0}

    def on_stats(line):
        state['n'] += 1
        console_status(line)
        if state['n'] % 10 == 1:
            log_only(line)

    def on_picture(capture, encoder, fps, stats):
        say()
        what = 'your analog video' if args.source == 'analog' else 'your screen'
        say('READY: the goggles are showing %s (%d frames on their display so far).' % (what, stats['shown']))
        say('Put the goggles on. Leave this window open; close it or press Ctrl+C to stop.')
        say()
        log_only('picture confirmed: %s + %s at %d fps' % (capture, encoder, fps))

    args.on_stats = on_stats
    args.on_picture = on_picture
    args.on_goggles_log = lambda line: log_only('[goggles] ' + line)

    rounds = 0
    while True:
        rounds += 1
        target = reach_service_mode(adb, first=(rounds == 1))
        if target:
            run_bridge(target, argv)
            return
        say('Service mode is on. Installing the receiver in the goggles...')
        try:
            deploy.deploy(adb, log=log_only)
        except (RuntimeError, SystemExit) as e:
            if not adb.find_goggles() and rounds < 5:
                say('The goggles went away during setup. Starting over...')
                time.sleep(2)
                continue
            raise Fatal('Setting up the receiver in the goggles failed: %s\n'
                        '  Switch the goggles off and on, connect them again and run this program again.\n'
                        '  If it repeats, send us the report file named below - it has the firmware version.' % e)
        say('Receiver is running. Starting the picture...')
        try:
            eyepiece_pc.run(args, log=say)
            return
        except eyepiece_pc.GogglesLost as e:
            say()
            say('The connection to the goggles ended (%s).' % e)
            if '--once' in argv:
                return
            say('Leave this window open: the picture comes back by itself when the goggles are there again.')
            time.sleep(3)
        except eyepiece_pc.StreamError as e:
            if sys.platform == 'darwin':
                raise Fatal('%s\n  The screen could not be captured. Allow screen recording for this terminal in\n'
                            '  System Settings > Privacy & Security > Screen Recording, then run this program '
                            'again.' % e)
            raise Fatal('%s\n  This PC could not encode the screen. Update the graphics driver and run this '
                        'program again.' % e)


def run_bridge(target, argv):
    """Path A: Goggles 2 / Integra in Virtual Flight mode (goggles-bridge), until Ctrl+C."""
    import bridge_goggles2 as bridge
    import eyepiece_pc

    def opt(name):
        for a in argv:
            if a.startswith(name + '='):
                return a.split('=', 1)[1]
        if name in argv and argv.index(name) + 1 < len(argv):
            return argv[argv.index(name) + 1]
        return None

    fps = opt('--fps')
    log_dir = Path(LOG['path']).parent if LOG['path'] else Path(os.environ.get('TEMP', '.'))
    try:
        ffmpeg = eyepiece_pc.find_ffmpeg()
    except SystemExit:
        if sys.platform != 'darwin':
            raise
        ffmpeg = None                  # ScreenCaptureKit needs no ffmpeg
    try:
        bridge.run(target['model'], ffmpeg, log_dir, say, console_status, log_only,
                   want_encoder=opt('--encoder'), want_capture=opt('--capture'),
                   fps=int(fps) if fps else 100)
    except (bridge.BridgeMissing, bridge.NoPipeline) as e:
        raise Fatal(str(e))


def _owns_console():
    """True when this program got its own console window (double-click), not a terminal."""
    if os.name != 'nt':
        return False
    try:
        import ctypes
        buf = (ctypes.c_uint * 8)()
        n = ctypes.windll.kernel32.GetConsoleProcessList(buf, 8)
        # a frozen onefile build runs as bootloader + child, both on the console
        return 0 < n <= (2 if getattr(sys, 'frozen', False) else 1)
    except Exception:  # noqa: BLE001
        return False


def _stop_bundled_adb():
    """Stop the adb server that runs from this build's own temp folder, if any.

    Left running, it keeps that folder (bundled ffmpeg, adb: ~150 MB) from being removed at exit.
    An adb server the user started from elsewhere is left alone.
    """
    base = getattr(sys, '_MEIPASS', None)
    if not base:
        return
    adb = os.path.join(base, 'adb.exe')
    if not os.path.isfile(adb):
        return
    try:
        import winpnp
        mine = [pid for pid, name in winpnp._processes()
                if name.lower() == 'adb.exe' and winpnp._process_path(pid).lower().startswith(base.lower())]
        if mine:
            subprocess.run([adb, 'kill-server'], capture_output=True, timeout=15)
    except Exception:  # noqa: BLE001
        pass


def run():
    code = 0
    try:
        main()
    except KeyboardInterrupt:
        say('\nStopped.')
    except SystemExit as e:
        if isinstance(e.code, int) or e.code is None:
            code = e.code or 0
        else:
            code = 1
            say('\nProblem: %s' % e.code)
    except Fatal as e:
        code = 1
        say('\nProblem: %s' % e)
    except Exception as e:  # noqa: BLE001
        code = 1
        import traceback
        log_only(traceback.format_exc())
        say('\nUnexpected problem: %s' % e)
    _stop_bundled_adb()
    if code and sys.argv[1:2] != ['--bind-winusb']:
        if LOG['path']:
            say('\nA report of this run was saved here:\n  %s' % LOG['path'])
            say('If it keeps happening, send that file to us: %s' % ISSUES)
        if _owns_console():
            try:
                input('\nPress Enter to close this window...')
            except (EOFError, KeyboardInterrupt):
                pass
    return code


if __name__ == '__main__':
    sys.exit(run())
