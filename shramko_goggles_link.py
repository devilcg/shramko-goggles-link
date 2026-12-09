"""Shramko Goggles Link - one launcher: plug in the goggles, see your monitor.

Run it and it does the rest, whatever the PC looks like:

  1. waits for DJI Goggles 3 on USB (no need to start it in any particular order);
  2. reaches the goggles through whichever USB driver the PC already has - DJI Assistant 2
     old or new - and on a PC with no DJI software at all it binds Windows' own WinUSB
     driver by itself (one Windows confirmation, first run only);
  3. closes DJI Assistant 2 if it is open, because it keeps the goggles to itself;
  4. turns on the goggles' service mode (temporary, gone after a power cycle), installs the
     receiver and starts streaming the desktop;
  5. picks an encoder that works on this PC (NVIDIA, AMD, Intel or the processor) and only
     says "ready" once the goggles report frames on their display;
  6. keeps a log of every run in %LOCALAPPDATA%\\ShramkoGogglesLink\\logs.

    python shramko_goggles_link.py            # the normal run
    python shramko_goggles_link.py --selfcheck
    python shramko_goggles_link.py --goggles <name>   # several DJI devices on USB; name as --selfcheck prints it

AGPL-3.0-or-later.
"""
import math
import os
import platform
import subprocess
import sys
import time
from pathlib import Path

__version__ = '1.6.6'

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE / 'orchestrator'))
sys.path.insert(0, str(HERE / 'eyepiece-pc'))

ISSUES = 'https://github.com/AndriiShramko/shramko-goggles-link/issues'
PAGE = 'https://drony-bydgoszcz.flyreelstudio.eu/en/dji-goggles/'
DETAILS = PAGE + 'safety/'               # "How it works and safety" page (mirror: docs/warnings.md)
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


def _progress():
    """A log or status line from the main thread = the program is making progress (the keep-alive for the
    goggles' watchdog needs it, t1-d round 2)."""
    dm = sys.modules.get('deadman')
    if dm is not None:
        dm.progress()


ENABLE_QUICK_EDIT_MODE, ENABLE_EXTENDED_FLAGS = 0x0040, 0x0080


def quick_edit_off(kernel32):
    """Clear conhost's QuickEdit (Windows 10 default): one click into the window starts a selection that
    blocks every console write of the main thread, the stuck loop stops the keep-alive after 45 s and the
    goggles' watchdog then ends the stream (gate-5 review). True when the mode was changed."""
    try:
        import ctypes
        from ctypes import wintypes
        h = kernel32.GetStdHandle(-10)                       # STD_INPUT_HANDLE
        mode = wintypes.DWORD()
        if not kernel32.GetConsoleMode(h, ctypes.byref(mode)):
            return False                                     # no console of ours (redirected, pythonw)
        new = (mode.value | ENABLE_EXTENDED_FLAGS) & ~ENABLE_QUICK_EDIT_MODE
        return new != mode.value and bool(kernel32.SetConsoleMode(h, new))
    except Exception:  # noqa: BLE001
        return False


def log_only(text, mark=True):
    """Details for the log file that would only be noise in the window."""
    if mark:
        _progress()
    if LOG['fh']:
        try:
            LOG['fh'].write(text.rstrip('\n') + '\n')
            LOG['fh'].flush()
        except Exception:  # noqa: BLE001
            pass


def console_status(line, mark=True):
    """A status line that overwrites itself in the window (and is not written to the log)."""
    if mark:
        _progress()
    out = LOG['console'] or sys.stdout
    try:
        out.write('\r' + line[:118].ljust(118))
        out.flush()
    except Exception:  # noqa: BLE001
        pass


def plain_stats_line(line):
    """An ordinary periodic stats line (logged one in ten); every other `on_stats` line is an event and is always
    logged (d1.2: `picture stopped:`, `picture back:`, restarts, capture restart were thinned away)."""
    return ' fps avg |' in line or (line.startswith('web360: ') and ' | view ' in line)


def say(text='', mark=True):
    if mark:
        _progress()
    print(text, flush=True)


# ---------------------------------------------------------------------------------------------
# Command line: an unknown flag never starts a run (a smoke test must not reach the goggles)
# ---------------------------------------------------------------------------------------------

FLAGS = {'--selfcheck', '--restore-usb', '--version', '--about', '--scan-report', '--uninstall', '--once',
         '--help', '-h',
         '--no-update-check',             # 1.3.1 contract 6: read by update_notice.at_start (lane d)
         '--goggles-buttons',             # 1.3.1 lane b2: experimental button grab (bridge -b), off by default
         '--experimental-bridge',         # t4-a: Goggles 2 / Integra path (orchestrator/bridge_goggles2.py), off by default
         '--list-monitors', '--tune-full', '--tuning-json',   # T2 contract 9: passed on to the sender as they are
         '--match-display',               # train 1.6.2 (u162-res): the captured monitor runs 1920x1080 while streaming
         '--no-match-display',            # 1.6.4 (u164-res): keep the monitor mode (the switch is on by default)
         '--analog',                      # route 3: feed an analog receiver / AV-to-USB device instead of the screen
         '--gui', '--cli'}                # train GUI: no options or --gui = the window (Windows), --cli = the console
GUI_FLAG, CLI_FLAG = '--gui', '--cli'
BUTTONS_FLAG = '--goggles-buttons'
MATCH_DISPLAY_FLAG = '--match-display'   # = eyepiece_pc's flag; with --web360 the 360 rules win
NO_MATCH_DISPLAY_FLAG = '--no-match-display'
# 1.6.4 (u164-res, owner 06.12: minimal latency): without either flag a stream gets this, so the sender switches a
# monitor larger than 1920x1080 or not 16:9 (the Quality screen's condition) and a monitor already at 1920x1080 gets
# the bare flag's no-resize chain (R5); not with --web360 or --play360
MATCH_DISPLAY_AUTO = '--match-display=auto'
BRIDGE_FLAG = '--experimental-bridge'    # = device_profiles.BRIDGE_FLAG
TUNING_FLAGS = ('--list-monitors', '--tune-full', '--tuning-json')
REPORT_FLAGS = ('--list-monitors', '--tuning-json')     # answer and exit: no goggles, no guard, no admin, no adb
PLAY360_FLAGS = ('--play360', '--fov360', '--predict360-ms')   # contract 15 (t5-a stage 5): the 360 player
# u164-q Q3c: tester options of the encoder (keyframe period, VBV buffer); defaults unchanged, Goggles 3 path only
ENCODER_TEST_FLAGS = ('--keyframe-interval', '--vbv-ms')
STREAM_VALUE_FLAGS = ('--preset', '--monitor', '--latprobe', '--latprobe-dir', '--framing', '--analog-device',
                      *PLAY360_FLAGS, *ENCODER_TEST_FLAGS)   # also "--name value"
VALUE_FLAGS = {'--goggles', *STREAM_VALUE_FLAGS}
STREAM_PREFIXES = ('--encoder', '--capture', '--fps', '--frames', '--idle-minutes',
                   '--x264-threads',      # passed on as --name=value; --x264-threads: 1.3.1 contract 3 (lane c)
                   '--preset', '--monitor', '--framing',   # T2 contract 9 (t2-b stage 8); --framing: t2-a
                   '--latprobe', '--latprobe-dir',   # contract 14 probe mode
                   '--analog-device',                # route 3: --source analog capture device
                   *PLAY360_FLAGS, *ENCODER_TEST_FLAGS)
# web360: lane t3-a stage 4, a 360 video site in our own browser; bare `--web360` = deovr (stream_options)
WEB360_FLAGS = ('--web360', '--web360-fov', '--web360-hook',
                '--web360-display', '--web360-predict-ms')   # stages L5 and L3 (chat 21)
FLAGS.add(WEB360_FLAGS[0])
N3_REPORT_FLAG = '--experimental-n3-report'     # lane n3-a: read-only N3 readiness report over an open adb
FLAGS.add(N3_REPORT_FLAG)
STREAM_VALUE_FLAGS += WEB360_FLAGS[1:]
VALUE_FLAGS |= set(WEB360_FLAGS[1:])
STREAM_PREFIXES += WEB360_FLAGS
BRIDGE_PREFIXES = ('--bridge-bitrate-mbps', '--bridge-seconds')   # bridge path only, accepted only with BRIDGE_FLAG
BRIDGE_ONLY_FLAGS = {'--bridge-probe'}  # = bridge_goggles2.BRIDGE_FLAGS; accepted only with BRIDGE_FLAG
# contract C1 (train 1.6.1, u161-ux M1): the risk-box consent for a DJI Goggles 2. The window adds it only from the
# Goggles screen's start_bridge(True); accepted only with BRIDGE_FLAG; bridge_path hands it to the bridge
# (argv, and goggles2_consent= once run_bridge declares it), where lane u161-f1 refuses a Goggles 2 without it.
GOGGLES2_CONSENT_FLAG = '--goggles2-consent'
# int pr73 (lead 22): the 360 player and the 360 site are Goggles 3 path features; with BRIDGE_FLAG they are refused
NOT_WITH_BRIDGE = PLAY360_FLAGS + WEB360_FLAGS + ENCODER_TEST_FLAGS   # u164-q: the bridge's encoder is not ours
# t2-w r2 M1: the names are matched exactly (`--mon=X` or `--latprobe-d=X` would be argparse abbreviations in the
# sender, a value the launcher never checked), and each is taken once: argparse keeps the LAST of a repeated key.


def stream_name(a):
    """`--name` of a `--name=value` the sender gets, else None (exact names only, no abbreviations)."""
    name, eq, _ = a.partition('=')
    return name if eq and name in STREAM_PREFIXES else None


def bridge_name(a):
    """`--name` of a `--name=value` the bridge path takes (exact names only), else None."""
    name, eq, _ = a.partition('=')
    return name if eq and name in BRIDGE_PREFIXES else None


VIDEO_EXTENSIONS = ('.mp4', '.m4v', '.mov', '.mkv', '.webm', '.avi')


def dropped_video(argv):
    """argv with a bare video path (a file dropped on the program) as `--play360=<path>` (contract 15).

    A bare argument maps when it has a video extension or is an existing file; values of `--name value`
    options stay as they are. Anything else is left for `check_argv` to refuse."""
    out, k = [], 0
    while k < len(argv):
        a = argv[k]
        if a in VALUE_FLAGS and k + 1 < len(argv):
            out += [a, argv[k + 1]]
            k += 2
            continue
        if a and not a.startswith('-') and (os.path.splitext(a)[1].lower() in VIDEO_EXTENSIONS
                                            or os.path.isfile(a)):
            a = '--play360=' + a
        out.append(a)
        k += 1
    return out


PLAY360_GL_TIMEOUT_S = 10.0   # a new process + one OpenGL context: about a second on a working driver
PLAY360_GL_CHECK = None       # the function the check process runs (None = gl_view.check_gl; tests set their own)


def play360_gl_ready(timeout=None):
    """Review t5a-s5 m4/m8: moderngl and one OpenGL 3.3 context on the player's adapter, tried in a child process
    (moderngl and glcontext keep the GIL while a driver hangs, so a thread's limit could not fire); the child is
    ended when the limit passes. Raises gl_view.GLUnavailable (no moderngl, no GL 3.3, no answer in time).
    The frozen build needs multiprocessing.freeze_support() first in __main__ (below)."""
    import multiprocessing
    from vr360 import gl_view
    timeout = PLAY360_GL_TIMEOUT_S if timeout is None else timeout
    mp = multiprocessing.get_context('spawn')
    recv, send = mp.Pipe(duplex=False)
    p = mp.Process(target=gl_view.check_gl_child, args=(send, PLAY360_GL_CHECK), name='gl-check', daemon=True)
    try:
        p.start()
    except Exception as e:  # noqa: BLE001 - no check process = no 360 player
        recv.close()
        raise gl_view.GLUnavailable('360 player needs OpenGL 3.3: the OpenGL check could not start (%s)'
                                    % (str(e).splitlines() or [repr(e)])[0][:160]) from None
    finally:
        send.close()
    try:
        if not recv.poll(timeout):
            p.terminate()
            p.join(2.0)
            raise gl_view.GLUnavailable('360 player needs OpenGL 3.3: the graphics driver did not create a '
                                        'context within %g s' % timeout)
        try:
            kind, text = recv.recv()
        except (EOFError, OSError):
            p.join(2.0)
            raise gl_view.GLUnavailable('360 player needs OpenGL 3.3: the OpenGL check ended without an answer '
                                        '(exit code %s)' % p.exitcode) from None
    finally:
        recv.close()
    p.join(2.0)
    if p.is_alive():
        p.terminate()
    if kind == 'ok':
        return text
    if kind == 'gl':
        raise gl_view.GLUnavailable(text)
    raise gl_view.GLUnavailable('360 player needs OpenGL 3.3, not available here (%s)' % text)


def play360_option(args, find_ffmpeg=None, probe=None):
    """`--play360 FILE` is checked here, before the instance guard, adb, USB or the goggles: a missing file,
    a file that is not a 360 video, or a PC where the player cannot render (no moderngl, no OpenGL 3.3 context
    within PLAY360_GL_TIMEOUT_S) stops with one line. `args` = `sender_args(...)` (None: no picture session).
    Returns the probe of the file, or None."""
    path = getattr(args, 'play360', None)
    if not path:
        return None
    if not os.path.isfile(path):
        say(f'--play360 {path!r} is not a file: nothing was started')
        raise SystemExit(2)
    import eyepiece_pc
    from vr360 import decode, gl_view
    try:
        ffmpeg = (find_ffmpeg or eyepiece_pc.find_ffmpeg)(getattr(args, 'ffmpeg', None))
        info = (probe or decode.probe)(path, ffmpeg)
        play360_gl_ready()
        return info
    except (decode.Refused, gl_view.GLUnavailable) as e:
        say(f'{e}: nothing was started')
        raise SystemExit(2) from None


def stream_options(argv):
    """The launcher arguments the sender gets, each as one `--name=value` (or a bare tuning flag).

    A key without a value, with an empty value or given twice stops here: the launcher checks the same value
    the sender takes (t2-w r2 M1)."""
    out, seen, k = [], set(), 0
    while k < len(argv):
        a = argv[k]
        # web360: the bare flag is the DeoVR start; as a --name=value it is counted once like the others
        if a == WEB360_FLAGS[0]:
            a = WEB360_FLAGS[0] + '=deovr'
        if a in STREAM_VALUE_FLAGS:
            if k + 1 >= len(argv) or argv[k + 1].startswith('--'):
                raise SystemExit(f'{a} needs a value: nothing was started')
            a = f'{a}={argv[k + 1]}'
            k += 1
        elif a in VALUE_FLAGS:
            k += 2
            continue
        name = stream_name(a)
        if name:
            if not a.partition('=')[2].strip():
                raise SystemExit(f'{name} needs a value: nothing was started')
            if name in seen:
                raise SystemExit(f'{name} is given twice: nothing was started')
            seen.add(name)
            out.append(a)
        elif a in TUNING_FLAGS or a in (MATCH_DISPLAY_FLAG, NO_MATCH_DISPLAY_FLAG):
            out.append(a)
        k += 1
    if MATCH_DISPLAY_FLAG in out and NO_MATCH_DISPLAY_FLAG in out:
        raise SystemExit(f'{MATCH_DISPLAY_FLAG} and {NO_MATCH_DISPLAY_FLAG} cannot be combined: nothing was started')
    if (MATCH_DISPLAY_FLAG not in out and NO_MATCH_DISPLAY_FLAG not in out and '--analog' not in argv
            and not any(o.startswith((WEB360_FLAGS[0], '--play360')) for o in out)):
        out.append(MATCH_DISPLAY_AUTO)      # u164-res: on by default (the sender applies the condition)
    # web360 (chat 21): the 360 site's options reach the sender only together with --web360
    alone = [n for n in (o.partition('=')[0] for o in out) if n in WEB360_FLAGS[1:]]
    if alone and WEB360_FLAGS[0] not in seen:
        raise SystemExit(f'{alone[0]} works only together with --web360: nothing was started')
    return out


def sender_args(argv, options):
    """The sender's own `parse_args` on the options it will get, before the instance guard, adb, USB or the
    goggles (t2-w r2 M1): a value the sender refuses (`--fps=33`, `--encoder=x`) stops here, not after the
    deploy, and the checks below read the parsed values the sender uses. None for modes without a picture."""
    if any(f in argv for f in NOT_STREAMING):
        return None
    import contextlib
    import io
    import eyepiece_pc
    err = io.StringIO()
    try:
        with contextlib.redirect_stderr(err):
            return eyepiece_pc.parse_args(['--source', 'desktop', '--quiet'] + options)
    except SystemExit:
        lines = [x for x in err.getvalue().splitlines() if x.strip()]
        say('%s: nothing was started' % (lines[-1] if lines else 'wrong stream option'))
        raise SystemExit(2) from None


LATPROBE_SESSION_ENV = 'GGL_LATPROBE_SESSION'   # set by tools/latprobe/run_goggles.py; the sender writes it to meta.json
LATPROBE_NOT_WITH = ('--selfcheck', '--restore-usb', '--scan-report', '--uninstall', *REPORT_FLAGS)


def latprobe_options(argv, options):
    """`(seconds, run dir)` for `--latprobe N --latprobe-dir DIR`, None without them (contract 14).

    Every wrong value stops here with one line, before the instance guard, adb, USB or the goggles: the probe
    mode is a normal picture session and opens no other path."""
    vals = {}
    for o in options:
        name, _, value = o.partition('=')
        if name in ('--latprobe', '--latprobe-dir'):
            if name in vals:
                raise SystemExit(f'{name} is given twice: nothing was started')
            vals[name] = value
    if not vals:
        return None
    if len(vals) == 1:
        raise SystemExit('--latprobe <seconds> and --latprobe-dir <folder> go together: nothing was started')
    raw = vals['--latprobe']
    try:
        seconds = float(raw)
    except ValueError:
        raise SystemExit(f'--latprobe needs a number of seconds, not {raw!r}: nothing was started') from None
    if not math.isfinite(seconds) or seconds <= 0:
        raise SystemExit(f'--latprobe needs more than 0 seconds, not {raw!r}: nothing was started')
    if seconds > LATPROBE_MAX_S:
        raise SystemExit(f'--latprobe is at most {LATPROBE_MAX_S} seconds (sent.h264 keeps every frame), '
                         f'not {raw!r}: nothing was started')
    run_dir = vals['--latprobe-dir']
    if not run_dir or not os.path.isdir(run_dir):
        raise SystemExit(f'--latprobe-dir {run_dir!r} is not an existing folder: nothing was started')
    clash = [f for f in LATPROBE_NOT_WITH if f in argv]
    if clash:
        raise SystemExit(f'--latprobe is a picture session and does not go with {clash[0]}: nothing was started')
    why = run_dir_unwritable(run_dir)
    if why:
        raise SystemExit(f'--latprobe-dir {run_dir!r} cannot be written ({why}): nothing was started')
    return seconds, run_dir


LATPROBE_MAX_S = 600                      # sent.h264 grows by every AU (about 3.7 MB/s at 30 Mbit/s)
LATPROBE_FILES = ('sends.csv', 'pongs.csv', 'frames.csv', 'sent.h264', 'meta.json')   # the sender's RunDirWriter
WRITE_CHECK = '.ggl_write_check'


def run_dir_unwritable(run_dir):
    """'' when a probe file can be made and removed in `run_dir` and the run files that already exist open for
    writing (a frames.csv held by Excel fails here, not after the goggles were set up); else the reason."""
    import secrets
    try:
        # unique and O_EXCL: a file of the user is never touched. Not tempfile.mkstemp: on Windows it retries
        # an access-denied create up to os.TMP_MAX (2**31 - 1) times when os.access says writable (ACL deny).
        test = os.path.join(run_dir, '%s-%d-%s' % (WRITE_CHECK, os.getpid(), secrets.token_hex(4)))
        fd = os.open(test, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, 'O_BINARY', 0), 0o600)
        try:
            os.write(fd, b'ok\n')
        finally:
            try:
                os.close(fd)
            finally:
                try:
                    os.remove(test)
                except OSError as e:     # t2-w r2 m1: the folder is writable; a leftover probe does not stop the run
                    log_only('latency probe: could not remove the write check file %s (%s: %s)'
                             % (test, type(e).__name__, e.strerror or e))
        for name in LATPROBE_FILES:
            path = os.path.join(run_dir, name)
            if os.path.exists(path):
                with open(path, 'ab'):
                    pass
    except OSError as e:
        return '%s: %s' % (type(e).__name__, e.strerror or e)
    return ''


NOT_STREAMING = LATPROBE_NOT_WITH     # modes without a picture session


def monitor_option(argv, options, args=None):
    """An unknown `--monitor` stops here with the monitor list, before the instance guard, adb, USB or the goggles
    (t2-w r1 M1): a typo must not cost the goggles a service-mode cycle. The check is the sender's own
    (`autotune.resolve_monitor` via `eyepiece_pc._autotune_monitor`). No monitor list (autotune missing, other OS,
    DXGI failed): nothing is decided here, the sender keeps its own lookup. `args` = `sender_args(...)`: the
    value checked is the one the sender's argparse took (t2-w r2 M1)."""
    if any(f in argv for f in NOT_STREAMING):
        return                           # no picture session: the report path resolves the monitor itself
    if args is not None:
        text = args.monitor
    else:
        text = ([o.partition('=')[2] for o in options if o.partition('=')[0] == '--monitor'] or [None])[-1]
    if text is None or not str(text).strip():
        return
    try:
        import autotune
        analysis = autotune.analyse()
        if not isinstance(analysis, dict) or not analysis.get('monitors'):
            return                       # same guard as the sender's `_autotune_monitor`
        autotune.resolve_monitor(analysis, text.strip())
    except Exception as e:  # noqa: BLE001 - autotune failing must not stop the picture; the sender decides
        if type(e).__name__ != 'MonitorNotFound':
            return
        say(str(e))                      # autotune's message carries the monitor list
        say('Unknown --monitor %r: nothing was started (see --list-monitors).' % text)
        raise SystemExit(2) from None


def tune_before_goggles(options):
    """`--tune-full` on a stream start: measure here, before service mode, adb or the receiver, and give the
    sender the options without it, so its plan reads the measured result from the cache. Measuring while
    the receiver runs would starve the keep-alive (deadman PROGRESS_S) and repeat on every redeploy round."""
    if '--tune-full' not in options:
        return options
    import eyepiece_pc
    say('Measuring this PC before connecting to the goggles (--tune-full): a marker strip blinks in the '
        'top-left corner for a few seconds per encoder.')
    args = eyepiece_pc.parse_args(['--source', 'desktop', '--quiet'] + options)
    try:
        import autotune
        o = autotune.Options(preset=args.preset, monitor=args.monitor, fps=args.fps or None, encoder=args.encoder,
                             capture=args.capture, **eyepiece_pc.tune_kwargs(autotune, args))
        p = autotune.plan(autotune.analyse(), o, progress=say)
        for line in p.messages:
            log_only(line)
    except Exception as e:  # noqa: BLE001 - the measurement never stops the picture
        say('The measurement did not finish (%s: %s); the fixed order is used.' % (type(e).__name__, str(e)[:160]))
    return [a for a in options if a != '--tune-full']


def check_argv(argv):
    """Return the first argument this launcher does not know, or None."""
    bridge = BRIDGE_FLAG in argv
    flags = FLAGS | ((BRIDGE_ONLY_FLAGS | {GOGGLES2_CONSENT_FLAG}) if bridge else set())
    k = 0
    while k < len(argv):
        a = argv[k]
        if a in VALUE_FLAGS:
            k += 2
            continue
        if a not in flags and not stream_name(a) and not (bridge and bridge_name(a)):
            return a
        k += 1
    if bridge and PROBE_FLAG_ARG in argv and ('--restore-usb' in argv or '--selfcheck' in argv):
        return PROBE_FLAG_ARG        # t4-c r2: the probe is never silently ignored next to another command
    return None


def usage():
    return (f'Shramko Goggles Link {__version__}\n'
            '  (no options)              the program window (on Windows; elsewhere the console run)\n'
            '  --cli                     the console version: service mode, receiver install, picture\n'
            '  --goggles <name>          which DJI device to use when several are on USB: the name\n'
            '                            --selfcheck prints, e.g. Goggles3-753XN9N702FSPF\n'
            '  --selfcheck               list the DJI devices on USB, change nothing\n'
            '  --scan-report             read-only SELinux report for a bug report\n'
            '  --experimental-n3-report  DJI Goggles N3 (not supported): a read-only report over an adb\n'
            '                            connection that is already open; writes nothing to the goggles;\n'
            '                            needs version 1.5.0 or later\n'
            '  --uninstall               remove the receiver files from the goggles\n'
            '  --restore-usb             undo the USB driver change on this PC\n'
            '  --once                    do not wait for the goggles again after the picture ends\n'
            '  --encoder=, --capture=, --fps=, --frames=   stream options\n'
            '  --analog                  feed a 5.8 GHz analog receiver / AV-to-USB capture device into\n'
            '                            the goggles instead of the screen (route 3; rooted Goggles 3)\n'
            '  --analog-device=<dev>     capture device for --analog (Linux /dev/videoN, macOS index,\n'
            '                            Windows dshow name); auto-picked if omitted\n'
            '  --x264-threads=<n>        processor encoder only: 1 (default) = one slice per frame;\n'
            '                            more is faster on a weak PC but may break the picture\n'
            '  --no-match-display        keep the monitor mode while streaming; without it a monitor larger\n'
            '                            than 1920x1080 or not 16:9 runs 1920x1080 (the goggles size) while\n'
            '                            streaming and your mode comes back at the end, and a monitor already\n'
            '                            at 1920x1080 sends its picture without resizing (Goggles 3, since 1.6.4)\n'
            '  --match-display           the streamed monitor runs 1920x1080 while streaming, whatever its size\n'
            '  --no-update-check         do not look for a newer version on GitHub\n'
            '  --goggles-buttons         experimental: during the picture the receiver on the goggles\n'
            '                            takes their buttons, Back on the goggles stops the picture\n'
            '  --idle-minutes=<m>       dim the picture after it has not changed for m minutes\n'
            '                            (default 10, 0 = never; protects the goggles\' screens)\n'
            '  --experimental-bridge     experimental: DJI Goggles 2 in their More > DJI Virtual Flight\n'
            '                            screen (goggles-bridge path, no head tracking); with it:\n'
            '                            --fps=60|100, --bridge-bitrate-mbps=<n>, --bridge-seconds=<s>\n'
            '  --bridge-probe            with --experimental-bridge: send one identity request, print the\n'
            '                            reply and stop; no picture is sent\n'
            '  --goggles2-consent        with --experimental-bridge: you accept the risk of the experimental\n'
            '                            DJI Goggles 2 path on your own device (the risk box of the window)\n'
            '  --preset latency|fps|quality   automatic tuning goal (default: fps on laptops with two\n'
            '                            graphics chips, latency elsewhere)\n'
            '  --monitor <n|name>        which monitor to show (default: the main one)\n'
            '  --keyframe-interval=<s>   testers: a keyframe every s seconds, 0.5 to 10 (default 1)\n'
            '  --vbv-ms=<ms>             testers: the encoder\'s rate buffer in ms of the bitrate, 10 to 1000\n'
            '                            (default: 2 pictures)\n'
            '  --list-monitors           list the monitors and their graphics chip, then exit\n'
            '                            (no goggles needed, changes nothing)\n'
            '  --tuning-json             print the automatic tuning as JSON, then exit (no goggles needed)\n'
            '  --tune-full               measure every encoder path once (slow; draws a marker strip in\n'
            '                            the top-left corner of the screen)\n'
            '  --latprobe <s> --latprobe-dir <dir>   latency probe: a normal run that records what it\n'
            '                            sends into <dir> and stops after <s> seconds (tools/latprobe)\n'
            '  --play360 <file>          play a 360 video (equirectangular) instead of the screen; the\n'
            '                            view follows the head. Dropping a video on the program does the same\n'
            '  --fov360 <deg>            360 player: field of view, 30 to 110 (default 60)\n'
            '  --predict360-ms <ms>      360 player: head prediction; auto (default), 0 = off, up to 200\n'
            # web360: lane t3-a stage 4
            '  --web360[=deovr|youtube|<address>]   open a 360 video site in Chrome or Edge on the\n'
            '                            streamed monitor; turning your head turns the view (default: deovr)\n'
            '  --web360-fov <deg>        360 site: field of view, 20 to 120 (default 70)\n'
            '  --web360-hook=off         DeoVR: use the site\'s own gyroscope setting instead\n'
            '  --web360-display=keep     360 site: never change the monitor mode\n'
            '  --web360-predict-ms=0     360 site: send the raw head pose (no prediction)\n'
            '  --gui                     open the program window (the same as no options on Windows)\n'
            '  --about, --version, --help\n'
            'Free and open source (AGPL-3.0), not affiliated with DJI, provided as is; you use it at your own risk.\n'
            f'How it works and the full terms: {DETAILS}')


# --- 1.3.1 hooks (contracts commit). Each one is a no-op until the lane that provides the other half is merged:
# lane b `deploy_goggles3.ended_on_goggles` (contract 2), lane d `orchestrator/update_notice.py` (contract 6).
BACK_STOPPED_TEXT = ('You pressed Back on the goggles: the picture has stopped and the goggles go back to their '
                     'own menu; their own screen comes back in about 15 seconds. To show the screen again, '
                     'start Shramko Goggles Link again.')   # contract 4 + lane b2 (G8 H3/H4: 13 s and 15 s)
READY_STOP = 'Put the goggles on. Leave this window open; close it or press Ctrl+C to stop.'   # as 1.3.0
READY_STOP_BUTTONS = ('Put the goggles on. Leave this window open; to stop, press Back on the goggles, close this '
                      'window or press Ctrl+C.')                         # contract 4, only with --goggles-buttons


def _update_notice():
    """Lane d's module (contract 6), or None while it is not part of this build. Never raises."""
    try:
        import update_notice
    except Exception:  # noqa: BLE001
        return None
    return update_notice


def update_check_at_start(argv):
    """Contract 6, hook 1: plain stream start only, right after show_start_notice(); never waits, never raises."""
    un = _update_notice()
    if un is None:
        return
    try:
        un.at_start(__version__, argv, PAGE, say, log_only)
    except Exception as e:  # noqa: BLE001
        log_only('update check: start hook failed: %r' % e)


def remember_device(name):
    """Contract 6, hook 2: the goggles model, where it is known. Never raises."""
    un = _update_notice()
    if un is None or not name:
        return
    try:
        un.remember_device(name)
    except Exception as e:  # noqa: BLE001
        log_only('update check: remember_device failed: %r' % e)


def park_if_deadman_stopping():
    """Review 21 m1: once dead-man fired (deadman.STOPPING, set only when a --web360 step is registered) the
    launcher's thread waits in dead-man's own park_if_stopping for the exit and sends the goggles nothing.
    Without --web360 STOPPING is never set: returns at once. Same lookup as deploy's gate (a missing module or
    helper = no gate, as 1.4.0)."""
    park = getattr(sys.modules.get('deadman'), 'park_if_stopping', None)
    if park is not None:
        park()


def ended_on_goggles(deploy, adb):
    """Contract 2: True only when lane b's read-only check says the bridge ended by a Back press.
    Missing function, error or doubt = False (the 1.3.0 behaviour: wait and redeploy)."""
    check = getattr(deploy, 'ended_on_goggles', None)
    if check is None:
        return False
    try:
        return check(adb) is True
    except Exception as e:  # noqa: BLE001
        log_only('back stop check failed: %r' % e)
        return False


def notice(text):
    """A notices.py text with the version filled in ('' while lane t1-c has not filled it)."""
    return (text or '').replace('{version}', __version__)


def start_notice_text():
    """notices.START with the version and the details link filled in."""
    import notices
    return notice(notices.START).replace('{url}', DETAILS)


def show_start_notice():
    """Every start, before any packet or write to the goggles: print notices.START. Asks nothing.

    Using the program means accepting the terms in the notice (owner requirement R40: no typed
    answer, no pause). The log gets one line with the version and the SHA-256 of the text shown,
    so a run log says which terms were on screen. A consent.json left by an older version in
    %APPDATA%\\ShramkoGogglesLink is neither read nor removed. Returns the SHA-256."""
    import hashlib
    text = start_notice_text()
    digest = hashlib.sha256(text.encode('utf-8')).hexdigest()
    say(text)
    say()
    log_only(f'start notice shown: version {__version__}, text sha256 {digest}')
    return digest


# ---------------------------------------------------------------------------------------------

def selfcheck(bridge=False):
    """Print one PASS/FAIL line per prerequisite. Return 0 if all pass else 1. The Goggles 2 / Integra lines
    only with bridge=True (--experimental-bridge): without the flag the lines are those of 1.5.0 without PR #73."""
    ok, unsupported = True, False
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
    if os.name == 'nt':
        # review t5a-s6 m3: the same OpenGL check process as --play360 (G7 proves the frozen child path with it);
        # one INFO line, PASS/FAIL unchanged, nothing of USB, adb or the goggles is touched
        try:
            gl = 'OpenGL for the 360 player: %s' % play360_gl_ready()
        except Exception as e:  # noqa: BLE001 - GLUnavailable or anything else: the refusal text, one line
            gl = 'OpenGL for the 360 player: %s' % (str(e).strip() or repr(e))
        print('INFO  %s' % ' '.join(gl.split()))
    if os.name == 'nt':
        import device_profiles
        import winpnp
        verdicts = {'unknown': 'model unknown (identity request only)', 'not_zv902': 'not Goggles 3'}
        refused = []                             # t3-e item 1 (#7): ids of DJI devices of another model
        bridged = []                             # int pr73: ids of Goggles 2 / Integra, only with the flag
        for d in winpnp.dji_devices():           # PnP data only: nothing is opened or sent here
            layout = ' '.join(f'MI_{mi:02X}={tag}' for mi, tag in sorted(d['layout'].items())) or '-'
            model = device_profiles.lookup(d['code']).name if d['code'] else verdicts.get(d['verdict'], d['verdict'])
            print(f"INFO  DJI device {d['bus_name'] or '(no name)'} ({d['instance_id']}) "
                  f"port {d['port'] or '?'}: interfaces {layout} -> {model}")
            # int pr73: with the flag a Goggles 2 / Integra (dispatch 'bridge') is neither refused nor opened here;
            # the bridge lines below speak for it. Without the flag `bridged` stays False: the t3-e lines.
            on_bridge = bridge and device_profiles.dispatch(d['code'], d['verdict'], experimental=True) == 'bridge'
            if on_bridge:
                bridged += [n['id'] for n in d.get('nodes') or ()]
            elif d['verdict'] == 'not_zv902':
                refused += [n['id'] for n in d['nodes']]
                name = model if d['code'] else 'DJI device %s' % (d['bus_name'] or '(no name)')
                print(f'FOUND  {name} on USB: this version works with DJI Goggles 3 only; nothing was sent to it')
            if not bridge:
                continue
            try:
                import bridge_goggles2
                for line in bridge_goggles2.selfcheck_lines(d):      # PnP data and files only
                    print(line)
            except Exception as e:  # noqa: BLE001
                print('INFO  Goggles 2 / Integra path: %s' % e)
        if bridge:                               # frozen: one line, bundled goggles-bridge vs its manifest
            try:
                import bridge_goggles2
                line = bridge_goggles2.bundle_line()
            except Exception as e:  # noqa: BLE001
                line = 'FAIL  Goggles 2 / Integra path: %s' % e
            if line:
                print(line)
                ok = ok and not line.startswith('FAIL')
        try:
            nodes = winpnp.list_goggles()
        except device_profiles.TwoGoggles as e:
            print(f'INFO  {e} - choose one with --goggles <name>')
            nodes = []
        m = winpnp.mode(nodes)
        if m == 'absent':
            print(absent_text(os.environ.get('SHRAMKO_GOGGLES')))
        elif any(n['id'] in refused for n in nodes):   # the device the program would take is refused: no PASS
            unsupported = True
        elif any(n['id'] in bridged for n in nodes):   # int pr73: Goggles 2 / Integra, flag on: never opened here
            pass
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
    if unsupported:                              # lead decision 5 (t3-00-common): never PASS then
        print('selfcheck: UNSUPPORTED MODEL')
        return 1
    print('selfcheck: %s' % ('PASS' if ok else 'FAIL'))
    return 0 if ok else 1


def absent_text(chosen):
    """Selfcheck line when no goggles are found; names the --goggles choice if one was given."""
    if chosen:
        return (f"INFO  goggles: no device named '{chosen}' is connected "
                '(the DJI device lines above show the names; pass one of them to --goggles)')
    return 'INFO  goggles: not connected right now (connect them and run the program)'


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
    say(ELEVATION_WAIT_LINE)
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
    if isinstance(code, str):
        say(elevation_message(code, 'the driver was not set up'))
    else:
        say('Driver setup did not work: %s' % (text.strip().splitlines() or ['no details'])[-1])
    return False


ELEVATION_WAIT_LINE = ('Windows will now ask "Do you want to allow this app to make changes?" - click Yes. '
                       'The program waits about 2 minutes for your answer.')


def elevation_message(code, what):
    """One line for a run_elevated() result that is not an exit code; `what` says what did not happen."""
    import winpnp
    if code == winpnp.ELEVATION_DECLINED:
        return 'The Windows confirmation was declined (No), so %s.' % what
    if code == winpnp.ELEVATION_NO_ANSWER:
        return ('The Windows confirmation got no answer in time and closed by itself, so %s. '
                'Run the program again and click Yes.' % what)
    if code == winpnp.ELEVATION_UNFINISHED:
        return 'The step with administrator rights did not finish in time, so %s.' % what
    return 'Windows could not start the step with administrator rights, so %s.' % what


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
        say(ELEVATION_WAIT_LINE)
        code = winpnp.run_elevated(['--restore-usb'])
        if code == 0:
            say('Done. DJI Assistant 2 can use the goggles again.')
        elif isinstance(code, str):
            say(elevation_message(code, 'nothing was changed'))
        else:
            say('Not changed: the step failed (exit code %s).' % code)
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
        say('Waiting for the goggles: switch DJI Goggles 3 on and connect them to this PC '
            'with the USB-C cable...' if first else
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
                    '  This program works with DJI Goggles 3.' % self.winpnp.usb_label(n))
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


def refuse_service_mode(info):
    """Fatal unless the device that answered is one service mode is allowed on (device-safety rule 2)."""
    import device_profiles
    if not (info.get('refused') or info.get('handshake_ok')):
        return                  # silent: nothing identified yet, nothing was sent beyond identification
    prof = device_profiles.lookup(info.get('device_id'))
    if info.get('refused') or not prof.service_mode_allowed:
        raise Fatal(f'{prof.name} found on USB. It is not supported yet, so this program left it as it is:\n'
                    f'  no service mode, nothing changed on the device. {device_profiles.SUPPORTED_TEXT}\n'
                    f'  {prof.why}')


# U5 (lead 26): the experimental path needs this screen on the goggles; said with the refusal, not only after a start.
VIRTUAL_FLIGHT_LINE = 'Before that, on the goggles open More > DJI Virtual Flight and keep that screen.'


def not_goggles3_text(bus_name, code):
    """The refusal for a DJI device known from PnP data as another model (nothing sent, no driver change)."""
    import device_profiles
    prof = device_profiles.lookup(code)
    name = prof.name if code else 'The DJI device %s' % (bus_name or '2CA3:0020')
    # train GUI B0: a device dispatch() would send to the bridge path with the flag hears of that path; still
    # nothing is sent. Known by name (zv900 / zv901), or code None: callers pass None only for the 'not_zv902'
    # verdict, i.e. the Goggles 2 / Integra USB layout with no model in the name (the real Integra shows as
    # e3t-<serial>). N3 and other named models keep the 1.4.0 text.
    if code in device_profiles.bridge_codes() or code is None:
        how = (f'identified as a {name} by its USB name' if code else
               'identified as a DJI Goggles 2 / Goggles Integra by its USB layout (its USB name does not say which)')
        return (f'{name} found on USB: {how}.\n'
                '  The normal path of this program is for DJI Goggles 3 only, so it leaves these goggles as they are.\n'
                '  Nothing was sent to them and their USB driver was not changed.\n'
                '  For Goggles 2 and Goggles Integra there is an experimental path (no service mode, at your own risk;\n'
                '  it reads the model first and goes on only with a Goggles 2 / Integra): in the program window the\n'
                f'  "Start Goggles 2 / Integra" button on the Goggles screen; in the console, run again with '
                f'{device_profiles.BRIDGE_FLAG}.\n'
                f'  {VIRTUAL_FLIGHT_LINE}\n'
                '  If a Goggles 3 is connected too, run again with --goggles <its name> (see --selfcheck).')
    return (f'{name} found on USB. It is not a DJI Goggles 3, so this program leaves it as it is.\n'
            f'  {device_profiles.SUPPORTED_TEXT} Nothing was sent to it and its USB driver was not changed.\n'
            '  If a Goggles 3 is connected too, run again with --goggles <its name> (see --selfcheck).')


def logged_refusal(text):
    """`text` after writing it to the run log (u161-ux S1: a window session ends on the Fatal without a say(), so the
    refusal was only in the window; the console says it again as "Problem: ...")."""
    log_only('Refused: ' + text)
    return text


def adb_wait_text(adb, winpnp):
    """Why service mode did not come up after the wait: what was looked for and what was seen."""
    seen = getattr(adb, 'seen', None) or {}
    want = os.environ.get('SHRAMKO_GOGGLES')
    rows = seen.get('adb') or []
    g3 = [s for s, st, p in rows if p == 'e3t_zv902']
    if not want and not g3:
        return ('The goggles are in service mode but Windows did not attach them.\n'
                '  Unplug the USB cable, plug it in again and run this program again.')
    bus = seen.get('bus')
    if bus is None:
        try:
            bus = [(d['bus_name'] or d['instance_id'], winpnp.mode(d['nodes'])) for d in winpnp.dji_devices()]
        except Exception as e:  # noqa: BLE001 - the message must still come out
            log_only('listing the bus for the message failed: %r' % e)
            bus = []
    lines = ['The goggles were not found in service mode.',
             '  Looked for: %s' % (want or 'one DJI Goggles 3 (no --goggles given)'),
             '  On USB: %s' % (', '.join('%s (%s mode)' % b for b in bus) or 'no DJI device'),
             '  Over adb: %s' % (', '.join('%s %s product=%s' % (s, st, p or '?') for s, st, p in rows) or 'nothing')]
    if g3 and want:
        lines.append('  A DJI Goggles 3 answers over adb, but it could not be tied to %s: that name must be\n'
                     '  the only Goggles 3 in service mode. Check the name with --selfcheck.' % want)
    lines.append('  Unplug the USB cable, plug it in again and run this program again.')
    return '\n'.join(lines)


PROBE_FLAG_ARG = '--bridge-probe'
BRIDGE_UNAVAILABLE_TEXT = ('--experimental-bridge is not available in this build. Nothing was sent to the goggles.')
# u161-ux m5 (owner 05.12: the Integra is supported, the Goggles 2 stays experimental): the first line of every bridge
# session; bridge_goggles2.EXPERIMENTAL_NOTICE stays the bridge's own text (lane u161-f1)
BRIDGE_START_TEXT = ('DJI Goggles Integra / Goggles 2 path (Goggles 2: experimental). The goggles keep their '
                     'firmware;\n  this program sends them only the Virtual Flight handshake and the picture. '
                     'No head tracking on this path.')


def bridge_consent(bridge, argv):
    """Contract C1: the window's Goggles 2 consent as run_bridge keywords. argv always carries
    GOGGLES2_CONSENT_FLAG (bridge_goggles2.parse_options skips a bare flag it does not know); `goggles2_consent=`
    goes along once run_bridge declares it (lane u161-f1), so neither lane breaks the other whichever merges first."""
    import inspect
    try:
        params = inspect.signature(bridge.run_bridge).parameters
    except (TypeError, ValueError):
        return {}
    return {'goggles2_consent': GOGGLES2_CONSENT_FLAG in argv} if 'goggles2_consent' in params else {}


def probe_not_bridge_text(dev):
    """--bridge-probe with a device the dispatch does not send to the bridge path (t4-c r1 B1, r2 wording)."""
    import device_profiles
    code, verdict = dev.get('code'), dev.get('verdict')
    shown = '%s, %s' % (dev.get('bus_name') or 'no name', verdict or 'no verdict')
    if verdict == 'zv902':
        what = 'a DJI Goggles 3'
    elif code:
        what = 'another model (%s), not a Goggles 2' % device_profiles.lookup(code).name
    else:
        what = 'a device that could not be told apart by its USB data'
    return ('--bridge-probe is for DJI Goggles 2 / Goggles Integra only. The device on USB (%s) is %s.\n'
            '  Nothing was sent to it, no driver was set up and no program was closed.' % (shown, what))


def bridge_import_stop():
    """--experimental-bridge: a bridge_goggles2 that is missing or cannot be imported (t4-c r1 m2) gives
    BRIDGE_UNAVAILABLE_TEXT, nothing else done. The frozen build runs the path as a source run does (owner's
    decision 2026-12-04, replaces D7): goggles-bridge comes from the bundle, checked against its manifest."""
    try:
        import bridge_goggles2  # noqa: F401
    except Exception as e:  # noqa: BLE001 - missing from the bundle or broken: refuse, nothing sent
        log_only('bridge path: bridge_goggles2 cannot be imported: %r' % e)
        raise Fatal(BRIDGE_UNAVAILABLE_TEXT) from None


def bridge_path(argv):
    """--experimental-bridge (t4-a): choose the path from PnP data before any packet, then run the bridge.

    True when this call handled the device: the Goggles 2 / Integra stream ran (orchestrator/bridge_goggles2.py),
    or the device was refused with Fatal. False when the device on USB is a Goggles 3 (or one PnP cannot
    classify): the caller continues with the 1.3.1 path, which stays as it is. Without the flag this is never
    called. The bridge path never binds a driver and sends only heartbeat, identity, simulator mode, video.
    It never closes or ends DJI Assistant 2 (D6): a running one gets one line; a busy claim stops the run (D17)."""
    bridge_import_stop()                 # module missing or broken: the "not available" text at once
    import bridge_goggles2 as bridge
    import device_profiles
    import winpnp
    say(BRIDGE_START_TEXT)
    log_only('bridge path: on (%s)' % BRIDGE_FLAG)
    log_only('bridge path: Goggles 2 consent %s' % ('given' if GOGGLES2_CONSENT_FLAG in argv else 'not given'))
    try:
        dev = bridge.wait_for_device(winpnp, say, log_only)
    except bridge.BridgeError as e:
        raise Fatal(str(e)) from None
    path = device_profiles.dispatch(dev['code'], dev['verdict'], experimental=True)
    log_only('bridge path: device %s (%s) code %s verdict %s -> %s'
             % (dev['bus_name'], dev['instance_id'], dev['code'], dev['verdict'], path))
    if bridge.PROBE_FLAG in argv and path != 'bridge':    # t4-c r1 B1: the probe never reaches another path
        log_only('bridge path: %s refused, device not on the bridge path' % bridge.PROBE_FLAG)
        raise Fatal(probe_not_bridge_text(dev))
    if path == 'receiver':
        return False
    if path != 'bridge':
        if dev['code']:
            remember_device(device_profiles.lookup(dev['code']).name)       # contract 6, hook 2
        raise Fatal(not_goggles3_text(dev['bus_name'], dev['code']))
    try:
        procs = winpnp.dji_assistant_processes()       # read only: never closed or ended on this path (D6)
    except Exception as e:  # noqa: BLE001
        procs = []
        log_only('DJI Assistant 2 check failed: %r' % e)
    if procs:
        say('DJI Assistant 2 is open. This program does not close it. If the run stops with "Close DJI Assistant 2", '
            'close it yourself and start again.')
        log_only('DJI Assistant 2 running: %d process(es), left open' % len(procs))
    ffmpeg = None
    try:
        import eyepiece_pc
        ffmpeg = eyepiece_pc.find_ffmpeg()
    except BaseException as e:  # noqa: BLE001 - the bridge has its own search (winget links)
        log_only('ffmpeg of the Goggles 3 path not found (%s); the bridge path searches by itself' % e)
    log_only(environment_report())
    log_dir = LOG['path'].parent if LOG['path'] else None
    try:                                 # the one-device rule (D5) is checked by the bridge before every open
        summary = bridge.run_bridge(dev, argv, say, log_only, status=console_status, ffmpeg=ffmpeg,
                                    log_dir=log_dir, pnp=winpnp.dji_devices, remember_device=remember_device,
                                    **bridge_consent(bridge, argv))
    except bridge.BridgeError as e:
        raise Fatal(str(e)) from None
    log_only('bridge path summary: %s' % summary)
    return True


def _bind_allowed(nodes):
    """Service-mode driver setup only on a device PnP calls Goggles 3 or cannot classify."""
    import winpnp
    devs = winpnp.dji_devices(nodes)
    return not devs or devs[0]['verdict'] in ('zv902', 'unknown')


def reach_service_mode(adb, first=True):
    """Bring the goggles into service (ADB) mode whatever state the PC and goggles are in.

    The tinkerglass guard: goggles in tinkerglass' USB mode end this with one Fatal text before any adb query or
    DUML packet (orchestrator/tinkerglass_guard.py). It covers every caller: the picture, --uninstall, --scan-report,
    the console and the window."""
    import device_profiles
    import goggles_usb
    import tinkerglass_guard
    import winpnp
    wait = None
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
        # review 21 m1: once dead-man fired (only a --web360 session sets it) no adb query and no service-mode
        # switch; the thread waits for dead-man's exit. Without --web360 STOPPING is never set: a no-op.
        park_if_deadman_stopping()
        if tinkerglass_guard.present(log=log_only):  # read-only; before every adb query and DUML packet of this round
            log_only('tinkerglass guard: the goggles are in its USB mode; nothing was sent and nothing installed')
            raise Fatal(tinkerglass_guard.GUARD_TEXT)
        try:
            if adb.find_goggles():      # only a serial whose getprop says e3t_zv902 (rule 2)
                if wait is not None:
                    say('The goggles are back on USB.')
                return
            nodes = winpnp.list_goggles()
        except device_profiles.TwoGoggles as e:
            want = os.environ.get('SHRAMKO_GOGGLES')
            if want:        # adb cannot tell two Goggles 3 apart: never a guess (device-safety rule)
                raise Fatal(f'Two or more DJI Goggles 3 are connected: {", ".join(e.names)}.\n'
                            f'  In service mode this program cannot tell which of them is {want}.\n'
                            f'  Unplug the other goggles (or switch them off) and run again with --goggles {want}.'
                            ) from None
            raise Fatal(f'Two or more DJI Goggles 3 are connected: {", ".join(e.names)}.\n'
                        f'  Run again with --goggles <name> to choose one, e.g. --goggles {e.names[0]}') from None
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
            if node and waited > 20 and not adb_bound and (node['problem'] or not node['service']) \
                    and _bind_allowed(nodes):
                adb_bound = True       # older Windows without the in-box ADB entry: bind WinUSB ourselves
                log_only('ADB interface has no driver:\n' + winpnp.describe(nodes))
                setup_winusb(node['id'], 'ADB Device', 'service-mode interface')
                adb.kill_server()
            elif waited > 45 and int(waited) % 30 == 0:
                adb.kill_server()      # a stale adb server sometimes misses a new device
            if waited > 150:
                log_only(winpnp.describe(nodes))
                raise Fatal(adb_wait_text(adb, winpnp))
            time.sleep(1.0)
            continue
        # stock mode: send the enable command over the control interface
        adb_since = None
        try:
            g = goggles_usb.Goggles.open()
        except goggles_usb.NotConnected:
            continue
        except goggles_usb.NotGoggles3 as e:
            if e.code:
                remember_device(device_profiles.lookup(e.code).name)    # contract 6, hook 2
            raise Fatal(logged_refusal(not_goggles3_text(e.bus_name, e.code))) from None
        except goggles_usb.NoDriver as e:
            if e.verdict not in ('zv902', 'unknown'):     # never a driver change on another model
                raise Fatal(logged_refusal(not_goggles3_text(winpnp.goggles_name(nodes), None))) from None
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
        refuse_service_mode(info)
        if not info.get('handshake_ok'):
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
        model = info.get('model') or ('DJI goggles (%s)' % info.get('device_id'))
        say('%s, firmware %s - turning on service mode (temporary, until the goggles are switched off)...'
            % (model, info.get('firmware')))
        park_if_deadman_stopping()     # review 21 m1: the switch itself, after detect() on the same round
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
             'Windows: %s' % platform.platform(),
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


SECOND_COPY_RC = 3        # contract 5: another copy runs; this one touched nothing
UNINSTALL_WAIT_S = 600    # Q6: --uninstall waits at most 10 min for the other copy to close
BUSY_MODES = ('--restore-usb', '--selfcheck', '--scan-report')


def take_instance_guard(argv):
    """Lane p131-a: one running copy per PC. Called once in main(), before the first USB, adb or goggles contact.

    Plain start and the busy modes: take the guard or exit with rc 3. --uninstall: wait (touching nothing) until
    the other copy is gone, at most UNINSTALL_WAIT_S; Ctrl+C or the time-out = rc 3. The guard (an OS object the
    kernel frees when this process dies) is kept for the process lifetime; no stop path ever reads it.
    """
    import instance_guard
    import notices
    mode = next((m for m in BUSY_MODES if m in argv), None)
    if mode is None and '--uninstall' in argv:
        mode = '--uninstall'
    guard = instance_guard.acquire(log=log_only)
    if guard is not None:
        return guard
    log_only('another copy of Shramko Goggles Link holds the one-copy guard; mode: %s' % (mode or 'stream'))
    if mode == '--uninstall':
        guard = instance_guard.wait_free(UNINSTALL_WAIT_S, lambda: say(notices.UNINSTALL_WAITS.rstrip()),
                                         log=log_only)
        if guard is not None:
            log_only('the other copy is gone; uninstall goes on')
            return guard
        log_only('uninstall: stopped waiting for the other copy (time-out or Ctrl+C)')
        say(notices.UNINSTALL_NOT_DONE.rstrip())     # UNINSTALL_WAITS promised removal; say it did not happen
    elif mode is None:
        say(notices.ALREADY_RUNNING.rstrip())
    else:
        say(notices.BUSY_OTHER_MODE.replace('{mode}', mode).rstrip())
    raise SystemExit(SECOND_COPY_RC)


DISPLAY_FREE = ('--selfcheck', '--version', '--help', '-h', '--about')   # work on PCs without a display


def display_check_at_start(argv):
    """web360 L5 (chat 21): `eyepiece_pc.display_startup` for every mode but DISPLAY_FREE. It restores only a mode
    whose switching process is gone (pid + start time in the note); a failure here is one line, never a stop."""
    if any(f in argv for f in DISPLAY_FREE):
        return
    try:
        import eyepiece_pc
        eyepiece_pc.display_startup(say)
    except Exception as e:  # noqa: BLE001 - the program goes on in any case
        say('Display mode check skipped (%s).' % e)


class Hooks:
    """Train GUI (lead decision 1, owned by lane A): the program window runs this same path as `main(argv, hooks)`.
    The console passes no hooks (None) and runs exactly as before. These are the console's own steps; the window's
    object (gui/stream.py WindowHooks) has the same three methods, each called in main()'s thread:
      instance_guard(argv)  main()'s own checks passed; returns the one-copy guard (the window already holds it).
      stream(argv, adb, args, deploy, eyepiece_pc)  the stream; `args` carries the console's callbacks (on_stats,
                            on_picture, on_goggles_log, on_stop) to chain; runs stream_rounds(..., hooks=self).
      park()                every park point of stream_rounds: no new round, no adb query once a stop began.
      ask(prompt)           a question main() would put to the console (today: the N3 report's consent).
    """

    def ask(self, prompt):
        return input(prompt)

    def instance_guard(self, argv):
        return take_instance_guard(argv)

    def stream(self, argv, adb, args, deploy, eyepiece_pc):
        return stream_rounds(argv, adb, args, deploy, eyepiece_pc, hooks=self)

    def park(self):
        park_if_deadman_stopping()


CONSOLE = {'state': None, 'stdout': False}   # what cli_console() did in this run; _run_end reads it


def cli_console():
    """Every console-path run (train GUI decision 2, lead 25): the build is windowed (console=False), so the process
    has no console; one is allocated here, before anything is printed and before deadman.install(): the console's
    Ctrl+C and its close / log-off / shutdown handler then work exactly as in the console build. A console that is
    already there (a terminal in a source run) is used as is. Streams the caller redirected (`> file`) stay; missing
    ones are bound to the new console, and CONSOLE['stdout'] says whether the output shows there (then the run's end
    waits for Enter, see _run_end). Returns 'had', 'allocated', 'failed' or 'not-windows'; never raises."""
    CONSOLE.update(state=_alloc_console(), stdout=False)
    if CONSOLE['state'] != 'allocated':
        return CONSOLE['state']
    for name, dev, mode in (('stdin', 'CONIN$', 'r'), ('stdout', 'CONOUT$', 'w'), ('stderr', 'CONOUT$', 'w')):
        if getattr(sys, name) is None:
            try:
                setattr(sys, name, open(dev, mode, encoding='utf-8', errors='replace', buffering=1))
                CONSOLE['stdout'] = CONSOLE['stdout'] or name == 'stdout'
            except OSError:
                pass
    return 'allocated'


def _alloc_console():
    if os.name != 'nt':
        return 'not-windows'
    try:
        import ctypes
        kernel32 = ctypes.windll.kernel32
        if kernel32.GetConsoleWindow():
            return 'had'
        if not kernel32.AllocConsole():
            return 'failed'
        kernel32.SetConsoleCtrlHandler(None, False)   # Ctrl+C reaches this process (not ignored as in a GUI start)
    except Exception:  # noqa: BLE001 - no console: the run goes on as before
        return 'failed'
    _ctrl_c_to_python(kernel32)
    return 'allocated'


_CTRL_C_KEEP = []           # the ctypes callback must stay referenced while installed


def _ctrl_c_to_python(kernel32):
    """Adversary r2 (lead 25): measured 04.12 on pythonw.exe (a GUI start like the windowed build) with this
    AllocConsole: Ctrl+C in the new console never reached Python's SIGINT handler and ended the process at once
    (0xC000013A): no KeyboardInterrupt, so no checked stop, the goggles left to their watchdog, while the console
    says 'press Ctrl+C to stop'. The C runtime's console handler that Python's Ctrl+C rides on is gone after
    AllocConsole. This handler gives Ctrl+C back to Python's SIGINT handler the way the C runtime does
    (KeyboardInterrupt in the main thread, its sleep woken); an ignored SIGINT stays ignored; every other event
    (Break, close, log-off, shutdown) goes on to the dead man's handler as before. Never raises."""
    try:
        import ctypes
        import signal
        from ctypes import wintypes

        def on_ctrl(event):
            if event != 0:                       # CTRL_C_EVENT only
                return False
            handler = signal.getsignal(signal.SIGINT)
            if handler == signal.SIG_IGN:
                return True
            if not callable(handler):            # SIG_DFL: the default (end the process), as in a console start
                return False
            signal.raise_signal(signal.SIGINT)
            return True
        cb = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.DWORD)(on_ctrl)
        if kernel32.SetConsoleCtrlHandler(cb, True):
            _CTRL_C_KEEP.append(cb)
            return True
    except Exception:  # noqa: BLE001 - the console still works; Ctrl+C as without this handler
        pass
    return False


def window_default():
    """Train GUI decision 2 (lead 25): a start with no options opens the program window, on Windows only."""
    return sys.platform == 'win32'


def window_start(argv):
    """True when this command line opens the program window: no options on Windows (a double-click, the start menu)
    or `--gui`. Never next to `--cli`, `--help` or an unknown option: those print, so they take the console path."""
    if not argv:
        return window_default()
    return (GUI_FLAG in argv and CLI_FLAG not in argv and '--help' not in argv and '-h' not in argv
            and check_argv(argv) is None)


def main(argv=None, hooks=None):
    """The launcher's one path. `argv` None = the command line; `hooks` (see Hooks) only from the program window."""
    argv = dropped_video(sys.argv[1:] if argv is None else list(argv))   # contract 15: a dropped video plays in 360
    if argv[:1] == ['--bind-winusb']:    # the hidden elevated copy: result goes to its file, no console (as 1.5.0)
        raise SystemExit(bind_winusb_elevated(argv[1:]))
    if hooks is None:                    # the command line; the window's own session passes its hooks
        if window_start(argv):           # train GUI decision 2: the window is the default start on Windows
            import gui
            raise SystemExit(gui.launch([a for a in argv if a != GUI_FLAG]))   # before the console, log, guard, USB, adb
        cli_console()                    # every console-path run, as the 1.5.0 console build had one
    unknown = check_argv(argv)
    if unknown is not None:
        say(usage())
        if unknown == PROBE_FLAG_ARG and BRIDGE_FLAG in argv:
            raise SystemExit('--bridge-probe cannot be combined with --restore-usb or --selfcheck: '
                             'nothing was started')
        raise SystemExit(f'unknown option {unknown!r}: nothing was started')
    if '--help' in argv or '-h' in argv:
        say(usage())
        return
    if GUI_FLAG in argv:                 # from the command line only next to --cli (window_start opens the rest)
        if CLI_FLAG in argv:
            raise SystemExit('--gui and --cli cannot be combined: nothing was started')
        import gui
        raise SystemExit(gui.launch([a for a in argv if a != GUI_FLAG]))   # before the log, guard, USB, adb
    import notices
    if '--about' in argv:
        say(notice(notices.ABOUT) or f'Shramko Goggles Link {__version__}, AGPL-3.0-or-later. Source: {ISSUES[:-7]}')
        return
    if '--goggles' in argv:
        k = argv.index('--goggles')
        if k + 1 >= len(argv):
            raise SystemExit('--goggles needs the USB name of the goggles (see --selfcheck)')
        os.environ['SHRAMKO_GOGGLES'] = argv[k + 1]     # read by winpnp.pick_device / Goggles.open
    start_log()
    if '--version' in argv:
        say(__version__)
        return
    mixed = [a for a in argv if BRIDGE_FLAG in argv and a.partition('=')[0] in NOT_WITH_BRIDGE]
    if mixed:                            # int pr73: the 360 player / 360 site are not on the Goggles 2 path
        raise SystemExit(f'{mixed[0].partition("=")[0]} cannot be combined with {BRIDGE_FLAG}: nothing was started')
    options = stream_options(argv)       # a missing value stops here, before anything is started
    probe = latprobe_options(argv, options)   # contract 14: a wrong probe value stops here too


    def sender_checks():
        """The sender's own parse of the stream options, before any goggles contact (t2-w r2 M1, r1 M1,
        contract 15). Not on the bridge path: there the picture is not the sender's, and its values
        (--capture=gfxcapture, --encoder=nvenc, --fps=100) are checked by bridge_goggles2.check_settings;
        once a Goggles 3 turned up and the 1.3.1 path continues, this runs before that path's goggles contact."""
        parsed = sender_args(argv, options)
        monitor_option(argv, options, parsed)   # an unknown --monitor stops here, before the goggles
        return parsed, play360_option(parsed)   # no file / not a 360 video stops here, before the goggles

    bridge_run = BRIDGE_FLAG in argv and os.name == 'nt' and '--scan-report' not in argv and '--uninstall' not in argv
    checked = play360_info = None
    if not bridge_run:
        checked, play360_info = sender_checks()
    display_check_at_start(argv)         # web360 L5: a mode left by a killed 360 session comes back (any mode)
    if any(f in argv for f in REPORT_FLAGS):   # contract 9: no USB, no adb, no goggles, no elevation
        if '--tune-full' in argv:        # it starts measuring ffmpeg runs: one copy per PC first
            take_instance_guard(argv) if hooks is None else hooks.instance_guard(argv)
        import eyepiece_pc
        args = eyepiece_pc.parse_args(['--source', 'desktop', '--quiet'] + options)
        raise SystemExit(eyepiece_pc.tuning_report(args, out=say) or 0)
    take_instance_guard(argv) if hooks is None else hooks.instance_guard(argv)   # one copy per PC: before any USB
    if N3_REPORT_FLAG in argv:          # lane n3-a: no service mode, no DUML, no USB write; reads over adb only
        if hooks is None:
            raise SystemExit(n3_report_mode())
        raise SystemExit(n3_report_mode(ask=hooks.ask, offer=False))   # the window: its consent, no console offer
    if '--restore-usb' in argv:
        raise SystemExit(restore_usb())
    if '--selfcheck' in argv:
        raise SystemExit(selfcheck(bridge=True) if BRIDGE_FLAG in argv else selfcheck())   # no flag: c7a3d50 call
    if '--scan-report' not in argv and '--uninstall' not in argv:
        options = tune_before_goggles(options)   # review bb r1 M1: measure before any goggles contact

    notice_shown = False
    if bridge_run:
        bridge_import_stop()             # module missing or broken: the "not available" text, no notice, no wait
        show_start_notice()              # printed before any packet or write to goggles; asks nothing
        feedback_start()                 # int pr73: once, right after the one notice (as on the 1.3.1 path)
        notice_shown = True             # also: the update check below already ran (m1: once per start)
        update_check_at_start(argv)      # contract 6, hook 1: a stream start
        if bridge_path(argv):            # Goggles 2 / Integra: streamed on the bridge path (or refused)
            return
        # a Goggles 3 is on USB: the 1.3.1 path below, unchanged (plan: "Goggles 3 on USB: the 1.3.1 path")
        checked, play360_info = sender_checks()   # the sender's parse, as without the flag
    if '--bridge-probe' in argv:         # t4-c r1 B1: the probe flag never reaches the 1.3.1 path (any reason)
        log_only('bridge probe: not on the bridge path, nothing done')
        raise Fatal('--bridge-probe runs only on the DJI Goggles 2 / Goggles Integra path (Windows, without '
                    '--scan-report or --uninstall).\n  Nothing was sent to the goggles.')

    import deploy_goggles3 as deploy
    import eyepiece_pc

    if not notice_shown:
        show_start_notice()              # printed before any packet or write to goggles; asks nothing
        feedback_start()                 # d1.3: run.state, (d) line, queue flush, key thread; never blocks
    if not notice_shown and '--scan-report' not in argv and '--uninstall' not in argv:
        update_check_at_start(argv)      # contract 6, hook 1: plain stream start only
    if os.name == 'nt':
        try:
            import ctypes
            ctypes.windll.kernel32.SetConsoleTitleW('Shramko Goggles Link %s' % __version__)
            quick_edit_off(ctypes.windll.kernel32)
        except Exception:  # noqa: BLE001
            pass
    log_only(environment_report())
    adb = deploy.Adb(deploy.find_adb())
    FB['adb'] = adb                      # d2: read only by goggles_end_state() in run(), after main() returned
    if '--scan-report' in argv:         # read-only SELinux report for volunteers: never writes
        reach_service_mode(adb)
        deploy.scan_report(adb, log=say)
        say('Nothing was changed on the goggles. Send the lines above and the report file named below.')
        return
    import deadman                       # window closed / log-off / shutdown: tell the goggles to stop (t1-d)
    if hooks is None:
        deadman.install(adb, active=lambda: deadman.session_active(deploy.SESSION), log=log_only)
    else:                                # train GUI K1: this thread (the window's session) feeds the keep-alive
        import threading
        deadman.install(adb, active=lambda: deadman.session_active(deploy.SESSION), log=log_only,
                        owner=threading.current_thread())
    if '--uninstall' in argv:            # remove our files from the goggles; the rest resets on power-off
        reach_service_mode(adb)
        say('Service mode is on. Removing the receiver files from the goggles...')
        try:
            deploy.uninstall(adb, log=say)
        except deploy.SelinuxWriteMismatch as e:
            import notices
            raise Fatal(f'Uninstall stopped for safety: {e}\n'
                        f'{notices.RECOVERY or "  Switch the goggles off and on."}') from e
        except deploy.TmpRefused as e:               # t3-c H8: the first upload refused; this run installed nothing
            raise Fatal(deploy.UNINSTALL_TMP_REFUSED_TEXT.format(summary=e.summary)) from e
        return
    if BUTTONS_FLAG in argv:            # lane b2: one calm line, stream start only
        import notices
        say(notices.BUTTONS_EXPERIMENTAL.replace('{issues}', ISSUES).rstrip())
        log_only('goggles buttons: on (--goggles-buttons, bridge -b)')
    # --analog (route 3 of shramko-analog-fpv-link): feed a 5.8 GHz analog receiver / AV-to-USB capture
    # device instead of the PC screen. A plain video feed, so no head tracking.
    if '--analog' in argv:
        stream_args = ['--source', 'analog', '--keyframe-seconds', '1', '--quiet']
    else:
        stream_args = ['--source', 'desktop', '--keyframe-seconds', '1', '--headtrack', '--quiet']
    stream_args += options
    args = eyepiece_pc.parse_args(stream_args)
    args.play360_info = play360_info     # contract 15: the sender does not probe the file again
    FB['play360'] = bool(getattr(args, 'play360', None))   # d1.3: the 360 player reads the keys during its stream
    state = {'n': 0}
    if probe:                            # the sender runs in this process: GGL_LATPROBE_SESSION reaches it as set
        log_only('latency probe: stops %g s after the picture, run folder %s, session %s'
                 % (probe[0], probe[1], os.environ.get(LATPROBE_SESSION_ENV) or '(none: %s not set)'
                    % LATPROBE_SESSION_ENV))

    def on_stats(line):
        state['n'] += 1
        if deadman.stats_progress(line):      # t3-b: a stats line with a flat `shown` is not progress (#76)
            _progress()
        console_status(line, mark=False)
        if state['n'] % 10 == 1 or not plain_stats_line(line):   # d1.3: event lines always reach the log
            log_only(line, mark=False)

    def on_picture(capture, encoder, fps, stats):
        sampler_start()                  # d1.3: foreground sampler with the stream, memory only
        say()
        what = 'your analog video' if args.source == 'analog' else 'your screen'
        say('READY: the goggles are showing %s (%d frames on their display so far).' % (what, stats['shown']))
        say(READY_STOP_BUTTONS if BUTTONS_FLAG in argv else READY_STOP)
        say()
        log_only('picture confirmed: %s + %s at %d fps' % (capture, encoder, fps))
        if probe and not state.get('probe_clock'):
            # contract 14: N s of picture from here; the sender's loop then ends with 'probe done' and returns
            # normally, so its on_stop and this main()'s finally do the same checked stop as Ctrl+C
            state['probe_clock'] = True
            args.latprobe_deadline = time.monotonic() + probe[0]
            log_only('latency probe: the picture is up, stopping in %g s' % probe[0])

    args.on_stats = on_stats
    args.on_picture = on_picture
    args.on_goggles_log = lambda line: log_only('[goggles] ' + line, mark=not deadman.in_picture_retry())
    args.on_progress = _progress                                         # quiet steps keep the keep-alive going
    def stop_once():
        """Contract 3 stop hook; also the launcher's own finally, so quitting never depends on the
        sender calling on_stop. Does nothing when nothing of ours runs and SELinux was not written."""
        if (deploy.SESSION.get('receiver_started') or deploy.SESSION.get('selinux_wrote')
                or deploy.SESSION.get('unrestorable')):
            FB['stop_open'] = True       # R2-m2 (b): a Ctrl+C inside the checked stop leaves it True
            deploy.stop_receiver(adb, log=log_only,                    # RECOVERY reaches the console
                                 warn=lambda text: stop_warn(deploy, text))
            FB['stop_open'] = False

    args.on_stop = stop_once                                             # contract 3
    args.health_probe = lambda: deploy.read_health(adb)                  # contract 2
    try:
        if hooks is None:
            stream_rounds(argv, adb, args, deploy, eyepiece_pc)
        else:
            hooks.stream(argv, adb, args, deploy, eyepiece_pc)   # the window: same rounds, its pushes chained
    finally:
        stop_once()
        sampler_stop()                   # d1.3: after the stop, never before it
        # web360: the browser never outlives the program (a fatal error, --once or Back after a lost connection)
        eyepiece_pc.web360_stop(args)


TMP_REFUSED_LATER = ('  An earlier round of this run installed the receiver and changed SELinux; this round '
                     'added nothing.')


def tmp_refused_text(deploy, e, rounds):
    """d0 review m1: "this run installed nothing" only when this process installed nothing (round 1)."""
    text = deploy.TMP_REFUSED_TEXT.format(summary=e.summary)
    if rounds <= 1:
        return text
    lines = [ln for ln in text.split('\n') if 'installed nothing' not in ln and 'were not touched' not in ln]
    lines.insert(1, TMP_REFUSED_LATER)
    return '\n'.join(lines)


def stream_rounds(argv, adb, args, deploy, eyepiece_pc, hooks=None):
    """Deploy and stream until the user quits; redeploys after the goggles come back. `hooks` (the program
    window's, see Hooks) takes the park points; None = the console."""
    park = park_if_deadman_stopping if hooks is None else hooks.park
    rounds = 0
    buttons = BUTTONS_FLAG in argv       # without it: bridge without -b, Back never ends the program (as 1.3.0)
    while True:
        park()                           # review 21 m1: no new round after dead-man fired (only --web360 sets it)
        rounds += 1
        set_phase('setup')               # d1.3: R previews the log; a key never marks during setup
        reach_service_mode(adb, first=(rounds == 1))
        if rounds == 1:
            import device_profiles
            remember_device(device_profiles.lookup('zv902').name)   # contract 6, hook 2: Goggles 3 confirmed
        say('Service mode is on. Installing the receiver in the goggles...')
        try:
            if buttons:
                deploy.deploy(adb, log=log_only, warn=say, buttons=True)
            else:
                deploy.deploy(adb, log=log_only, warn=say)              # the 1.3.0 call
        except deploy.SelinuxWriteMismatch as e:     # never retried: no second /dev/mem write
            import notices
            raise Fatal(f'Setting up the receiver stopped for safety: {e}\n'
                        f'{notices.RECOVERY or "  Switch the goggles off and on."}') from e
        except deploy.TmpRefused as e:               # t3-c H8: never retried (no second read set); stop_once runs
            raise Fatal(tmp_refused_text(deploy, e, rounds)) from e
        except (RuntimeError, SystemExit) as e:
            park()                       # review 21 m1: no adb query after dead-man fired
            if not adb.find_goggles() and rounds < 5:
                say('The goggles went away during setup. Starting over...')
                time.sleep(2)
                continue
            raise Fatal('Setting up the receiver in the goggles failed: %s\n'
                        '  Switch the goggles off and on, connect them again and run this program again.\n'
                        '  If it repeats, send us the report file named below - it has the firmware version.' % e)
        if buttons and rounds > 1:       # the cable came back: the new bridge took the buttons again
            say('The receiver on the goggles holds the goggles buttons again (--goggles-buttons).')
        say('Receiver is running. Starting the picture...')
        set_phase('stream')              # d1.3: a key now only marks the log (c)
        import deadman
        deadman.reset_stats_progress()   # t3-b r3 R1: a run that ended in RETRY does not leave RETRY to this one
        try:
            eyepiece_pc.run(args, log=lambda text='': say(text, mark=not deadman.in_picture_retry()))
            return
        except eyepiece_pc.GogglesLost as e:
            park()                       # review 21 m1: no back-stop adb check after dead-man fired
            if buttons and ended_on_goggles(deploy, adb):   # contract 2: Back on the goggles = a normal stop
                import notices
                say()
                say((getattr(notices, 'BACK_STOPPED', '') or BACK_STOPPED_TEXT).rstrip())
                return                                   # main()'s finally: stop_once() does the checked stop
            say()
            say('The connection to the goggles ended (%s).' % e)
            if '--once' in argv or getattr(args, 'latprobe', 0):   # a probe never measures a second connection
                return
            say('Leave this window open: the picture comes back by itself when the goggles are there again.')
            time.sleep(3)
        except eyepiece_pc.PictureStopped as e:   # t3-b (#76): measured: the goggles stopped showing frames
            raise Fatal(str(e))                   # no "could not encode", no reconnect, no redeploy; stop_once runs
        except eyepiece_pc.StreamError as e:
            if getattr(args, 'play360', None):     # review t5a-s5 m4: the 360 player's own failure text
                raise Fatal('%s\n  The 360 player stopped on this PC. Try another video file, or update the graphics driver and run this program again.'
                            % e)
            raise Fatal('%s\n  This PC could not encode the screen. Update the graphics driver and run this '
                        'program again.' % e)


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


# ---------------------------------------------------------------------------------------------
# Report a problem straight from the program (lane t3-d, d1.3; core in orchestrator/feedback.py)
# ---------------------------------------------------------------------------------------------

OFFER_ERROR = 'Something went wrong. Press R to see what a report would contain, or Enter to close.'
OFFER_TROUBLE = ('This run had trouble (%s). Press R to see what a report would contain, or Enter to close.')
UNCLEAN_LINE = {'unclean': 'The last run did not end cleanly.', 'trouble': 'The last run had trouble.'}
UNCLEAN_TAIL = ' Press R now to see what a report about it would contain; nothing is sent unless you press S.'
OFFER_KEYS = 'Keys: 1-5 tick or untick a group, N add a note or an e-mail, S send, Enter close.'
KEYS_EARLY = 'Keys: 1-4 tick or untick a group, S send, R show it again. The program goes on meanwhile.'
REPORT_URL = ''          # '' = feedback.ENDPOINT; tests set a local address
FB = {'phase': 'setup', 'state': None, 'prev': None, 'keys': None, 'sampler': None, 'samples': [], 'report': None,
      'play360': False, 'receiver_left': False, 'stop_unfinished': False, 'stop_open': False, 'adb': None,
      'end_state': None}


def set_phase(phase):
    """ADV-19 B3: `setup` / `stream` / `ended`; the key thread and (d2) the goggles reads follow it."""
    FB['phase'] = phase
    fb = sys.modules.get('feedback')
    if fb is not None:
        fb.PHASE = phase


def _console(text=''):
    """Window only, never the run log: report summaries name group 4 values, which must not reach group 1."""
    out = LOG['console'] or sys.stdout
    try:
        out.write(text + '\n')
        out.flush()
    except Exception:  # noqa: BLE001
        pass


def _stdin_is_console():
    if os.name != 'nt':
        return False
    try:
        import ctypes
        k = ctypes.windll.kernel32
        mode = ctypes.c_uint32()
        return bool(k.GetConsoleMode(k.GetStdHandle(-10), ctypes.byref(mode)))
    except Exception:  # noqa: BLE001
        return False


def _open_file(path):
    try:
        os.startfile(str(path))           # Notepad or the person's text viewer
    except Exception:  # noqa: BLE001
        _console('Open it with any text editor: %s' % path)


class KeyReader:
    """ADV-19 B1: keys without taking Ctrl+C away. Polls `kbhit()` every 0.1 s and calls `getwch()` only when a key
    waits (a thread parked in `getwch` turns off processed input: Ctrl+C would arrive as '\\x03' and stop nothing).
    A '\\x03' read anyway is handed to the main thread as KeyboardInterrupt. No thread without a console stdin."""
    POLL_S = 0.1

    def __init__(self, on_key, kb=None, interrupt=None, active=lambda: True):
        import _thread
        import threading
        self.on_key, self.kb, self.active = on_key, kb, active
        self.interrupt = interrupt or _thread.interrupt_main
        self.stop_event = threading.Event()
        self.thread = None

    def start(self):
        if self.kb is None:
            if not _stdin_is_console():
                return False
            import msvcrt
            self.kb = msvcrt
        import threading
        self.thread = threading.Thread(target=self.loop, name='shramko-keys', daemon=True)
        self.thread.start()
        return True

    def loop(self):
        while not self.stop_event.is_set():
            try:
                if not self.active() or not self.kb.kbhit():
                    self.stop_event.wait(self.POLL_S)
                    continue
                ch = self.kb.getwch()
                if ch in ('\x00', '\xe0') and self.kb.kbhit():
                    self.kb.getwch()             # second half of an arrow or function key
                    continue
            except Exception:  # noqa: BLE001
                return
            if ch == '\x03':
                if FB.get('phase') != 'ended':
                    self.interrupt()
                continue
            try:
                self.on_key(ch)
            except Exception:  # noqa: BLE001
                pass

    def stop(self, timeout=0.5):
        self.stop_event.set()
        if self.thread is not None:
            self.thread.join(timeout)


def report_build(trigger, log_path, exit_class='', argv=None):
    """A feedback.Report on a run log; log lines only, no goggles read (d2 adds them in run() after main()).
    `argv`: the options the report records; None = this process's command line (the console). The program window
    passes the session's options (its own command line is `--gui`)."""
    import feedback
    rows = []
    try:
        import timeline
        tl = timeline.build(feedback.read_log_lines(log_path))
        rows = tl['intervals'] + tl['events']
    except Exception:  # noqa: BLE001
        pass
    samples = list(FB['samples'] or ())
    sampler = FB['sampler']
    if sampler is not None and not samples:
        samples = sampler.snapshot()
    facts, fg = {}, []
    if samples:
        import foreground
        s = foreground.summarise(samples)
        facts = {'displayModes': s['modes'], 'gpuTempMaxC': s['gpu_temp_max_c'], 'gpuLoadMaxPct': s['gpu_load_max_pct']}
        fg = [{'t': '' if x.get('t_s') is None else '%.0f' % x['t_s'], 'exe': x.get('exe') or '',
               'fullscreen': x.get('fullscreen')} for x in samples]
    es = FB.get('end_state') if exit_class != 'previous run' else None     # d2: this run's reads only
    goggles = dict(es['goggles'], endState=es['status']) if es else None
    bundle = feedback.collect(log_path, trigger, release=__version__, run_state=FB['state'], prev=FB['prev'],
                              argv=sys.argv[1:] if argv is None else [str(a) for a in argv],
                              exit_class=exit_class, timeline=rows, facts=facts, foreground=fg, goggles=goggles,
                              watchdog=es['watchdog'] if es else None)
    return feedback.Report(bundle)


def report_show(rep, keys=OFFER_KEYS):
    """Every change writes a NEW preview file and opens it (ADV-19 M6); the window shows what S sends."""
    import feedback
    path = rep.write_preview()
    _console()
    for line in rep.console_lines():
        _console(line)
    _console('The exact text is in this file (it opens now): %s' % path)
    _console('S sends exactly this file, SHA-256 %s' % feedback.sha256(path.read_bytes()))
    _console(keys)
    _open_file(path)


def report_send(rep):
    import feedback
    res = feedback.send(rep.last_path, release=__version__, url=REPORT_URL or feedback.ENDPOINT,
                        test=os.environ.get('SHRAMKO_REPORT_TEST') == '1', log=lambda s: log_only(s, mark=False))
    _console(res.text)
    return res


def on_key(ch):
    """Key thread (c): during a stream a key only marks the log; before a stream R opens the preview."""
    if FB.get('phase') == 'stream':
        stamp = time.strftime('%H:%M:%S')
        log_only('user mark %s' % stamp, mark=False)          # nothing goes to the goggles; the stream is untouched
        _console('\nNoted (user mark %s). The picture goes on; a report at the end shows this moment.' % stamp)
        return
    if FB.get('phase') != 'setup' or not LOG['path']:
        return
    c = ch.lower()
    rep = FB['report']
    if c == 'r':
        prev = FB['prev']
        rep = FB['report'] = (report_build(prev[0], prev[1], 'previous run') if prev
                              else report_build('user', LOG['path'], 'running'))
        report_show(rep, KEYS_EARLY)
    elif rep is not None and c in '1234':
        rep.toggle(int(c))
        report_show(rep, KEYS_EARLY)
    elif rep is not None and c == 's' and rep.last_path:
        report_send(rep)
        FB['report'] = None


def feedback_start():
    """(d), after show_start_notice: run.state, the one line about an unclean last run, old previews, the queue
    flush in a daemon thread, the key thread. Never blocks the start, never raises."""
    if not LOG['path']:
        return
    try:
        import feedback
        set_phase('setup')
        rs = feedback.RunState()
        prev = rs.previous()
        rs.running(LOG['path'])
        FB['state'] = rs
        if prev:
            FB['prev'] = prev
            rs.mark_offered(prev[1])
            say(UNCLEAN_LINE.get(prev[0], UNCLEAN_LINE['unclean']) + UNCLEAN_TAIL)
        feedback.cleanup_previews()
        feedback.queue_flush_async(release=__version__, url=REPORT_URL or feedback.ENDPOINT,
                                   log=lambda s: log_only(s, mark=False))
        keys = KeyReader(on_key, active=lambda: not (FB.get('phase') == 'stream' and FB['play360']))
        if keys.start():
            FB['keys'] = keys
    except Exception as e:  # noqa: BLE001
        log_only('report: start step failed: %s' % type(e).__name__, mark=False)


def keys_stop():
    """Before any offer or input(): the key thread ends (ADV-19 B1)."""
    keys, FB['keys'] = FB['keys'], None
    if keys is not None:
        keys.stop()


def sampler_start():
    """Foreground sampler with the stream (its data only in memory, only into group 4 and technical G2 facts)."""
    if not LOG['path'] or FB['sampler'] is not None:
        return
    try:
        import foreground
        FB['sampler'] = foreground.Sampler()
        FB['sampler'].start()
    except Exception:  # noqa: BLE001
        FB['sampler'] = None


def sampler_stop():
    s = FB['sampler']
    if s is not None:
        FB['samples'] = s.snapshot()
        s.stop()


def stop_warn(deploy, text):
    """The stop's console warnings. R20-D1: 'the receiver did not end' in a report comes only from this run's own
    stop verdict (the exact BRIDGE_LEFT / BUTTONS_HELD text the stop passes here), never from a text match."""
    if text in (deploy.BRIDGE_LEFT, deploy.BUTTONS_HELD):
        FB['receiver_left'] = True
    elif _is_recovery(text):              # R2-m2 (a): a RECOVERY line from the stop: the stop did not finish
        FB['stop_unfinished'] = True
    say(text)


def _is_recovery(text):
    """True for a line built by deploy's `_recovery` (text + the RECOVERY steps)."""
    try:
        import notices
        tail = notices.RECOVERY or 'Power the goggles off and on.'
    except Exception:  # noqa: BLE001
        tail = 'Power the goggles off and on.'
    return isinstance(text, str) and text.rstrip().endswith(tail.rstrip())


def stop_trouble():
    """run.state reasons from this run's own stop (R20-D1, R2-m2), before any log parsing."""
    out = ['receiver'] if FB.get('receiver_left') else []
    if FB.get('stop_unfinished') or FB.get('stop_open'):
        out.append('stop')
    return out


def trouble_reasons(log_path):
    """(b): restarts over 3 in 10 min, a lost connection with a reconnect, a failed step-down, `picture stopped`,
    a receiver that did not end. R20-D1: a reason about the goggles' state comes only from this run's own stop
    verdict (FB['receiver_left']); log lines are matched by the start of a sender/launcher event line, never by a
    phrase that a notice, a help text, a path or a quoted earlier log can also contain."""
    try:
        import feedback
        import timeline
        lines = feedback.read_log_lines(log_path)
        tl = timeline.build(lines)
    except Exception:  # noqa: BLE001
        return ['the receiver did not end'] if FB.get('receiver_left') else []
    out = []
    kinds = tl['summary']['events_by_kind']
    if kinds.get('picture_stopped'):
        out.append('the picture stopped')
    times = sorted(e['t_s'] for e in tl['events'] if e['kind'] in ('restart', 'capture_restart'))
    if any(times[k + 3] - times[k] <= 600 for k in range(len(times) - 3)):
        out.append('%d restarts' % len(times))
    lost = [k for k, ln in enumerate(lines) if ln.startswith('The connection to the goggles ended')]
    if lost and any(ln.startswith('Receiver is running') for ln in lines[lost[0]:]):
        out.append('the connection was lost')
    if any(ln.lstrip().startswith('autotune step-down failed') for ln in lines):
        out.append('a step-down failed')
    if FB.get('receiver_left'):
        out.append('the receiver did not end')
    if FB.get('stop_unfinished') or FB.get('stop_open'):
        out.append('the stop did not finish')      # R2-m2: neutral, never "the receiver did not end"
    return out


def feedback_end(code, trouble):
    rs = FB['state']
    if rs is None:
        return
    if code or trouble:
        rs.trouble(LOG['path'])
    else:
        rs.clean()


def _offer_key():
    if _stdin_is_console():
        import msvcrt
        ch = msvcrt.getwch()
        if ch in ('\x00', '\xe0'):
            msvcrt.getwch()
            return ''
        return ch
    return (input() or '\r')[:1]


READS_LINE = "Reading the goggles' end state for the report (read-only, at most 30 s)..."


def goggles_end_state():
    """d2: the read-only end-state reads, only when an offer follows (an error exit or a run with trouble).
    run.state and the stop's lines are final before this; a refusal, a hang or a Ctrl+C here changes neither,
    it only leaves group 3 without the reads. Only the status word reaches the run log, never a read's text."""
    adb = FB.get('adb')
    if adb is None:
        return
    import feedback
    try:
        es = feedback.end_state(adb, on_begin=lambda: _console(READS_LINE))
    except KeyboardInterrupt:
        log_only('report: goggles reads stopped by Ctrl+C', mark=False)
        return
    except Exception as e:  # noqa: BLE001
        log_only('report: goggles reads failed: %s' % type(e).__name__, mark=False)
        return
    FB['end_state'] = es
    log_only('report: goggles end state %s (%d reads)' % (es['status'], len(es['sent'])), mark=False)


def report_offer(trigger, line, exit_class):
    """(a), (b): after main() returned, so after stop_once and its verdict lines (ADV-19 B3). Waits for a key.
    True when the person closed it (a key, Ctrl+C, S), False when the offer itself failed."""
    say(line)
    rep = None
    while True:
        try:
            c = _offer_key().lower()
        except (EOFError, KeyboardInterrupt):
            return True
        if c in ('\r', '\n', '\x03', '\x1b'):
            return True
        try:
            if c == 'r':
                rep = rep or report_build(trigger, LOG['path'], exit_class)
                report_show(rep)
            elif rep is not None and c in '12345':
                rep.toggle(int(c))
                report_show(rep)
            elif rep is not None and c == 'n':
                note = input('Note (one line, Enter to skip): ')
                contact = input('E-mail for an answer (Enter to skip): ')
                rep.set_note(note, contact)
                report_show(rep)
            elif rep is not None and c == 's' and rep.last_path:
                report_send(rep)
                return True
        except (EOFError, KeyboardInterrupt):
            return True
        except Exception as e:  # noqa: BLE001
            log_only('report: %s' % type(e).__name__, mark=False)
            return False            # R20-R2: not closed by the person; the caller still waits for a key


N3_OFFER = ('The N3 report is saved on this PC. Press R to see what a report to us would contain (nothing is sent '
            'unless you press S), or Enter to close.')


def n3_report_mode(ask=None, offer=True):
    """--experimental-n3-report (lane n3-a): identity from the USB list, consent, then only the read-only whitelist
    of orchestrator/n3_report.py over an adb connection that already exists. Then the t3-d offer, off unless R/S.
    `ask` None = input() (the console); the program window passes its hook and offer=False (no console prompt)."""
    import n3_report

    def make_adb():
        import deploy_goggles3 as deploy
        return deploy.Adb(deploy.find_adb())

    rc, path = n3_report.run(n3_report.usb_devices(), make_adb, input if ask is None else ask, say, __version__)
    if offer and path and LOG['path'] and _stdin_is_console():
        report_offer('user', N3_OFFER, 'n3 report')
    return rc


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
    # R20-S1: main() returned, so the goggles are stopped. A second Ctrl+C from here never escapes run(), and
    # run.state is final (from the stop's own verdict) before any log parsing; no step waits longer than before.
    for step in (keys_stop,                # d1.3: the key thread ends before any offer or input()
                 lambda: set_phase('ended'),
                 lambda: feedback_end(code, stop_trouble())):
        try:
            step()
        except KeyboardInterrupt:
            pass
    try:
        _run_end(code)
    except KeyboardInterrupt:
        pass
    return code


def _run_end(code):
    """run() after main() and the final run.state: the bundled adb, (b) reasons, the offers. The caller absorbs a
    second Ctrl+C here (R20-S1)."""
    trouble = trouble_reasons(LOG['path']) if LOG['path'] and FB['state'] is not None else []
    if trouble and not code:
        feedback_end(code, trouble)
    offer = (LOG['path'] and FB['state'] is not None and sys.argv[1:2] != ['--bind-winusb']
             and _stdin_is_console())
    if offer and (code or trouble) and code != SECOND_COPY_RC:
        goggles_end_state()          # d2: main thread, after main() returned, BEFORE _stop_bundled_adb (ADV-19 B3)
    _stop_bundled_adb()
    closed = False
    if code == SECOND_COPY_RC and sys.argv[1:2] != ['--bind-winusb']:
        # contract 5: nothing went wrong here; no report hint, nothing to press; an own window closes by itself
        closed = True
        if _console_read():
            try:
                time.sleep(10)
            except KeyboardInterrupt:
                pass
    elif code and sys.argv[1:2] != ['--bind-winusb']:
        if LOG['path']:
            say('\nA report of this run was saved here:\n  %s' % LOG['path'])
            if offer:
                closed = report_offer('error', OFFER_ERROR, 'error')   # (a): Enter closes; replaces the line below
            else:
                say('If it keeps happening, send that file to us: %s' % ISSUES)
        if _console_read() and not closed:      # R20-R2: never closes without a key, whatever the offer did
            _press_enter()
        closed = True
    elif trouble and offer:
        closed = report_offer('trouble', OFFER_TROUBLE % ', '.join(trouble), 'stopped')    # (b)
    if not closed and CONSOLE['state'] == 'allocated' and CONSOLE['stdout'] and sys.argv[1:2] != ['--bind-winusb']:
        _press_enter()      # train GUI decision 2: a console this run allocated does not vanish before it is read


def _press_enter():
    try:
        input('\nPress Enter to close this window...')
    except (EOFError, KeyboardInterrupt):
        pass


def _console_read():
    """The run's end may wait in this console: the program's own console window showing its output. A console this
    run allocated (cli_console) counts only when stdout shows there: a caller's `> file` (G7 `--selfcheck > log`)
    never waits for a key."""
    if CONSOLE['state'] == 'allocated':
        return CONSOLE['stdout']
    return _owns_console()


if __name__ == '__main__':
    # first: in the frozen build the OpenGL check process (play360_gl_ready) starts this same exe; there
    # freeze_support() runs the check and exits, so the child never reaches run() (no launcher, no goggles)
    import multiprocessing
    multiprocessing.freeze_support()
    sys.exit(run())
