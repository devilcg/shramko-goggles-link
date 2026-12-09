"""eyepiece-pc: stream the Windows desktop into DJI Goggles 3 (Eyepiece receiver).

Screen capture -> H.264 1080p -> Annex-B access units -> Eyepiece protocol over TCP
(adb-forwarded to the goggles). Head pose coming back is forwarded to opentrack (UDP 4242).

It works on any PC, not only on the one it was written on:
  - the encoder is picked by trying them for real: NVIDIA (h264_nvenc), AMD (h264_amf),
    Intel (h264_qsv), then software x264 which needs no particular graphics card;
  - the screen grabber is picked the same way: Desktop Duplication (ddagrab), then GDI;
  - a choice only counts once the goggles report frames on their display; if they do not,
    the next encoder is tried;
  - when the capture stops (resolution change, a game taking the screen, the lock screen)
    the stream is started again instead of ending.

Usage:
    python eyepiece_pc.py                      # desktop -> 127.0.0.1:42420
    python eyepiece_pc.py --source test        # synthetic moving pattern
    python eyepiece_pc.py --encoder libx264 --capture gdigrab

Part of Shramko Goggles Link (AGPL-3.0-or-later).
"""
import argparse
import dataclasses
import json
import os
import re
import shutil
import socket
import struct
import subprocess
import sys
import threading
import time
from collections import OrderedDict, deque
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parent.parent / 'orchestrator'))
import ep_protocol as ep  # noqa: E402
from annexb import SIZE_FORMAT, AccessUnitSplitter, PtsClock, SizeLines, is_idr, nal_types, strip_filler  # noqa: E402
from flvdemux import FlvDemuxer, NativeDemuxer  # noqa: E402
import latency  # noqa: E402
from capture_base import ProbeContext  # noqa: E402
from capture_win import WindowsBackend  # noqa: E402
from vr360.backend import PIPE360, RENDER_CLOCK, Pipe360Backend, RenderPts  # noqa: E402  (contract 15)

FOV360_MIN, FOV360_MAX = 30.0, 110.0   # as vr360.player FOV_MIN/FOV_MAX (that module loads only with --play360)
# web360: lane t3-a stage 4; as web360.session VIEW_LIMITS and DEFAULT_VIEW_DEG (that package loads only with --web360)
WEB360_VIEW_MIN, WEB360_VIEW_MAX, WEB360_VIEW_DEFAULT = 20.0, 120.0, 70.0
WEB360_FACTORY = None   # web360: None = web360.session.Web360Session; tests put a fake class here
PREDICT360_MAX_MS = 200
PREDICT360_DEFAULT_MS = 50.0           # --predict360-ms auto before the session has a measured latency
from _paths import bundled_exe  # noqa: E402
from health import IDLE_TEXT, THUMB_H, THUMB_W, HealthMonitor, IdleWatch, make_pause_frame  # noqa: E402

WIDTH, HEIGHT = 1920, 1080
IS_MAC = sys.platform == 'darwin'
IS_LINUX = sys.platform.startswith('linux')
# t3-ci: the 360 site mode (--web360) is built and checked on Windows only (display modes, console handlers, finding
# our browser's processes); elsewhere it is refused with one line before anything starts. Tests of its logic set it.
WEB360_OS = sys.platform == 'win32'
ALL_ENCODERS = ['h264_nvenc', 'h264_amf', 'h264_qsv', 'h264_vaapi', 'h264_videotoolbox', 'libx264']
# L5: Wayland through the desktop's ScreenCast portal, Linux only and opt-in. Its module capture_pipewire is imported
# only on the Linux paths (as world_screen for --world), so the Windows build does not carry it.
PIPEWIRE = 'pipewire'
ALL_CAPTURES = ['ddagrab', 'gdigrab', 'avfoundation', 'x11grab', PIPEWIRE]
# macOS: Apple's hardware encoder (VideoToolbox) first, then the processor. Screen via AVFoundation.
if IS_MAC:
    ENCODERS = ['h264_videotoolbox', 'libx264']
elif IS_LINUX:
    ENCODERS = ['h264_nvenc', 'h264_vaapi', 'h264_qsv', 'libx264']
else:
    ENCODERS = ['h264_nvenc', 'h264_amf', 'h264_qsv', 'libx264']
ENCODER_NAMES = {'h264_nvenc': 'NVIDIA', 'h264_amf': 'AMD', 'h264_qsv': 'Intel',
                 'h264_videotoolbox': 'Apple VideoToolbox', 'h264_vaapi': 'VAAPI (Intel/AMD)', 'libx264': 'processor (x264)'}
CAPTURES = ['avfoundation'] if IS_MAC else ['x11grab'] if IS_LINUX else ['ddagrab', 'gdigrab']
SOFTWARE_FPS = 50          # x264 on the processor: 50 divides the ~100 Hz panel evenly and is what most PCs keep up with
ALLOWED_FPS = (50, 100)    # the panel runs about 100 Hz: only 50 and 100 divide it evenly
# route 3 of shramko-analog-fpv-link: the analog capture device for --source analog, chosen once in _run()
# and read by encoder_command (one input per process, so a module value rather than threaded through probes).
ANALOG_DEVICE = None


def normalize_fps(fps):
    """Map any old --fps value to an allowed one. Returns (fps, log line or None); 0 stays 0 (automatic)."""
    if fps == 0 or fps in ALLOWED_FPS:
        return fps, None
    best = min(ALLOWED_FPS, key=lambda a: (abs(a - fps), -a))
    return best, '--fps %d is not used any more (the panel runs about 100 Hz); using %d instead.' % (fps, best)

FFMPEG_CANDIDATES = [
    bundled_exe('ffmpeg.exe'),        # frozen build: ffmpeg.exe next to the app; None in dev
    os.environ.get('SHRAMKO_FFMPEG', ''),
]
# Fixed paths only for their own system: on Windows '/usr/local/bin/ffmpeg' means the root of the
# current drive (writable by ordinary users), and on macOS/Linux 'C:\...' is a file name relative
# to the current folder.
if IS_MAC:
    FFMPEG_CANDIDATES += ['/opt/homebrew/bin/ffmpeg',   # Homebrew on Apple Silicon
                          '/usr/local/bin/ffmpeg']      # Homebrew on Intel
elif IS_LINUX:
    FFMPEG_CANDIDATES.append('/usr/bin/ffmpeg')
else:
    FFMPEG_CANDIDATES += [r'C:\Program Files\Shutter Encoder\Library\ffmpeg.exe',
                          r'C:\ffmpeg\bin\ffmpeg.exe']
NO_WINDOW = getattr(subprocess, 'CREATE_NO_WINDOW', 0)


class StreamError(RuntimeError):
    """The stream could not be started with any encoder / grabber."""


class GogglesLost(RuntimeError):
    """The connection to the goggles ended (unplugged, switched off).

    `cause` (#153): what the connection itself reported, or None. The message keeps its old text (the Windows
    launcher prints it); it may end with ffmpeg's last stderr lines, which say nothing about the goggles."""

    def __init__(self, *a, cause=None):
        super().__init__(*a)
        self.cause = cause


# Fix D6 (live run 21b): after a dead-man event the process sends the goggles the stop request and NOTHING after
# it. deadman.STOPPING is set as deadman's first action; the sender then parks the calling thread before any new
# connection, capture (re)start, head-tracking request or stream byte, and deadman's os._exit ends the process.
DEADMAN_PARK_S = 30.0       # deadman exits within EXIT_DEADLINE_S (4.5 s); past this the park ends the process itself


def deadman_stopping():
    """True once deadman (the launcher's, the Mac or deploy entry point's) has fired. The sender alone: False."""
    ev = getattr(sys.modules.get('deadman'), 'STOPPING', None)
    return ev is not None and ev.is_set()


def park_if_stopping():
    """Never returns once deadman has fired: the thread waits for deadman's exit and talks to nothing."""
    if not deadman_stopping():
        return
    end = time.monotonic() + DEADMAN_PARK_S
    while time.monotonic() < end:
        time.sleep(0.2)
    os._exit(130)           # deadman.EXIT_CODE; only if deadman's own exit never came


def goggles_send(sock, data):
    """Every byte the sender writes to the goggles' bridge goes through here (fix D6: none after dead-man)."""
    park_if_stopping()
    sock.sendall(data)


class PictureStopped(StreamError):
    """t3-b (#76): the goggles stopped showing frames after the first confirmed picture, and one retry did not
    bring them back. The run ends through the launcher's normal stop so the goggles return to their own screen."""


PICTURE_STOPPED_TEXT = ('The goggles stopped showing the picture while this PC kept sending it. The program stops '
                        'the stream so the goggles return to their own screen; if they do not, switch them off '
                        'and on.')


def find_ffmpeg(explicit=None):
    for c in [explicit] + FFMPEG_CANDIDATES:
        if c and Path(c).is_file() and Path(c).stat().st_size > 0:
            return str(Path(c))
    w = shutil.which('ffmpeg')
    if w and Path(w).stat().st_size > 0:
        return w
    raise SystemExit('ffmpeg not found; set SHRAMKO_FFMPEG')


def encoder_words(encoder, preset=''):
    """The encoder's speed/latency words `_encoder_args` really passes for the plan's `preset` (u161-quality M1, lead
    29: the window shows these, never the plan's raw words). h264_nvenc 'PRESET TUNE' ('' -> 'p1 ull', 'p4' ->
    'p4 ull'), h264_qsv 'PRESET low_delay_brc' ('' -> 'veryfast low_delay_brc'), h264_amf 'ultralowlatency speed'
    (usage, quality), libx264 'ultrafast zerolatency'; '' for an encoder without such words."""
    words = str(preset or '').split()
    if encoder == 'h264_nvenc':
        return '%s %s' % (words[0] if words else 'p1', words[1] if len(words) > 1 else 'ull')
    if encoder == 'h264_qsv':
        return '%s low_delay_brc' % next((w for w in words if w != 'low_delay_brc'), 'veryfast')
    if encoder == 'h264_amf':
        return 'ultralowlatency speed'
    if encoder == 'libx264':
        return 'ultrafast zerolatency'
    return ''


# Lane u164-vbv (lead 34, 06.12), measured by camera on the owner's hybrid laptop (vault b98bec3): an encoder buffer of
# 250 ms of the bitrate keeps the latency (QSV p50 44.2 -> 44.6 ms, NVENC 45.0 -> 39.6 ms) and halves the keyframe
# pulse once a second (QSV 16 -> 7 dips a second) against the old 2 pictures. The default of every encoder with a buffer.
VBV_DEFAULT_MS = 250.0
# The goggles drop a picture over IDR_CAP_BYTES (1 MiB, R22; autotune.MAX_IDR_BYTES is the same number) and a keyframe
# may fill the whole buffer, so no buffer is bigger than this share of it: 0.9 keeps the measured 250 ms at 30 Mbit/s
# (937500 bytes) and leaves ~100 KB for the headers and the encoder's overshoot. 50 Mbit/s -> 151 ms, 60 -> 126 ms.
VBV_CAP_SHARE = 0.9
VBV_FLOOR_BITS = 200_000
# M2 (review 34): the 250 ms default is measured only on h264_nvenc, h264_qsv (owner's laptop by camera) and libx264
# (self-test). h264_amf (no -enforce_hrd, no AMD card here) and h264_videotoolbox (-bufsize use unverified, no Mac)
# keep the 1.6.3 buffer exactly: the plan's pictures (1 or 2, else 2) of the bitrate.
VBV_LEGACY_ENCODERS = ('h264_amf', 'h264_videotoolbox')
# M1 (review 34): each keyframe over 1 MiB shrinks the cut by STEP_DOWN (the sender's step), never under this share
VBV_CAP_FLOOR_SCALE = 0.5


def vbv_cap_bytes():
    """The largest encoder buffer in bytes: VBV_CAP_SHARE of the goggles' 1 MiB a picture (IDR_CAP_BYTES)."""
    return int(IDR_CAP_BYTES * VBV_CAP_SHARE)


def vbv_size(mbit, fps, vbv_frames=0, vbv_ms=0, encoder='', cap_steps=0):
    """The one rule for the encoder buffer: (bits, source, cut). The tester's `vbv_ms` milliseconds of the bitrate,
    else `vbv_frames` pictures at `fps` (the user's own choice), else VBV_DEFAULT_MS of the bitrate; then never over
    vbv_cap_bytes() (cut = True when that cut it) and never under VBV_FLOOR_BITS. Called on every encoder start, so
    a step to another bitrate sizes it again. source: '--vbv-ms', 'N pictures' or 'default'. `encoder` in
    VBV_LEGACY_ENCODERS without a choice: the 1.6.3 buffer (source 'N pictures, 1.6.3'). `cap_steps` (M1): picture
    over-cap events of this session; the cut shrinks by STEP_DOWN ** cap_steps (floor VBV_CAP_FLOOR_SCALE), so the
    bitrate step after a big keyframe also shrinks the bound of the next keyframe."""
    bitrate = int(mbit * 1_000_000)
    if vbv_ms:
        want, source = int(bitrate * float(vbv_ms) / 1000), '--vbv-ms'
    elif vbv_frames:
        want, source = bitrate * int(vbv_frames) // max(int(fps), 1), '%d pictures' % int(vbv_frames)
    elif encoder in VBV_LEGACY_ENCODERS:
        want, source = bitrate * 2 // max(int(fps), 1), '2 pictures, 1.6.3'
    else:
        want, source = int(bitrate * VBV_DEFAULT_MS / 1000), 'default'
    scale = max(STEP_DOWN ** max(int(cap_steps or 0), 0), VBV_CAP_FLOOR_SCALE)
    cap = int(vbv_cap_bytes() * 8 * scale)
    return max(min(want, cap), VBV_FLOOR_BITS), source, want > cap


def _encoder_args(encoder, fps, mbit, keyframe_s, x264_threads=1, preset='', vbv_frames=0, vbv_ms=0,
                  cap_steps=0):
    """Encoder settings the goggles' hardware decoder accepts.

    1 reference frame, no B-frames, real IDRs on a fixed period (the receiver waits for an IDR
    before decoding), an access unit delimiter before each picture, constant bitrate, low latency.

    `preset` is the plan's `encoder_preset[encoder]` (request 5): for h264_nvenc 'PRESET [TUNE]'
    ('p1 ull' latency, 'p4' quality; no tune keeps ull), for h264_qsv its words ('low_delay_brc' is
    always on; another word is the qsv -preset). '' = the defaults below. The VBV buffer is `vbv_size`:
    `vbv_ms` (u164-q Q3c, the tester's `--vbv-ms`) milliseconds of the bitrate, else `vbv_frames` (pictures the
    user chose, `plan_encoder_numbers`) x bitrate / fps, else (0, 0) VBV_DEFAULT_MS of the bitrate; never over
    the goggles' 1 MiB rule (`vbv_cap_bytes`). `keyframe_s` may be a
    float (the tester's `--keyframe-interval=0.5`): the GOP is fps x keyframe_s pictures, rounded, at least 1.
    """
    bitrate = int(mbit * 1_000_000)
    vbv = vbv_size(mbit, fps, vbv_frames, vbv_ms, encoder, cap_steps)[0]
    period = max(1, int(round(fps * keyframe_s)))
    rate = ['-b:v', str(bitrate), '-maxrate', str(bitrate), '-bufsize', str(vbv)]
    gop = ['-g', str(period), '-force_key_frames', 'expr:not(mod(n,%d))' % period]
    words = encoder_words(encoder, preset).split()      # M1: the one source of these words (the window shows them)
    if encoder == 'h264_nvenc':
        nv_preset, nv_tune = words
        return (['-c:v', 'h264_nvenc', '-preset', nv_preset, '-tune', nv_tune, '-rc', 'cbr', '-zerolatency', '1',
                 '-delay', '0', '-profile:v', 'high', '-level:v', '5.1'] + rate +
                ['-bf', '0', '-refs', '1', '-forced-idr', '1', '-aud', '1'] + gop)
    if encoder == 'h264_amf':
        return (['-c:v', 'h264_amf', '-usage', words[0], '-quality', words[1], '-rc', 'cbr',
                 '-latency', '1', '-profile:v', 'high', '-level', '5.1'] + rate +
                ['-bf', '0', '-refs', '1', '-forced_idr', '1', '-aud', '1', '-header_spacing', str(period)] + gop)
    if encoder == 'h264_qsv':
        return (['-c:v', 'h264_qsv', '-preset', words[0], '-async_depth', '1', '-look_ahead', '0',
                 '-low_delay_brc', '1', '-profile:v', 'high'] + rate +
                ['-bf', '0', '-refs', '1', '-forced_idr', '1', '-aud', '1', '-idr_interval', '0'] + gop)
    if encoder == 'h264_vaapi':
        def _vaapi_qp():
            # SHRAMKO_VAAPI_QP: an H.264 QP 0..51; anything else falls back to 22 (PR #52 intake).
            v = os.environ.get('SHRAMKO_VAAPI_QP', '').strip()
            return str(int(v)) if v.isascii() and v.isdigit() and int(v) <= 51 else '22'
        # LINUX PORT. Frames arrive as nv12 in system memory and are uploaded by encoder_command's
        # hwupload filter. 1 reference frame, no B-frames, AUD from the encoder itself (-aud; the
        # h264_metadata filter crashed on VAAPI output). Constant quality, not CBR: AMD VAAPI CBR sat at a
        # very high quantiser on a still desktop (blocky text at 0.1 Mbit/s); QP 22 is sharp. Tune with SHRAMKO_VAAPI_QP.
        return (['-vaapi_device', os.environ.get('SHRAMKO_VAAPI_DEVICE', '/dev/dri/renderD128'),
                 '-c:v', 'h264_vaapi', '-rc_mode', 'CQP', '-qp', _vaapi_qp(),
                 '-profile:v', 'high'] +
                ['-bf', '0', '-refs', '1', '-aud', '1'] + gop)
    if encoder == 'h264_videotoolbox':
        # MAC PORT - UNTESTED ON GOGGLES. The goggles' decoder wants 1 reference frame, no B-frames,
        # one slice per frame and an AUD before each picture. VideoToolbox does no B-frames with -bf 0;
        # max_ref_frames needs FFmpeg 6.1+; the AUD is added by the h264_metadata bitstream filter.
        # If the goggles stay blind with this encoder, the launcher falls back to libx264 by itself.
        return (['-c:v', 'h264_videotoolbox', '-realtime', '1', '-prio_speed', '1', '-allow_sw', '0',
                 '-constant_bit_rate', '1', '-profile:v', 'high', '-level:v', '5.1'] + rate +
                ['-bf', '0', '-max_ref_frames', '1', '-bsf:v', 'h264_metadata=aud=insert'] + gop)
    if encoder == 'libx264':
        # threads=1: with -tune zerolatency x264 uses sliced threads, one slice per thread, and the
        # goggles' decoder wants one slice per frame. 8x8dct=1: ultrafast switches it off, which
        # drops the stream to Constrained Baseline; the hardware encoders send High. No colour
        # tags here: encoder_command adds BT709_TAGS on the chains that convert with BT.709.
        x264 = ('aud=1:keyint=%d:min-keyint=%d:scenecut=0:ref=1:bframes=0:nal-hrd=cbr:force-cfr=1:'
                'repeat-headers=1:threads=%d:8x8dct=1' % (period, period, max(1, int(x264_threads))))
        return (['-c:v', 'libx264', '-preset', words[0], '-tune', words[1], '-pix_fmt', 'yuv420p',
                 '-profile:v', 'high', '-level:v', '5.1'] + rate + ['-x264-params', x264] + gop)
    raise ValueError('unknown encoder %r' % encoder)


# Zero-copy scale chains after ddagrab (bgra D3D11 texture) per encoder, t2-a stage 3. Each one keeps
# the frame on the screen owner's GPU: no hwdownload anywhere before the encoder.
#  - Intel: vpp_qsv, not scale_qsv: vpp_qsv has async_depth (default 4 = up to 4 frames held inside the
#    VPP, the suspect of the recon's ~300 ms GPU-scale variant together with the hwdownload from the QSV
#    surface); scale_qsv has no such option. Measured on the test laptop (Intel owns the screen).
#  - NVIDIA and AMD: scale_d3d11 (FFmpeg 8+) straight into h264_nvenc / h264_amf, both take D3D11 nv12
#    frames. Not `hwmap=derive_device=cuda,scale_cuda`: FFmpeg 7.1 cannot derive CUDA from D3D11 at all
#    ("Failed to created derived device context: -40", ENOSYS, test laptop 2026-12-03). Built, not
#    measured (no NVIDIA- or AMD-owned screen here); on an ffmpeg without scale_d3d11 the probe fails
#    ("Filter not found") and the copy path is used.
#    Stage L0 (main PC, RTX 4090, driver 616.92, bundled ffmpeg 9.1 essentials, 2026-12-04): the filter's
#    options are `width`/`height` (`w=` was refused: "Option not found"). With the right names it still
#    fails on this NVIDIA card ("Could not create the texture (80070057)", from ddagrab and from hwupload,
#    also in ffmpeg 9.0.1), and 9.1 cannot derive CUDA (-40) or D3D12 from D3D11: NVIDIA keeps the copy
#    path through the same one-line probe fallback. AMD with scale_d3d11 is not measured.
GPU_SCALE = {
    'h264_qsv': 'hwmap=derive_device=qsv,format=qsv,vpp_qsv=%sw=%d:h=%d:format=nv12:async_depth=1',
    'h264_nvenc': 'scale_d3d11=%swidth=%d:height=%d:format=nv12',
    'h264_amf': 'scale_d3d11=%swidth=%d:height=%d:format=nv12',
}


# t2-a stage 4: the screen owner has no usable encoder (or the encoder is on the game's GPU): scale on the
# owner, download only the 1080p nv12 picture (3 MB instead of 15-20 MB) and encode on the other adapter.
OWNER_SCALE = {
    'intel': 'hwmap=derive_device=qsv,format=qsv,vpp_qsv=w=%d:h=%d:format=nv12:async_depth=1,hwdownload,format=nv12',
    'nvidia': 'scale_d3d11=width=%d:height=%d:format=nv12,hwdownload,format=nv12',
    'amd': 'scale_d3d11=width=%d:height=%d:format=nv12,hwdownload,format=nv12',
}


# Stage L0b (main PC, RTX 4090, bundled ffmpeg 9.1, 2026-12-04): when the captured screen already has the
# stream's size (1920x1080, e.g. after L5 switched the display for a web360 session) no scale is needed:
# ddagrab's D3D11 bgra texture goes straight into the encoder ("Using input frames context (format d3d11)
# with h264_nvenc", no hwdownload; NVENC converts to 4:2:0 itself, colours checked against a download).
# Measured on a 1920x1080 region of the 4K 30 Hz desktop (l0b/matrix2.txt): 30.0 / 59.8 / 70.2 pictures/s at
# 30 / 60 / 100, but capture->packet p50/p95 3.5/58 ms, 9.6/50, 35/52 against the copy chain's 7.8/10.6,
# 8.1/14.4, 7.6/11.9: a heavier tail; a whole 1080p desktop at 60 Hz is not measured (the lead's latprobe).
# NVIDIA only: AMF taking a D3D11 bgra texture is not measured, AMD and Intel keep their chains.
# Lead 20 after live run 2 (review B r1 R2): on the WHOLE 1920x1080 60 Hz desktop the no-resize chain was better
# (A p50/p95 17.22/45.76 ms against 26.91/55.46, one run each), so it is used, but ONLY inside a --web360 session
# (`native_chain_on`); every other user keeps exactly the 1.4.0 chain.
GPU_NATIVE = ('h264_nvenc',)
NATIVE_GPU_CHAIN = True     # internal switch: False = the no-resize chain is never probed (scale/copy as before)
_WEB360_RUN = [False]       # set by run(): this program streams a --web360 session
_MATCH_RUN = [False]        # set by run(): `--match-display` and the captured monitor is 1920x1080 for this run
_NATIVE_OK = {}             # (encoder, display) -> True when the no-resize probe opened on that display


# Lead 20 (review B r2 N1): the scale_d3d11 chain of NVIDIA and AMD (above, with the option names L0 found) never
# gave a picture anywhere: 1.4.0 always failed its probe on the old option name, so every NVIDIA and AMD user
# streamed by the copy path; on this RTX 4090 it fails with the right names; AMD was never measured. OFF: it is
# never probed or built, in no run. What would turn it on: a live run, inside a --web360 session, on a card where
# the probe opens, with the picture in the goggles checked by eye (NVIDIA and AMD separately). Even then it
# applies only inside --web360 (`gpu_probe_encoders`); a run without --web360 keeps 1.4.0's ladder.
D3D11_SCALE_CHAIN = False
D3D11_SCALE_ENCODERS = ('h264_nvenc', 'h264_amf')


def native_chain_on():
    """The one predicate for the no-resize chain: the switch is on AND this run is a --web360 session or a
    `--match-display` run whose captured monitor is at 1920x1080 (train 1.6.2)."""
    return bool(NATIVE_GPU_CHAIN and (_WEB360_RUN[0] or _MATCH_RUN[0]))


def d3d11_scale_on():
    """The scale_d3d11 chain may be probed: its switch is on AND this run is a --web360 session."""
    return bool(D3D11_SCALE_CHAIN and _WEB360_RUN[0])


def gpu_probe_encoders():
    """Encoders whose zero-copy path the ladder probes. Without --web360 exactly what 1.4.0 could open: Intel's
    vpp_qsv only (1.4.0 also ran the nvenc/amf probe, which always failed on the option name). Inside --web360:
    NVENC for the no-resize chain (the live run's chain), AMF only with the scale switch on."""
    encs = ['h264_qsv']
    if native_chain_on() or d3d11_scale_on():
        encs.append('h264_nvenc')
    if d3d11_scale_on():
        encs.append('h264_amf')
    return tuple(encs)


def gpu_scale_chain(encoder, zoom=1.0):
    """The GPU filter chain for `encoder`; zoom > 1 crops the centre on the GPU (vpp_qsv crop, else crop
    expressions are not available on the GPU filters, so zoom stays on the copy path)."""
    crop = ''
    if zoom > 1.0:
        if encoder != 'h264_qsv':
            raise ValueError('zoom is only available on the Intel GPU path')
        crop = 'cw=iw/%g:ch=ih/%g:' % (zoom, zoom)
    return GPU_SCALE[encoder] % (crop, WIDTH, HEIGHT)


def display_mode(display):
    """(width, height, refresh Hz) of the monitor `display` now, or None when not known.

    Only a DdaOutput that carries its GDI device name (`\\\\.\\DISPLAY1`, from autotune's monitor list) is
    read, with EnumDisplaySettingsW(ENUM_CURRENT_SETTINGS): a plain output index is not mapped to a
    monitor here (output 0 of an adapter is not always the primary). Read-only; Windows only."""
    name = getattr(display, 'name', None)
    if not name or sys.platform != 'win32':
        return None
    try:
        import ctypes
        from ctypes import wintypes as w

        class DEVMODEW(ctypes.Structure):
            _fields_ = ([('dmDeviceName', w.WCHAR * 32)] + [(n, w.WORD) for n in
                        ('dmSpecVersion', 'dmDriverVersion', 'dmSize', 'dmDriverExtra')] +
                        [('dmFields', w.DWORD), ('dmPositionX', w.LONG), ('dmPositionY', w.LONG),
                         ('dmDisplayOrientation', w.DWORD), ('dmDisplayFixedOutput', w.DWORD)] +
                        [(n, ctypes.c_short) for n in ('dmColor', 'dmDuplex', 'dmYResolution', 'dmTTOption',
                                                       'dmCollate')] +
                        [('dmFormName', w.WCHAR * 32), ('dmLogPixels', w.WORD)] +
                        [(n, w.DWORD) for n in ('dmBitsPerPel', 'dmPelsWidth', 'dmPelsHeight', 'dmDisplayFlags',
                                                'dmDisplayFrequency', 'dmICMMethod', 'dmICMIntent', 'dmMediaType',
                                                'dmDitherType', 'dmReserved1', 'dmReserved2', 'dmPanningWidth',
                                                'dmPanningHeight')])
        dm = DEVMODEW()
        dm.dmSize = ctypes.sizeof(DEVMODEW)
        if not ctypes.windll.user32.EnumDisplaySettingsW(str(name), -1, ctypes.byref(dm)):
            return None
        hz = int(dm.dmDisplayFrequency)
        return int(dm.dmPelsWidth), int(dm.dmPelsHeight), (hz if hz > 1 else 0)   # 0/1 = "hardware default"
    except Exception:  # the mode is a hint: never stop the picture over it
        return None


def _native_key(encoder, display):
    return encoder, getattr(display, 'name', '') or '', int(display) if isinstance(display, int) else -1


def native_fits(encoder, display, probed=False):
    """True when the no-resize chain is used for `encoder` on `display`: the switch is on, the encoder takes
    ddagrab's texture as it is, the monitor's current size is the stream's size and (probed=True) the
    no-resize probe opened on this display."""
    if not native_chain_on() or encoder not in GPU_NATIVE:
        return False
    if probed and not _NATIVE_OK.get(_native_key(encoder, display)):
        return False
    mode = display_mode(display)
    return bool(mode) and mode[:2] == (WIDTH, HEIGHT)


def session_gpu_chain(encoder, display, gpu_paths):
    """(gpu_path, native) for a capture (re)start inside a session (review B r1 R1): only a chain that was probed
    for the screen's size now. The no-resize probe ends the ladder early, so the scale chain of that encoder was
    never probed: when the size changed since, the session goes on with the copy path of the same encoder (the
    path 1.4.0 used there), never with the unprobed scale chain."""
    if encoder not in (gpu_paths or ()):
        return False, False
    if native_fits(encoder, display, probed=True):
        return True, True
    if _NATIVE_OK.get(_native_key(encoder, display)):
        return False, False          # only the no-resize chain was probed and the size is no longer 1920x1080
    return True, False


# Stage L6: capture at the desktop's refresh rate instead of a fixed 100 when the desktop runs slower (ddagrab
# asked for 100 at a 30 Hz desktop repeats pictures on its own timer and delivered ~65/s at 4K; asked for 30 or
# 60 it delivers exactly 30.0 / 60.0, stage L0). Internal switch, default off until the lead flips it at the
# merge with L2b (the plan: "capture stays 100 until L2b is in").
# Lead 20 (decision 4b + live run 2): on, but ONLY at a refresh rate proven on real goggles (R4 30 Hz 4K, R2/R3/R5
# 60 Hz: late-dropped 0); any other rate: the 1.4.0 rates. Lead 20 had it inside --web360 sessions only; lane u164-hz
# (lead 34, G8 desktop of 1.6.4 candidate 3): since 1.6.4 switches a desktop to 1920x1080 at its best refresh (60 Hz
# there), a desktop stream asked 100 at 60 Hz swung 100 <-> 50 with 7-9 encoder restarts in 5 minutes, while the 360
# sessions on the same screen captured at 60 and dropped 0: every ddagrab desktop session follows the same rule now.
CAPTURE_AT_REFRESH = True
PROVEN_RATES = (30, 50, 60, 100)
# review 34 M2 (lead): the plain desktop lowers only to 50/60 Hz; at 30 Hz each picture would wait for the next AUD
# (no sized hand-over there), never measured on the desktop path. --web360 keeps PROVEN_RATES.
DESKTOP_PROVEN_RATES = (50, 60)


def refresh_hz(hz):
    """Windows reports 59.94 Hz as 59 (and some panels 61): 59..61 count as 60."""
    return 60 if 59 <= (hz or 0) <= 61 else int(hz or 0)


def capture_rate(args, capture, display, fps, log=print):
    """The rate to capture, encode and announce: `fps`, or the desktop's refresh rate when CAPTURE_AT_REFRESH
    is on, the grabber is ddagrab (a --web360 session or the plain desktop, lane u164-hz; never the test picture,
    the 360 player's pipe360, gdigrab or another OS's grabber), the refresh is in PROVEN_RATES and lower than
    `fps`. The plan's fps is lowered with it (dataclasses.replace keeps its step policy), so the autotune judges
    the rate that really runs. A rate lowered here is re-read from the requested one at the next start (review B
    r1 R4): a desktop that got faster gets its rate back. The mode is read now, in `session()`: `_run` switches
    the monitor (`web360_display_switch`, `match_display_switch`) before any session starts."""
    asked = getattr(args, 'refresh_lowered', None)        # (requested, given) of the last lowering
    if asked and fps == asked[1]:
        fps = asked[0]
        plan = getattr(args, 'plan', None)
        if plan is not None and dataclasses.is_dataclass(plan) and int(getattr(plan, 'fps', 0) or 0) == asked[1]:
            args.plan = dataclasses.replace(plan, fps=asked[0])
    args.refresh_lowered = None
    if not CAPTURE_AT_REFRESH or capture != 'ddagrab' or getattr(args, 'source', 'desktop') == 'test':
        return fps
    mode = display_mode(display)
    hz = refresh_hz(mode[2] if mode else 0)
    rates = PROVEN_RATES if getattr(args, 'web360', None) else DESKTOP_PROVEN_RATES
    cap = stream_fps_cap(log)
    if cap and cap < fps and not (hz in rates and hz <= cap):
        hz, why = cap, 'capture at %d fps instead of %d (%s, a measurement setting)' % (cap, fps, FPS_CAP_ENV)
    elif hz not in rates or hz >= fps:
        return fps
    else:
        # live run 2: the latency probe still counted repeated and skipped captures at the desktop's rate (R2:
        # 1259 / 787 in 60 s; ddagrab repeats the last picture when the desktop presents late): fewer, not none
        why = 'capture at the desktop\'s %d Hz instead of %d fps (fewer repeated pictures)' % (hz, fps)
    plan = getattr(args, 'plan', None)
    if plan is not None and dataclasses.is_dataclass(plan) and int(getattr(plan, 'fps', 0) or 0) > hz:
        if hasattr(plan, '_policy'):
            plan._policy()      # review 34 M1: the ladder's top is the REQUESTED rate (shared by the lowered copy)
        args.plan = dataclasses.replace(plan, fps=hz)
    args.refresh_lowered = (fps, hz)
    log(why)
    return hz


# u166-8k (laptop L36-7: is it our 100 fps stream or the 165 Hz screen and browser that heat the GPU?): a hidden
# measurement knob, not a user option. SHRAMKO_STREAM_FPS_CAP=N (10..100) caps the ddagrab capture, encode and
# announce rate at N; a proven desktop refresh at or below N still wins. Unset, empty or out of range: no cap.
FPS_CAP_ENV = 'SHRAMKO_STREAM_FPS_CAP'
_FPS_CAP_SAID = []


def stream_fps_cap(log=print):
    raw = os.environ.get(FPS_CAP_ENV, '').strip()
    if not raw:
        return None
    try:
        cap = int(raw)
    except ValueError:
        cap = 0
    if not 10 <= cap <= 100:
        if not _FPS_CAP_SAID:
            _FPS_CAP_SAID.append(True)
            log('%s=%s is not a number from 10 to 100; no cap.' % (FPS_CAP_ENV, raw[:20]))
        return None
    return cap


def sized_cut_applies(args, capture, display, fps):
    """Lead 20 item 6: the sized hand-over (lane L2b) only where the live runs showed zero late drops: a --web360
    session capturing at the desktop's proven rate. Run R1 (capture at 100 on a 60 Hz desktop, sized cut) had
    late-dropped 42 against 0 with the old cut; everybody else keeps the 1.4.0 cut."""
    if not getattr(args, 'web360', None) or capture != 'ddagrab':
        return False
    mode = display_mode(display)
    hz = refresh_hz(mode[2] if mode else 0)
    return hz in PROVEN_RATES and hz == fps


def sized_cut_possible(args, ffmpeg, encoder, framing):
    """(sized possible, line to print or '') for a session. Review B r2: without --web360 neither the one-time
    `ffmpeg -h full` check nor the "Picture hand-over" line (1.4.0 had neither; the cut there is the AUD cut)."""
    if not getattr(args, 'web360', None) or framing != 'annexb':
        return False, ''
    sized = encoder in SIZED_ENCODERS and size_lines_supported(ffmpeg)
    if sized:
        return True, ''
    return False, 'Picture hand-over: at the next picture (%s).' % (
        (size_lines_why(ffmpeg) or 'packet sizes not checked') if encoder in SIZED_ENCODERS else
        'packet sizes not checked for %s' % encoder)


def screen_is_16_9(w, h):
    """True when w x h fills 1920x1080 without bars (1% tolerance: 1366x768 counts)."""
    return w > 0 and h > 0 and abs(w * 9 - h * 16) <= h * 16 * 0.01


STAMPED_ENCODERS = ('h264_nvenc', 'libx264')     # FLV framing stamps the capture time (t2-a stage 5)
# The Windows copy chains (ddagrab with hwdownload, gdigrab) hand RGB to swscale, which converts to 4:2:0 with
# BT.601 unless told otherwise. Goggles 3 convert every stream with BT.709, whatever its tag says (issue #199:
# BT.601 pictures came out with green 0.845 times and red 1.086 times, red above 235 clipped). So these chains
# convert with BT.709, limited range, and tag the stream with it.
SWS_BT709 = ':out_color_matrix=bt709:out_range=limited'
BT709_TAGS = ['-colorspace', 'bt709', '-color_primaries', 'bt709', '-color_trc', 'bt709']
# The bundled ffmpeg 9.1 takes the encoder's primaries and transfer from the frames, not from BT709_TAGS: swscale
# marks only the matrix and the range, so the SPS said primaries and transfer "unspecified" (intake of #202,
# libx264 and NVENC; the 2024 build N-113238 took the tags). setparams marks the frames; nothing is converted.
FRAME_BT709 = ',setparams=color_primaries=bt709:color_trc=bt709'
# Default framing: annexb. Stage 5d (G9 fake, test laptop, NVENC copy path, idle, 3 runs each): FLV with the
# wall-clock stamp gave A p95 131.7-133.8 ms against Annex-B 49.5-54.5 ms, so FLV stays opt-in (--framing flv).
DEFAULT_FRAMING = 'annexb'


def list_video_devices(ffmpeg):
    """(id, name) of this PC's video capture devices. id: a V4L2 node (Linux), the avfoundation index
    (macOS) or the dshow name (Windows). Screen grabbers are left out. (route 3)"""
    if IS_LINUX:
        import glob
        out = []
        for dev in sorted(glob.glob('/dev/video*')):
            r = subprocess.run([ffmpeg, '-hide_banner', '-f', 'v4l2', '-list_formats', 'all', '-i', dev],
                               capture_output=True)
            if b'Raw' in r.stderr or b'Compressed' in r.stderr or b'video_size' in r.stderr:
                out.append((dev, dev))
        return out
    if IS_MAC:
        cmd = [ffmpeg, '-hide_banner', '-f', 'avfoundation', '-list_devices', 'true', '-i', '']
    else:
        cmd = [ffmpeg, '-hide_banner', '-f', 'dshow', '-list_devices', 'true', '-i', 'dummy']
    err = subprocess.run(cmd, capture_output=True, creationflags=NO_WINDOW).stderr.decode('utf-8', 'replace')
    out, video = [], False
    for line in err.splitlines():
        if IS_MAC:
            if 'AVFoundation video devices' in line:
                video = True; continue
            if 'AVFoundation audio devices' in line:
                video = False; continue
            m = re.search(r'\[(\d+)\]\s+(.+)$', line) if video else None
            if m and not m.group(2).startswith('Capture screen'):
                out.append((m.group(1), m.group(2).strip()))
        else:
            m = re.search(r'"(.+)"\s+\(video\)', line)
            if m:
                out.append((m.group(1), m.group(1)))
    return out


def pick_analog_device(ffmpeg, want=None):
    """The analog receiver / capture device to use. `want` (index or name) wins if given; else the first
    video device that isn't the screen. (route 3)"""
    devices = list_video_devices(ffmpeg)
    if want:
        for did, name in devices:
            if want == did or want.lower() in name.lower():
                return did, name
        return want, want          # trust what the user passed, even if not listed
    if not devices:
        if IS_LINUX:
            raise SystemExit('No /dev/video* capture device. Plug in the receiver / capture stick, '
                             'check `ls /dev/video*`, or pass --analog-device /dev/videoN.')
        raise SystemExit('No analog capture device found. Plug in the receiver / capture stick, '
                         'or pass --analog-device.')
    return devices[0]


def encoder_command(ffmpeg, source, fps, mbit, display, keyframe_s, frames=0,
                    encoder='h264_nvenc', capture='ddagrab', out='pipe:1', zoom=1.0, x264_threads=1,
                    region=None, pan_port=0, gpu_path=False, owner_scale='', framing='annexb', stamp_epoch=0,
                    encoder_preset='', vbv_frames=0, pipe_input=(), native=False, size_lines=False,
                    qsv_low_power=None, vbv_ms=0, cap_steps=0):
    """Full ffmpeg command: grab the screen, fit it into 1920x1080, encode, write raw H.264.

    qsv_low_power (h264_qsv off the zero-copy path): add `-low_power 1` (VDEnc). None = what probe()
    found for this ffmpeg (QSV_LOW_POWER); the zero-copy path always has it.

    encoder_preset / vbv_frames: the plan's numbers for this encoder (see `_encoder_args`; vbv_frames 0 = the
    default buffer, VBV_DEFAULT_MS of the bitrate); vbv_ms: the tester's `--vbv-ms` (0 = not given), wins over
    vbv_frames. Every buffer is cut to the goggles' 1 MiB rule (`vbv_size`).

    framing='flv' (t2-a stage 5): write FLV instead (one tag = one access unit, read by
    flvdemux.FlvDemuxer), with `-copyts` and each picture stamped with the wall clock right after the
    grabber (`setpts=RTCTIME`, minus `stamp_epoch` whole seconds of Unix time), so the tag timestamp
    is the capture time (flvdemux.CaptureClock with the same epoch).

    gpu_path=True (ddagrab only): scale and encode on the GPU that owns the screen (see GPU_SCALE).
    owner_scale='intel'|'nvidia'|'amd' (ddagrab only): the screen's owner scales, only 1080p nv12 is
    downloaded and `encoder` (on another adapter, or libx264) encodes it (see OWNER_SCALE)."""
    # zoom > 1 crops a centred region (W/zoom x H/zoom) and scales it back up to fill the
    # goggles, so the Mac's screen looks bigger inside them. zoom = 1 is the whole screen.
    crop = '' if zoom <= 1.0 else 'crop=iw/%g:ih/%g,' % (zoom, zoom)
    fit = (crop + 'scale=%d:%d:force_original_aspect_ratio=decrease:flags=bicubic,'
           'pad=%d:%d:(ow-iw)/2:(oh-ih)/2,format=nv12' % (WIDTH, HEIGHT, WIDTH, HEIGHT))
    if pan_port and capture in ('x11grab', PIPEWIRE) and source != 'test':
        # head-tracked pan: grab the whole screen, crop a 1920x1080 window whose x/y the PanController
        # moves live through ffmpeg's zmq filter (no scaling, text stays 1:1)
        fit = ("zmq=bind_address=tcp\\\\://127.0.0.1\\\\:%d,crop@pan=%d:%d:(in_w-out_w)/2:(in_h-out_h)/2,format=nv12"
               % (pan_port, WIDTH, HEIGHT))
    upload = ',hwupload' if encoder == 'h264_vaapi' else ''
    fit += upload
    # the same fit for a grabber that hands over RGB on Windows: swscale is told the matrix (see SWS_BT709)
    fit_bt709 = (crop + 'scale=%d:%d:force_original_aspect_ratio=decrease:flags=bicubic%s,'
                 'pad=%d:%d:(ow-iw)/2:(oh-ih)/2,format=nv12%s' % (WIDTH, HEIGHT, SWS_BT709, WIDTH, HEIGHT,
                                                                   FRAME_BT709))
    colour = []                  # BT709_TAGS on the chains that convert with BT.709
    flv = framing == 'flv'
    # wall-clock stamp as the first filter after the grabber (ms in the FLV tag); 7.1's ddagrab
    # rebases its own QPC frame time to 0 even with -copyts (measured 2026-12-03). Minus an epoch:
    # Only for the encoders it was measured with: h264_qsv fails to open after setpts ("Current frame rate
    # is unsupported": setpts clears the link's frame rate); AMF, VAAPI and VideoToolbox are not tried.
    # Without the stamp the FLV tag time starts at 0 and CaptureClock falls back to its spawn anchor.
    stamp = ('setpts=(RTCTIME-%d000000)/(TB*1000000),' % stamp_epoch
             if flv and encoder in STAMPED_ENCODERS else '')
    cmd =[ffmpeg, '-hide_banner', '-nostdin', '-loglevel', 'error'] + (['-copyts'] if flv else [])
    extra = []
    # D3D11 device of the monitor's adapter (DdaOutput from resolve_monitor): it must come before the
    # ddagrab graph; with `-f lavfi -i ddagrab` ffmpeg ignores -filter_hw_device (request 2)
    dda_device = list(getattr(display, 'device_args', None) or ())
    if capture == PIPE360 and pipe_input:
        # contract 15: the 360 player writes NV12 1920x1080 frames on stdin; no grabber, no fit, no stamp.
        # --world with FLV: stamp the wall clock on arrival, so the reader judges each picture's real age
        cmd += list(pipe_input) + (['-vf', stamp.rstrip(',')] if stamp else [])
    elif source == 'test':
        cmd += ['-re', '-f', 'lavfi', '-i', 'testsrc2=size=%dx%d:rate=%d' % (WIDTH, HEIGHT, fps),
                '-vf', stamp + 'format=nv12' + upload]
    elif source == 'analog':
        # route 3 of shramko-analog-fpv-link: a 5.8 GHz analog receiver / AV-to-USB capture device (UVC),
        # 4:3 ~480p, fitted into 1080p (black side bars) and sent through the same strict Eyepiece encoder.
        dev = ANALOG_DEVICE
        if IS_MAC:
            cmd += ['-f', 'avfoundation', '-framerate', '30',
                    '-i', '%s:none' % ('0' if dev is None else dev), '-vf', stamp + fit]
        elif IS_LINUX:
            cmd += ['-f', 'v4l2', '-framerate', '30', '-i', dev or '/dev/video0', '-vf', stamp + fit]
        else:
            cmd += ['-f', 'dshow', '-rtbufsize', '64M', '-framerate', '30',
                    '-i', 'video=%s' % dev, '-vf', stamp + fit]
    elif capture == PIPE360:
        raise ValueError('pipe360 needs the input arguments of the 360 player')
    elif capture == PIPEWIRE:
        # Linux Wayland (L5): linux/portal_capture.py writes NV12 pictures of the shared screen's size on stdin
        # (capture_pipewire.input_args); then exactly the x11grab chain: stamp + fit (zoom, pan crop, VAAPI upload)
        if not pipe_input:
            raise ValueError('pipewire needs the input arguments of the portal helper')
        cmd += list(pipe_input) + ['-vf', stamp + fit]
    elif capture == 'avfoundation':
        # macOS screen grab. Needs Screen Recording permission for Terminal (System Settings >
        # Privacy & Security > Screen Recording). `display` picks the screen: 0 = main display.
        cmd += ['-f', 'avfoundation', '-capture_cursor', '1', '-framerate', str(fps),
                '-pixel_format', 'nv12', '-i', 'Capture screen %d:none' % display, '-vf', stamp + fit]
    elif capture == 'x11grab':
        # Linux X11 screen grab. `region` 'WxH+X+Y' grabs just that part of the X screen (1:1, no
        # shrinking on a wide desktop). Wayland sessions need XWayland or a different grabber.
        src = os.environ.get('DISPLAY', ':0')
        grab = []
        if region:
            m = re.fullmatch(r'(\d+)x(\d+)\+(\d+)\+(\d+)', region)
            if not m:
                raise SystemExit('--region must look like 1920x1080+0+600')
            grab = ['-video_size', '%sx%s' % m.group(1, 2)]
            src += '+%s,%s' % m.group(3, 4)
        cmd += ['-f', 'x11grab', '-draw_mouse', '1', '-framerate', str(fps)] + grab + ['-i', src, '-vf', stamp + fit]
    elif capture == 'gdigrab':
        cmd += ['-f', 'gdigrab', '-framerate', str(fps), '-draw_mouse', '1', '-i', 'desktop',
                '-vf', stamp + fit_bt709]
        colour = BT709_TAGS
    elif gpu_path and native and encoder in GPU_NATIVE and zoom <= 1.0:
        # stage L0b: the screen already has the stream's size (see GPU_NATIVE): no filter after the grabber
        # but the stamp; the D3D11 texture goes to the encoder as it is (no hwdownload, no scale)
        cmd += dda_device + ['-filter_complex', 'ddagrab=output_idx=%d:framerate=%d:draw_mouse=1,%snull[v]'
                             % (display, fps, stamp), '-map', '[v]']
    elif gpu_path and encoder in GPU_SCALE and (zoom <= 1.0 or encoder == 'h264_qsv'):
        # t2-a stage 3, zero-copy on the adapter that owns the screen: the grabbed D3D11 texture is
        # scaled to 1080p nv12 and encoded on the same GPU, nothing is downloaded. Only offered when
        # probe_gpu_path() opened it (owner of the screen = encoder's vendor) and the screen is 16:9
        # (the GPU filters of this ffmpeg have no pad, and a CPU pad would bring the download back).
        cmd += dda_device + ['-filter_complex', 'ddagrab=output_idx=%d:framerate=%d:draw_mouse=1,%s%s[v]'
                             % (display, fps, stamp, gpu_scale_chain(encoder, zoom)), '-map', '[v]']
        if encoder == 'h264_qsv':
            # VDEnc (fixed-function encoder): G9 fake A p50/p95 43/56 ms against 54-57/67-157 ms without
            # it (test laptop). Only here: an old iGPU without VDEnc fails this probe and keeps the copy path.
            extra = ['-low_power', '1']
    elif owner_scale in OWNER_SCALE and zoom <= 1.0:
        # t2-a stage 4: scale on the owner's GPU BEFORE hwdownload (the only copy is 1080p nv12). Same single
        # source-filter graph as the copy path. 16:9 screens only (no pad on the GPU): probe_owner_scale.
        cmd += dda_device + ['-filter_complex', 'ddagrab=output_idx=%d:framerate=%d:draw_mouse=1,%s%s[v]'
                             % (display, fps, stamp, OWNER_SCALE[owner_scale] % (WIDTH, HEIGHT)), '-map', '[v]']
    else:
        # ddagrab as the source filter of ONE -filter_complex graph, never `-f lavfi -i ddagrab`: the
        # lavfi input is a demuxer, and its demux->decode->filter queues filled up whenever hwdownload +
        # CPU scale was slower than the grabber (t2-a stage 2, latprobe fake: 1.3.2 command A p95
        # 409-417 ms). In one graph the encoder pulls each frame, so the grabber can never run ahead
        # of the filter: it skips desktop frames instead of queueing them (A p95 60-72 ms). Default
        # filter threads: `-filter_complex_threads 1` made the CPU scale single-threaded (57 instead
        # of 69 frames/s, A p95 91-105 ms).
        cmd += dda_device + ['-filter_complex',
                             'ddagrab=output_idx=%d:framerate=%d:draw_mouse=1,%shwdownload,format=bgra,%s[v]'
                             % (display, fps, stamp, fit_bt709), '-map', '[v]']
        colour = BT709_TAGS
    # vfr, not cfr: when capture falls behind (GPU load) cfr inserted duplicates for the
    # missed time and the encoder drained that backlog later (35 s lag in the recon). The grabber
    # already runs at the target rate, so each captured picture is sent once (no -r: ffmpeg
    # refuses -r here; the input's rate sets the encoder's). Not passthrough: ddagrab's
    # microsecond timestamps collide in the encoder's 1/fps time base, and passthrough then
    # printed ~2.3 KB/s of "non monotonically increasing dts" errors (train-1 D1); vfr drops the
    # colliding picture instead, without a message.
    if encoder == 'h264_qsv' and not extra and source != 'test':
        if qsv_low_power is None:
            qsv_low_power = QSV_LOW_POWER.get(ffmpeg, False)
        if qsv_low_power:
            extra = ['-low_power', '1']     # VDEnc on the copy paths too, only where probe() opened it
    cmd += ['-fps_mode', 'vfr', '-an'] + _encoder_args(encoder, fps, mbit, keyframe_s, x264_threads,
                                                       preset=encoder_preset, vbv_frames=vbv_frames, vbv_ms=vbv_ms,
                                                       cap_steps=cap_steps)
    cmd += colour
    cmd += extra
    cmd += ['-flush_packets', '1']
    if frames:
        cmd += ['-frames:v', str(frames)]
    if out == 'null':
        return cmd + ['-f', 'null', '-']
    if flv:
        return cmd + ['-f', 'flv', '-flvflags', 'no_duration_filesize', out]
    if size_lines and encoder in SIZED_ENCODERS:
        # lane L2b: one stderr line per encoded packet with its size, so the reader hands a picture on
        # when its last byte is in instead of at the next AUD (annexb.AccessUnitSplitter sized=True)
        cmd += ['-stats_enc_post', 'pipe:2', '-stats_enc_post_fmt', SIZE_FORMAT]
    return cmd + ['-f', 'h264', out]


def native_command(fps, mbit, display, keyframe_s, frames=0, zoom=1.0, encoder='h264_videotoolbox',
                   low_latency=False):
    """Explicit opt-in only; the helper owns ScreenCaptureKit and VideoToolbox."""
    if not IS_MAC:
        raise StreamError('ScreenCaptureKit requires macOS.')
    if encoder != 'h264_videotoolbox' or zoom != 1.0:
        raise StreamError('ScreenCaptureKit requires h264_videotoolbox and --zoom 1.')
    if fps <= 0 or mbit <= 0 or display < 0 or keyframe_s <= 0 or frames < 0:
        raise StreamError('Invalid native capture rate, display, keyframe interval or frame count.')
    helper = Path(os.environ.get('SHRAMKO_SCK') or
                  Path(__file__).resolve().parent.parent / 'macos-native/sgl-capture')
    if not helper.is_file() or not os.access(helper, os.X_OK):
        raise StreamError('Native helper missing: build macos-native/sgl-capture or set SHRAMKO_SCK.')
    return [str(helper), '--fps', str(fps), '--bitrate', str(round(mbit * 1_000_000)),
            '--display', str(display), '--keyint', str(max(1, int(round(fps * keyframe_s)))),
            '--frames', str(frames), *(['--lowlatency'] if low_latency else [])]


def native_units(demuxer, data):
    """SGLF carries complete pictures, so forward without waiting for the next AUD."""
    units = demuxer.feed(data)
    for au, key in units:
        types = nal_types(au)
        if (not au.startswith(b'\0\0\0\1\x09') or types.count(9) != 1 or
                not any(t in (1, 5) for t in types) or key != (5 in types) or
                (key and types[:3] != [9, 7, 8])):
            raise StreamError('Invalid access unit from native capture helper.')
    return units


def native_probe(ffmpeg, encoder, fps, display):
    cmd = native_command(fps, 20, display, 1, frames=6, encoder=encoder) + ['--probe']
    captured = subprocess.run(cmd, capture_output=True, timeout=12)
    if captured.returncode:
        raise StreamError(captured.stderr.decode('utf-8', 'replace')[-800:] or 'Native capture failed.')
    demuxer = NativeDemuxer()
    units = native_units(demuxer, captured.stdout)
    if len(units) != 6 or demuxer.buf or not units[0][1]:
        raise StreamError('Native capture probe returned incomplete frames.')
    stream = b''.join(au for au, _ in units)
    parsed = subprocess.run([ffmpeg, '-nostdin', '-v', 'info', '-xerror', '-f', 'h264', '-i', 'pipe:0',
                             '-c:v', 'copy', '-bsf:v', 'trace_headers', '-f', 'null', '-'],
                            input=stream, capture_output=True, timeout=10)
    trace = parsed.stderr.decode('utf-8', 'replace')
    def fields(name):
        return [int(n) for n in re.findall(r'\b' + name + r'\s+[01]+\s+=\s+(\d+)', trace)]

    refs, bits, slices = (fields(name) for name in ('max_num_ref_frames', 'log2_max_frame_num_minus4', 'slice_type'))
    # Previously checked Mac FFmpeg and native samples use five-bit frame_num. Four is also supported.
    if (parsed.returncode or not refs or set(refs) != {1} or not bits or
            not set(bits) <= {0, 1} or not slices or any(n % 5 not in (0, 2) for n in slices)):
        raise StreamError('Native H.264 must have one reference frame, I/P slices and 4–5-bit frame numbers.')
    decoded = subprocess.run([ffmpeg, '-nostdin', '-v', 'error', '-xerror', '-f', 'h264', '-i', 'pipe:0',
                              '-map', '0:v:0', '-f', 'framehash', '-'],
                             input=stream, capture_output=True, timeout=10)
    hashes = decoded.stdout.decode('utf-8', 'replace')
    pictures = [line for line in hashes.splitlines() if line and not line.startswith('#')]
    if decoded.returncode or '#dimensions 0: 1920x1080' not in hashes or len(pictures) != 6:
        raise StreamError('Native H.264 probe failed independent 1920×1080 decoding.')
    return True, ''


# Lane L2b: encoders whose packet sizes were checked against the bytes on the pipe on the main PC
# (2026-12-04, scripts in the lane file): one packet = one access unit, written unchanged by -f h264.
# QSV, AMF, VAAPI, VideoToolbox: not checked, they keep the next-AUD cut.
SIZED_ENCODERS = ('h264_nvenc', 'libx264')
# ffmpeg builds (the version of their banner) whose printed packet sizes were compared with the bytes on
# the pipe, NVENC and libx264, 30/60/100 fps, a restart, >= 3000 pictures each (lane file of L2b):
# the bundled gyan.dev 9.1 essentials (what users get) and the main PC's Shutter Encoder build.
# Any other build keeps the next-AUD cut (review r1, R1).
SIZED_FFMPEG_BUILDS = ('9.1-essentials_build-www.gyan.dev', 'N-113238-g1c061bf0d4')
_SIZE_SUPPORT = {}
_SIZE_WHY = {}
_VERSION = re.compile(rb'ffmpeg version (\S+)')


def size_lines_supported(ffmpeg):
    """True if this ffmpeg knows -stats_enc_post (FFmpeg 6.1+) and is a build whose sizes were checked;
    asked once per binary. The reason for False is in ``size_lines_why``."""
    if ffmpeg not in _SIZE_SUPPORT:
        try:
            r = subprocess.run([ffmpeg, '-h', 'full'], capture_output=True, timeout=15,
                               creationflags=NO_WINDOW)
            m = _VERSION.search(r.stderr or b'') or _VERSION.search(r.stdout or b'')
            build = m.group(1).decode('ascii', 'replace') if m else '?'
            if b'-stats_enc_post_fmt' not in (r.stdout or b''):
                _SIZE_WHY[ffmpeg] = 'this ffmpeg has no -stats_enc_post'
            elif build not in SIZED_FFMPEG_BUILDS:
                _SIZE_WHY[ffmpeg] = 'packet sizes not checked for ffmpeg %s' % build
            else:
                _SIZE_WHY[ffmpeg] = ''
        except (OSError, subprocess.TimeoutExpired):
            _SIZE_WHY[ffmpeg] = 'this ffmpeg did not answer -h full'
        _SIZE_SUPPORT[ffmpeg] = not _SIZE_WHY[ffmpeg]
    return _SIZE_SUPPORT[ffmpeg]


def size_lines_why(ffmpeg):
    """Why ``size_lines_supported`` said False ('' if it said True or was seeded)."""
    return _SIZE_WHY.get(ffmpeg, '')


# h264_qsv with -low_power 1 (VDEnc) off the zero-copy path, per ffmpeg path: True when probe()
# encoded with it, False when it failed (an iGPU without VDEnc), absent before the first QSV probe.
QSV_LOW_POWER = {}


def probe(ffmpeg, source, capture, encoder, fps, display, gpu_path=False):
    """Encode a few real frames with this grabber + encoder. Returns (ok, last error lines).

    h264_qsv is tried with -low_power 1 first (QSV_LOW_POWER keeps the answer for encoder_command)."""
    if source == 'desktop' and capture == 'sck':
        try:
            return native_probe(ffmpeg, encoder, fps, display)
        except (OSError, ValueError, StreamError, subprocess.TimeoutExpired) as error:
            return False, str(error)
    if gpu_path:
        return probe_gpu_path(ffmpeg, encoder, fps, display)
    if capture == PIPEWIRE:
        # L5: the encoder is tried on the test picture; the portal opens once, when the session starts (a probe
        # per encoder would open the share dialog again and again on the first run)
        source = 'test'
    if encoder == 'h264_qsv' and source != 'test':
        ok, err = _probe_run(encoder_command(ffmpeg, source, fps, 20, display, 1, frames=6, encoder=encoder,
                                             capture=capture, out='null', qsv_low_power=True))
        QSV_LOW_POWER[ffmpeg] = ok
        if ok:
            return ok, err
        # a failed or timed-out -low_power run says nothing about the plain command (a VDEnc/HuC init
        # can hang where the plain encoder works): try it before h264_qsv is given up (#159 F2)
    cmd = encoder_command(ffmpeg, source, fps, 20, display, 1, frames=6, encoder=encoder, capture=capture,
                          out='null', qsv_low_power=False)
    return _probe_run(cmd)


PROBE_TIMEOUT_MSG = 'no frames within 25 s'


def _probe_run(cmd):
    try:
        r = subprocess.run(cmd, capture_output=True, timeout=25, creationflags=NO_WINDOW)
    except subprocess.TimeoutExpired:
        return False, PROBE_TIMEOUT_MSG
    except OSError as e:
        return False, str(e)
    err = (r.stderr or b'').decode('utf-8', 'replace').strip()
    return r.returncode == 0, ' | '.join(error_lines(err))


_DXGI_SIZE = re.compile(r'Opened dxgi output \d+ with dimensions (\d+)x(\d+)')


def probe_gpu_path(ffmpeg, encoder, fps, display):
    """Encode a few frames on the zero-copy path. Returns (ok, why not).

    Opens only when the encoder's GPU owns the screen (ddagrab's D3D11 device is the owner's; mapping it
    to another vendor's encoder fails within a second) and the screen is 16:9 (no GPU pad).

    Stage L0b: when the screen already has the stream's size (`native_fits`), the no-resize chain is probed
    first; it must open AND ddagrab must report the stream's size. If it does not, the scale chain is
    probed as before and the answer carries why (one log line in the ladder: "ok (...)" or "no (...)")."""
    key = _native_key(encoder, display)
    _NATIVE_OK.pop(key, None)
    note = ''
    if native_fits(encoder, display):
        ok, why = _probe_gpu_cmd(encoder_command(ffmpeg, 'desktop', fps, 20, display, 1, frames=6, encoder=encoder,
                                                 capture='ddagrab', out='null', gpu_path=True, native=True),
                                 need_size=(WIDTH, HEIGHT))
        if ok:
            _NATIVE_OK[key] = True
            return True, 'no resize: the %dx%d screen goes to the encoder as it is' % (WIDTH, HEIGHT)
        note = 'no-resize chain failed (%s)' % (why[:120] or 'failed')
    if encoder in D3D11_SCALE_ENCODERS and not d3d11_scale_on():
        # review B r2 N1: the scale_d3d11 chain is off (see D3D11_SCALE_CHAIN): the copy path of this encoder
        return False, note or 'the screen is not %dx%d and the GPU scale chain is off' % (WIDTH, HEIGHT)
    ok, why = _probe_gpu_cmd(encoder_command(ffmpeg, 'desktop', fps, 20, display, 1, frames=6, encoder=encoder,
                                             capture='ddagrab', out='null', gpu_path=True))
    if note:
        return (True, note + '; scaling on the GPU instead') if ok else (False, '%s | %s' % (note, why))
    return ok, why


def _probe_gpu_cmd(cmd, need_size=None):
    """Run a GPU-path probe command at verbose level. Returns (ok, why not)."""
    cmd[cmd.index('-loglevel') + 1] = 'verbose'          # for ddagrab's "Opened dxgi output N with dimensions"
    try:
        r = subprocess.run(cmd, capture_output=True, timeout=25, creationflags=NO_WINDOW)
    except subprocess.TimeoutExpired:
        return False, 'no frames within 25 s'
    except OSError as e:
        return False, str(e)
    err = (r.stderr or b'').decode('utf-8', 'replace')
    size = _DXGI_SIZE.search(err)
    if size and not screen_is_16_9(int(size.group(1)), int(size.group(2))):
        return False, 'screen %sx%s is not 16:9 (no letterbox on the GPU yet)' % size.groups()
    if r.returncode != 0:
        return False, ' | '.join(error_lines('\n'.join(ln for ln in err.splitlines() if _is_error_line(ln))))
    if need_size and not (size and (int(size.group(1)), int(size.group(2))) == tuple(need_size)):
        return False, 'ddagrab opened %s, not %dx%d' % ('x'.join(size.groups()) if size else 'an unknown size',
                                                        need_size[0], need_size[1])
    return True, ''


def _is_error_line(line):
    """A verbose ffmpeg log line that explains a failure ("Could not create the texture (80070057)" has
    neither "error" nor "fail" in it, and it is the line that says why scale_d3d11 failed)."""
    low = line.lower()
    return 'error' in low or 'fail' in low or 'could not' in low or 'not found' in low


def probe_owner_scale(ffmpeg, encoder, owner, fps, display):
    """Encode a few frames with the owner-scale path. Returns (ok, why not); 16:9 screens only."""
    cmd = encoder_command(ffmpeg, 'desktop', fps, 20, display, 1, frames=6, encoder=encoder, capture='ddagrab',
                          out='null', owner_scale=owner, qsv_low_power=False)   # no probe answer of its own
    cmd[cmd.index('-loglevel') + 1] = 'verbose'
    try:
        r = subprocess.run(cmd, capture_output=True, timeout=25, creationflags=NO_WINDOW)
    except subprocess.TimeoutExpired:
        return False, 'no frames within 25 s'
    except OSError as e:
        return False, str(e)
    err = (r.stderr or b'').decode('utf-8', 'replace')
    size = _DXGI_SIZE.search(err)
    if size and not screen_is_16_9(int(size.group(1)), int(size.group(2))):
        return False, 'screen %sx%s is not 16:9 (no letterbox on the GPU yet)' % size.groups()
    if r.returncode != 0:
        return False, ' | '.join(error_lines('\n'.join(ln for ln in err.splitlines() if _is_error_line(ln))))
    return True, ''


probe.gpu_path_capable = True     # a stand-in probe (tests) without this mark is never asked for the GPU path


def error_lines(text):
    """First 3 lines that name an error, plus the last line (the generic summary)."""
    lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
    hits = [ln for ln in lines if any(w in ln.lower() for w in ('error', 'failed', 'cannot', 'could not'))][:3]
    if lines and lines[-1] not in hits:
        hits.append(lines[-1])
    return hits


ENCODER_VENDOR = {'h264_nvenc': 'nvidia', 'h264_amf': 'amd', 'h264_qsv': 'intel'}


def encoder_possible(encoder, adapter_names):
    """False when the PC has adapters and none of them is of the encoder's vendor."""
    vendor = ENCODER_VENDOR.get(encoder)
    if not vendor or not adapter_names:
        return True
    return any(vendor in n.lower() for n in adapter_names)


def _adapter_names():
    try:
        import winpnp
        return winpnp.display_adapters()
    except Exception:  # noqa: BLE001
        return []


class FrameWindow:
    """All EP_FRAME reports of the last `seconds`: latency percentiles and the shown rate."""

    def __init__(self, seconds=3.0):
        self.seconds = seconds
        self.items = []          # (arrival time, latency ms)

    def add(self, now, t_recv, t_shown):
        self.items.append((now, (t_shown - t_recv) / 1000.0))
        cut = now - self.seconds
        while self.items and self.items[0][0] < cut:
            self.items.pop(0)

    @staticmethod
    def _pct(sorted_vals, q):
        if not sorted_vals:
            return 0.0
        return sorted_vals[min(len(sorted_vals) - 1, int(q * len(sorted_vals)))]

    def summary(self):
        lat = sorted(v for _, v in self.items)
        return dict(lat_p50_ms=self._pct(lat, 0.50), lat_p95_ms=self._pct(lat, 0.95),
                    shown_fps=len(lat) / self.seconds)


def _default_backend():
    """The capture backend of this platform; None on macOS and Linux (their code stays below, as on the base)."""
    return None if (IS_MAC or IS_LINUX) else WindowsBackend()


def _context(source, display, probe_fn, encoders, want_encoder, want_capture, log, failed, gpu_paths,
             check_adapters=True):
    ctx = ProbeContext(source, display, probe_fn, CAPTURES, encoders, want_encoder, want_capture, log, failed,
                       encoder_possible=lambda e: encoder_possible(e, _adapter_names()),
                       gpu_capable=getattr(probe, 'gpu_path_capable', False), gpu_encoders=gpu_probe_encoders(),
                       software_fps=SOFTWARE_FPS, check_adapters=check_adapters, try_gpu=gpu_paths is not None)
    ctx.vendors = ENCODER_VENDOR
    return ctx


def working_pipelines(ffmpeg, source, display, want_encoder=None, want_capture=None, log=print, failed=None,
                      gpu_paths=None, backend=None):
    """Yield (capture, encoder) pairs, best first: the walk of `CaptureBackend.candidates` (t2-a stage 6).

    macOS and Linux have no backend yet and walk their own list (`_legacy_pipelines`, as on the base)."""
    if want_capture == 'sck':
        if not IS_MAC:
            raise StreamError('--capture sck requires macOS.')
        if source != 'test' and want_encoder not in (None, 'h264_videotoolbox'):
            raise StreamError('--capture sck requires --encoder h264_videotoolbox.')
    if source == 'analog':
        # route 3: analog walks the legacy per-capture list; the Windows capture backend knows only screen grabbers.
        yield from _legacy_pipelines(ffmpeg, source, display, want_encoder, want_capture, log, failed, gpu_paths)
        return
    backend = backend or _default_backend()
    if backend is None:
        yield from _legacy_pipelines(ffmpeg, source, display, want_encoder, want_capture, log, failed, gpu_paths)
        return

    def probe_fn(capture, encoder, fps, gpu_path):
        if gpu_path:
            return probe(ffmpeg, source, capture, encoder, fps, display, gpu_path=True)
        return probe(ffmpeg, source, capture, encoder, fps, display)
    if gpu_paths is not None:
        for e in GPU_SCALE:
            gpu_paths.discard(e)
    ctx = _context(source, display, probe_fn, ENCODERS, want_encoder, want_capture, log, failed, gpu_paths)
    for p in backend.candidates(ctx):
        if gpu_paths is not None and p.gpu_path:
            gpu_paths.add(p.encoder)
        yield p.capture, p.encoder


def _legacy_pipelines(ffmpeg, source, display, want_encoder=None, want_capture=None, log=print, failed=None,
                      gpu_paths=None):
    """Yield (capture, encoder) pairs that really produce frames on this PC, best first.

    `failed` (dict or None) gets the first probe error of each grabber that failed.
    `gpu_paths` (set or None): for ddagrab, the zero-copy path of each GPU encoder is probed first and the
    encoders whose path opened are added (the session then builds the command with gpu_path=True)."""
    encoders = [want_encoder] if want_encoder else ENCODERS
    if want_capture == 'sck' and source != 'test':
        encoders = ['h264_videotoolbox']
    captures = [want_capture] if want_capture else CAPTURES
    if source == 'test':
        captures = ['test']
    elif source == 'analog':
        captures = ['analog']
    found = False
    names = _adapter_names()
    for capture in captures:
        for encoder in encoders:
            fps = 30 if source == 'analog' else (SOFTWARE_FPS if encoder == 'libx264' else 100)
            if source != 'test' and not want_encoder and not encoder_possible(encoder, names):
                log('  skip %-10s: no %s graphics adapter' % (encoder, ENCODER_VENDOR[encoder]))
                continue
            if (gpu_paths is not None and capture == 'ddagrab' and source != 'test' and encoder in gpu_probe_encoders()
                    and getattr(probe, 'gpu_path_capable', False)):
                gpu_paths.discard(encoder)
                ok, err = probe(ffmpeg, source, capture, encoder, fps, display, gpu_path=True)
                log('  try %-8s + %-10s on the screen\'s GPU (no copy): %s'
                    % (capture, encoder, ('ok (%s)' % err[:160] if err else 'ok') if ok
                       else 'no (%s)' % (err[:160] or 'failed')))
                if ok:
                    gpu_paths.add(encoder)
                    found = True
                    yield capture, encoder
                    continue
            ok, err = probe(ffmpeg, source, capture, encoder, fps, display)
            log('  try %-8s + %-10s: %s' % (capture, encoder, 'ok' if ok else 'no (%s)' % (err[:160] or 'failed')))
            if not ok and failed is not None:
                failed.setdefault(capture, err or 'failed')
            if ok:
                found = True
                yield capture, encoder
        if found and not want_capture:
            return          # the first grabber that works is enough; the second is only a fallback


REPROBE_S = 60.0           # on a fallback grabber, try the better one again this often


def fallback_note(capture, encoder, failed):
    """Why the session runs on a fallback grabber; None when it is the first choice."""
    if not failed or capture == 'test' or capture == CAPTURES[0]:
        return None
    err = failed.get(CAPTURES[0], '')
    why = ''
    if 'Operation not permitted' in err:
        why = ' The screen was probably off or locked (Windows turns it off after a while without input).'
    return ('Using %s instead of %s: %s failed (%s).%s Trying %s again every %d s.'
            % (capture, CAPTURES[0], CAPTURES[0], err[:160] or 'no message', why, CAPTURES[0], REPROBE_S))


class BetterCapture:
    """Background thread: while on a fallback grabber, re-probe the first choice every REPROBE_S."""

    def __init__(self, ffmpeg, source, display, encoders, probe_fn=None, every_s=None, backend=None):
        self.backend = backend
        self.args = (ffmpeg, source, display)
        self.encoders = encoders
        self.probe_fn = probe_fn or probe
        self.every = REPROBE_S if every_s is None else every_s
        self.found = None            # (capture, encoder) once the better grabber works
        self.ready = threading.Event()
        self.stop = threading.Event()
        self.thread = threading.Thread(target=self._loop, daemon=True)

    def start(self):
        self.thread.start()
        return self

    def close(self):
        self.stop.set()

    def _loop(self):
        ffmpeg, source, display = self.args
        while not self.stop.wait(self.every):
            backend = self.backend or _default_backend()
            if backend is None:
                for encoder in self.encoders:
                    fps = SOFTWARE_FPS if encoder == 'libx264' else 100
                    ok, _err = self.probe_fn(ffmpeg, source, CAPTURES[0], encoder, fps, display)
                    if ok:
                        self.found = (CAPTURES[0], encoder)
                        self.ready.set()
                        return
                continue
            ctx = _context(source, display,
                           lambda capture, encoder, fps, gpu: self.probe_fn(ffmpeg, source, capture, encoder, fps,
                                                                            display),
                           self.encoders, None, CAPTURES[0], lambda m: None, None, None, check_adapters=False)
            for p in backend.candidates(ctx):
                self.found = (p.capture, p.encoder)
                self.ready.set()
                return


class KeepAwake:
    """While streaming, keep the display and the system on: a pilot on a radio or gamepad gives
    Windows no keyboard/mouse input, and with the display off ddagrab fails with 'Operation not
    permitted' (train-1 D2). Windows: SetThreadExecutionState from the streaming thread; macOS:
    `caffeinate -d -i -w <pid>`. Released by release() (and by Windows when the thread ends)."""

    ES_CONTINUOUS, ES_SYSTEM_REQUIRED, ES_DISPLAY_REQUIRED = 0x80000000, 0x00000001, 0x00000002

    def __init__(self, log=print, kernel32=None, popen=subprocess.Popen):
        self.log = log
        self.k32 = kernel32
        self.popen = popen
        self.proc = None
        self.held = False

    def hold(self):
        if sys.platform == 'win32' or self.k32 is not None:
            k32 = self.k32
            if k32 is None:
                import ctypes
                k32 = self.k32 = ctypes.windll.kernel32
            prev = k32.SetThreadExecutionState(self.ES_CONTINUOUS | self.ES_SYSTEM_REQUIRED |
                                               self.ES_DISPLAY_REQUIRED)
            self.held = bool(prev)
            self.log('Keeping the display and the PC awake while streaming.' if self.held else
                     'Could not keep the display awake; if Windows turns it off, the picture may stop.')
        elif IS_MAC and shutil.which('caffeinate'):
            try:
                self.proc = self.popen(['caffeinate', '-d', '-i', '-w', str(os.getpid())])
                self.held = True
                self.log('Keeping the display and the Mac awake while streaming.')
            except OSError:
                pass
        return self

    def release(self):
        if self.held and self.k32 is not None:
            self.k32.SetThreadExecutionState(self.ES_CONTINUOUS)
        if self.proc is not None:
            self.proc.terminate()
            self.proc = None
        self.held = False


FRESH_PERIODS = 2          # never send a picture older than 2 frame periods
GUARD_FPS = 105            # encoder output above this rate means it is draining a backlog
GUARD_WINDOW_S = 3
GUARD_WINDOWS = 2          # consecutive windows above GUARD_FPS before the pipeline restarts
STALL_S = 5.0              # no access unit from the encoder for this long (not paused) = stalled
SHOWN_STALL_S = 5.0        # t3-b: after the confirmed picture, frames sent but none shown this long = picture stopped
SHOWN_BACK_S = 10.0        # t3-b: the one retry must reach the confirmed picture within this long after the stop
SHOWN_ACK_S = 1.0          # t3-b r2: a sent frame gets this long for its ack before it counts as not shown
PICTURE_CONFIRMED_SHOWN = 30             # t3-b r2: the session's `confirmed` threshold (stats['shown'] >= 30)
PICTURE_STOPPED = 'picture stopped'      # session err (and stats line start, contract C1) of the guard
PICTURE_NOT_BACK = 'picture not back'    # session err of the retry that did not reach the confirmed picture
PICTURE_BACK = 'picture back'            # t3-b r2: stats line start: the retry reached the confirmed picture
# t3-b r2: the run's picture state, total['picture_state'] (lane file, "state machine")
PICTURE_NORMAL, PICTURE_RETRY, PICTURE_RECOVERED = 'normal', 'retry', 'recovered'
IDR_CAP_BYTES = 1 << 20    # goggles limit: an AU above 1 MiB is never sent (R22)
KEYFRAME_INTERVAL_RANGE = (0.5, 10.0)   # u164-q Q3c: --keyframe-interval=SECONDS (testers; not given = the plan's)
VBV_MS_RANGE = (10.0, 1000.0)           # u164-q Q3c: --vbv-ms=MS (testers; not given = VBV_DEFAULT_MS); vbv_size cuts it
STEP_DOWN = 0.9            # bitrate factor after an AU over the cap (sender's own step without autotune)
PING_S = 1.0               # EP_PING period (contract 10): PONGs feed latency.ClockFit
PLAN_CHECK_S = 1.0         # how often the session asks the plan (contract 8) whether to step down
LAT_KEYS = ('lat_b_p95_ms', 'lat_c_p95_ms', 'lat_total_p95_ms', 'clock_rtt_min_ms')


def perf_us():
    """PC time for EP_PING, PONG arrival and send times: the perf_counter clock of pts (contract 7)."""
    return time.perf_counter_ns() // 1000


class StderrTail:
    """Thread that keeps reading ffmpeg's stderr so the pipe never fills; keeps the last lines."""

    def __init__(self, stream, keep=40, sizes=None):
        self.stream = stream
        self.sizes = sizes          # annexb.SizeLines: packet-size lines go there, not into the tail
        self.lines = []
        self.keep = keep
        self.count = 0
        self.lock = threading.Lock()
        self.thread = threading.Thread(target=self._read, daemon=True)

    def start(self):
        self.thread.start()

    def join(self, timeout=None):
        self.thread.join(timeout)

    def _read(self):
        buf = b''
        try:
            while True:
                chunk = self.stream.read(4096)
                if not chunk:
                    break
                buf += chunk
                *done, buf = buf.split(b'\n')
                for ln in done:
                    self._add(ln)
        except (OSError, ValueError):
            pass
        if buf:
            self._add(buf)

    def _add(self, raw):
        if self.sizes is not None and self.sizes.line(raw):
            return
        ln = raw.decode('utf-8', 'replace').strip()
        if not ln:
            return
        with self.lock:
            self.count += 1
            self.lines.append(ln)
            del self.lines[:-self.keep]

    def last(self):
        with self.lock:
            return self.lines[-1] if self.lines else ''

    def text(self):
        with self.lock:
            return '\n'.join(self.lines)


CLOCK_WINDOW_MS = 5000      # a first tag older than this (or in the future) is not on that clock
CALIB_AUS = 32              # pictures whose median grab -> read time becomes the pipeline floor
FLOOR_CAP_S = 0.050         # the floor never exceeds this: older pictures always count as late


class CaptureClock:
    """Capture time of each FLV tag on the perf_counter clock, and its age.

    Modes, chosen once at the first tag and logged once by the caller (`mode`):
    - 'wall': the command stamps each picture with `setpts=RTCTIME` right after the grabber
      (wall clock, ms); converted with the wall - perf_counter offset sampled at every tag.
    - 'qpc': the tag timestamp already is perf_counter (DXGI frame time kept by -copyts). FFmpeg 7.1's
      ddagrab rebases to 0, so this only applies if a build keeps the QPC time.
    - 'spawn': neither matched: perf_counter right before ffmpeg was spawned + (ts - first ts). It can
      only over-state the age (startup counted), never under-state it. `trusted` is False: that age
      includes the startup for the whole run, so the sender does not drop pictures by it.
    """

    def __init__(self, spawn_perf=None, perf=time.perf_counter, wall=time.time, epoch=None):
        """epoch: the Unix second the command's wall-clock stamp counts from; None = not stamped."""
        self.perf, self.wall, self.epoch = perf, wall, epoch
        self.spawn = perf() if spawn_perf is None else spawn_perf
        self.mode = None
        self.first_ts = None
        self.calib = []
        self.floor = FLOOR_CAP_S

    @staticmethod
    def _age_ms(now_ms, ts):
        """now - ts on a 32-bit millisecond clock (FLV wraps every 49.7 days); negative = future."""
        d = (int(now_ms) - ts) & 0xFFFFFFFF
        return d - (1 << 32) if d >= 1 << 31 else d

    TRUSTED_MODES = ('wall', 'qpc')

    @property
    def trusted(self):
        return self.mode in self.TRUSTED_MODES

    def capture(self, ts):
        """Tag timestamp (ms) -> (capture time in perf_counter seconds, age in seconds, >= 0)."""
        now = self.perf()
        wall_ms = (self.wall() - (self.epoch or 0)) * 1000.0
        if self.mode is None:
            self.first_ts = ts
            if self.epoch is not None and 0 <= self._age_ms(wall_ms, ts) <= CLOCK_WINDOW_MS:
                self.mode = 'wall'
            elif 0 <= self._age_ms(now * 1000.0, ts) <= CLOCK_WINDOW_MS:
                self.mode = 'qpc'
            else:
                self.mode = 'spawn'
        if self.mode == 'wall':
            age = self._age_ms(wall_ms, ts) / 1000.0
        elif self.mode == 'qpc':
            age = self._age_ms(now * 1000.0, ts) / 1000.0
        else:
            age = now - (self.spawn + ((ts - self.first_ts) & 0xFFFFFFFF) / 1000.0)
        age = max(age, 0.0)
        if self.trusted and len(self.calib) < CALIB_AUS:
            self.calib.append(age)
            if len(self.calib) == CALIB_AUS:
                self.floor = min(FLOOR_CAP_S, sorted(self.calib)[CALIB_AUS // 2])
        return now - age, age

    def queue_age(self, age):
        """Age the drop-old queue judges: capture age minus the pipeline's own grab -> read time.

        Measured on the test laptop (2026-12-03, 400 frames each, 100 fps): grab -> read 11 ms p50,
        19 ms p95, 27 ms max (NVENC and x264); the queue allows 2 periods (20 ms), so the raw age
        dropped 52-65 % of all pictures. The floor is the median of the first CALIB_AUS ages, capped
        at FLOOR_CAP_S (FLOOR_CAP_S itself until then), and then fixed: a later slow drain inside
        ffmpeg raises the age above it and the queue drops those pictures (the train-1 gap); a
        first picture that waited 300 ms still counts 250 ms old (never a first-AU anchor)."""
        return max(age - self.floor, 0.0)


class FreshQueue:
    """Access units from the encoder reader thread to the sender; stale ones are dropped.

    Age of a queued AU = max(time since it left the encoder, newer AUs queued x frame period):
    the grabber runs at the target rate, so pictures are at least one period apart. A dropped
    picture breaks the reference chain (1 reference frame), so after a drop everything up to the
    next IDR is skipped. A late IDR is sent only when nothing newer is queued. If no IDR comes
    within 2 keyframe periods, counted both in time and in pictures (see need_restart), the pipeline
    is restarted (a running ffmpeg cannot be asked for an IDR).
    """

    END = object()

    def __init__(self, fps, keyframe_s, clock=time.monotonic):
        self.period = 1.0 / fps
        self.limit = FRESH_PERIODS * self.period
        self.idr_wait_max = 2 * max(keyframe_s, 1)
        # the encoder's GOP is counted in pictures (-g fps*keyframe_s, force_key_frames mod(n, period))
        self.gop = max(1, round(fps * max(keyframe_s, 1)))
        self.clock = clock
        self.cond = threading.Condition()
        self.items = []
        self.closed = False
        self.pileup = False
        self.need_idr = False
        self.idr_wait_since = None
        self.puts = 0                   # pictures put so far
        self.idr_wait_puts = 0          # self.puts when the current IDR wait began
        self.dropped = 0                # late pictures and the ones after them up to the next keyframe
        # u161: pictures a pause (idle dim, health) held back, up to the first keyframe after it. Not late: the
        # stats line's `late-dropped` climbing ~fps a second in a dim read as a frozen sender (#159 live D1)
        self.held = 0
        self.wait_held = False          # the current IDR wait was started by a pause
        self.last_put = clock()

    def put(self, item, key, t=None):
        with self.cond:
            t = self.clock() if t is None else t
            self.last_put = t
            self.puts += 1
            self.items.append((item, key, t))
            self.cond.notify()

    def stalled(self, now, limit_s=None):
        """True when the encoder has delivered nothing for STALL_S (counted from creation)."""
        return not self.closed and now - self.last_put > (STALL_S if limit_s is None else limit_s)

    def close(self):
        with self.cond:
            self.closed = True
            self.cond.notify()

    def pick(self, now):
        """Return (item, key) to send now, or None; drops stale AUs on the way."""
        while self.items:
            item, key, t = self.items[0]
            newer = len(self.items) - 1
            age = max(now - t, now - self.items[-1][2] + newer * self.period)
            del self.items[0]
            # a late IDR still goes out when nothing newer is queued: it is the freshest picture
            # there is and it restores the reference chain
            late = age > self.limit + 1e-9 and not (key and newer == 0)
            if late or (self.need_idr and not key):
                if self.need_idr and self.wait_held:
                    self.held += 1
                else:
                    self.dropped += 1
                if not self.need_idr:
                    self.need_idr, self.idr_wait_since, self.idr_wait_puts = True, now, self.puts
                continue
            if key:
                self.need_idr, self.idr_wait_since, self.wait_held = False, None, False
            return item, key
        return None

    def wait_for_key(self, now, held=False):
        """Any thread: drop everything up to the next keyframe. One step under the lock, time first (review B r1
        R3: the reader thread's two-store assignment let the session read need_idr=True with no time).
        held=True: a pause asks it; the pictures it drops count as `held`, not as late (u161)."""
        with self.cond:
            self.idr_wait_since = now
            self.idr_wait_puts = self.puts
            self.wait_held = held
            self.need_idr = True

    def need_restart(self, now):
        """True when the IDR wait is a real stall: it has lasted 2 keyframe periods and either 2 GOPs of
        pictures came without a keyframe that could go out, or the encoder has been silent that long.
        A capture slower than fps stretches a legitimate keyframe wait in time, not in pictures (the GOP
        is counted in pictures), so it never restarts the pipeline; a pause restarts the wait
        (wait_for_key on every paused tick). TN000 #159 F1."""
        with self.cond:
            since = self.idr_wait_since
            if not self.need_idr or since is None or now - since <= self.idr_wait_max:
                return False
            puts = self.puts - self.idr_wait_puts
            silent_since = self.last_put if puts else since
            return puts > 2 * self.gop or now - silent_since > self.idr_wait_max

    def get(self, timeout=0.5):
        """Block until an AU can be sent; None on timeout, END when the encoder has stopped.

        The timeout counts from the call, not from the last picture put: pictures that keep coming but
        cannot go out (waiting for an IDR, paused) must not keep the caller's loop from its other work
        (pause picture, ping, restart checks, the IDR request when a pause ends)."""
        deadline = time.monotonic() + timeout
        with self.cond:
            while True:
                got = self.pick(self.clock())
                if got is not None:
                    return got
                if self.closed:
                    return self.END
                left = deadline - time.monotonic()
                if left <= 0 or not self.cond.wait(left):
                    return None


class PileUpGuard:
    """Fires when the encoder delivers more than GUARD_FPS for GUARD_WINDOWS windows in a row."""

    def __init__(self, limit_fps=GUARD_FPS, window_s=GUARD_WINDOW_S, windows=GUARD_WINDOWS):
        self.limit, self.window, self.windows = limit_fps, window_s, windows
        self.start = None
        self.n = 0
        self.streak = 0
        self.fired = 0

    def count(self, now):
        """Count one AU leaving the encoder at `now`; True when the guard fires."""
        fire = False
        if self.start is None:
            self.start = now
        while now - self.start >= self.window:
            self.streak = self.streak + 1 if self.n / self.window > self.limit else 0
            self.n = 0
            self.start += self.window
            if self.streak >= self.windows:
                self.streak = 0
                self.fired += 1
                fire = True
        self.n += 1
        return fire


class KeyframeThumbs:
    """Idle dim input (train-1 D10): decodes only the keyframes to THUMB_W x THUMB_H gray.

    One short ffmpeg per keyframe (keyframe in, one thumbnail out, exit): a long-running decoder
    held 2 keyframes back whatever the options (2 s late, fix/d10/c-decoder-lag.txt). ``feed(au)``
    never blocks the encoder reader; a keyframe that arrives while the previous one is still being
    decoded replaces it. After FAILS_OFF failures in a row the check stops with one log line; then
    no thumbnail arrives and the idle dim never dims (fails open).
    """

    FAILS_OFF = 3

    def __init__(self, ffmpeg, on_thumb, log=print, run=subprocess.run):
        self.cmd = [ffmpeg, '-hide_banner', '-loglevel', 'error', '-threads', '1', '-f', 'h264',
                    '-i', 'pipe:0', '-frames:v', '1',
                    '-vf', 'scale=%d:%d:flags=area,format=gray' % (THUMB_W, THUMB_H),
                    '-f', 'rawvideo', 'pipe:1']
        self.on_thumb, self.log, self.run = on_thumb, log, run
        self.cond = threading.Condition()
        self.pending = None
        self.closed = False
        self.decoded = 0

    def start(self):
        threading.Thread(target=self._loop, daemon=True).start()
        return self

    def feed(self, au):
        with self.cond:
            if not self.closed:
                self.pending = au
                self.cond.notify()

    def _loop(self):
        size = THUMB_W * THUMB_H
        fails = 0
        while True:
            with self.cond:
                while self.pending is None and not self.closed:
                    self.cond.wait()
                if self.closed:
                    return
                au, self.pending = self.pending, None
            why = ''
            try:
                r = self.run(self.cmd, input=au, capture_output=True, timeout=10, creationflags=NO_WINDOW)
                if len(r.stdout) >= size:
                    fails = 0
                    self.decoded += 1
                    self.on_thumb(r.stdout[:size])
                    continue
                why = (r.stderr or b'').decode('utf-8', 'replace').strip()[-160:] or 'no picture'
            except (OSError, subprocess.SubprocessError) as e:
                why = str(e)
            fails += 1
            if fails >= self.FAILS_OFF:
                self.log('Idle dim off: keyframes of this encoder cannot be decoded here (%s); '
                         'the picture never dims.' % why)
                with self.cond:
                    self.closed = True
                return

    def close(self):
        with self.cond:
            self.closed = True
            self.cond.notify()


def encoder_reader(stdout, fq, guard, stats, pts_clock, clock=time.monotonic, on_key=None, capture_clock=None,
                   log=None, sizes=None, native=False):
    """Thread: split the encoder output into AUs, strip filler, stamp pts, queue them.
    ``sizes`` (annexb.SizeLines, lane L2b): ffmpeg's per-packet size lines; with them a raw Annex-B
    picture is queued as soon as its last byte is read (AccessUnitSplitter sized=True), from this
    thread or from the stderr thread that brings the size, under one lock so the order stays.
    ``on_key(au)`` gets every keyframe (the idle dim's picture check).

    The framing is read from the stream: FLV (starts with b'FLV', t2-a stage 5) gives one AU per tag
    the moment its last byte is read, with its capture time (``capture_clock``, a
    flvdemux.CaptureClock): that time is the pts and sets the AU's age in ``fq``, so a picture that
    sat in ffmpeg is old even when the queue is empty. Anything else is raw Annex-B (``--framing
    annexb``): split at the next AUD, pts and age from the read time, as before."""
    # adversary of #64, minor-2: the native helper is a separate process, so no picture leaves before its first
    # keyframe (ffmpeg's first AU is an IDR; the helper's first record is not trusted to be one)
    state = {'demux': NativeDemuxer() if native else None, 'head': b'', 'over_cap': False, 'closed': False,
             'trips': 0, 'await_key': bool(native)}
    skip = getattr(pts_clock, 'skip', None)    # RenderPts: a dropped AU still used its frame (t5a-s5 m2)

    def queue(units):
        if sized is not None and sized.trips != state['trips']:
            # lane L2b, after any doubt: a check of the sized cut tripped, so a picture already handed
            # on may have been wrong; nothing more leaves (queued or coming) until a keyframe
            state['trips'] = sized.trips
            if hasattr(fq, 'wait_for_key'):
                fq.wait_for_key(clock())
            else:                       # a stand-in queue: time first, then the flag
                fq.idr_wait_since = clock()
                fq.need_idr = True
            if log is not None:
                log('Picture hand-over: waiting for the next keyframe after that.')
        for item in units:
            au, ts = (item[0], item[2]) if isinstance(item, tuple) else (item, None)
            now = clock()
            key = is_idr(au)
            au, cut = strip_filler(au)
            stats['filler_bytes'] += cut
            if guard.count(now):
                fq.pileup = True
            # send-side IDR cap (R22): the goggles take at most 1 MiB per AU. An AU above it never
            # leaves; the pictures after it reference it, so they go too, up to the next IDR that fits.
            if len(au) > IDR_CAP_BYTES:
                state['over_cap'] = True
                stats['idr_over_cap'] = stats.get('idr_over_cap', 0) + 1
                stats['idr_over_cap_bytes'] = len(au)
                stats['step_down'] = True
                if skip is not None:
                    skip()
                continue
            if state['over_cap']:
                if not key:
                    stats['cap_dropped'] = stats.get('cap_dropped', 0) + 1
                    if skip is not None:
                        skip()
                    continue
                state['over_cap'] = False
            if state['await_key']:
                if not key:
                    stats['before_first_key_dropped'] = stats.get('before_first_key_dropped', 0) + 1
                    if skip is not None:
                        skip()
                    continue
                state['await_key'] = False
            if key and on_key is not None:
                on_key(au)
            if ts is None:
                fq.put((au, pts_clock.next()), key, now)
                continue
            first = capture_clock.mode is None
            t_cap, age = capture_clock.capture(ts)
            if first:
                stats['capture_clock'] = capture_clock.mode
                if log is not None:
                    log('Frame age: capture clock %s%s.' % (capture_clock.mode, '' if capture_clock.trusted else
                        ' (startup included, so the age only shows in pts; stale frames are judged by read time)'))
            stats['au_age_ms'] = round(age * 1000.0, 1)
            # the queue's own clock may differ from perf_counter: carry the age over, not the time
            fq.put((au, pts_clock.at(t_cap * 1e6)), key,
                   now - capture_clock.queue_age(age) if capture_clock.trusted else now)

    def split(chunk):
        if native:
            # Complete native records share the cap/recovery queue; retain read-time (untrusted) pts.
            return [au for au, _key in native_units(state['demux'], chunk)]
        if state['demux'] is None:
            state['head'] += chunk
            if len(state['head']) < 3:
                return []
            chunk, state['head'] = state['head'], b''
            if chunk[:3] == b'FLV':
                state['demux'] = FlvDemuxer()
            else:
                state['demux'] = sized if sized is not None else AccessUnitSplitter()
        d = state['demux']
        return d.feed_timed(chunk) if isinstance(d, FlvDemuxer) else d.feed(chunk)

    if capture_clock is None:
        capture_clock = CaptureClock()
    lock = threading.Lock()
    sized = None
    if sizes is not None:
        sized = AccessUnitSplitter(sized=True, note=log)
        stats['au_sized'] = sized

        def announced(n, size):
            with lock:
                if state['closed']:
                    return
                try:
                    queue(sized.announce(n, size))
                except ValueError as e:         # a picture over the limit: same end as on the reader side
                    stats['reader_err'] = str(e)
                    state['closed'] = True
                    fq.close()
        sizes.attach(announced)
    try:
        while True:
            chunk = stdout.read(1 << 16)
            if not chunk:
                break
            with lock:
                if state['closed']:
                    break
                queue(split(chunk))
        if native and state['demux'].buf:
            raise StreamError('Native screen capture ended in an incomplete frame record.')
        with lock:
            if isinstance(state['demux'], AccessUnitSplitter) and not state['closed']:
                queue(state['demux'].flush())
    except (OSError, ValueError, StreamError) as e:
        stats['reader_err'] = str(e)
    finally:
        with lock:
            state['closed'] = True
        fq.close()


class PanController(threading.Thread):
    """Move the 1920x1080 crop window over a large screen with the goggles' head pose.

    The first pose sample is the centre. Turning the head right/left moves the window, nodding
    up/down moves it vertically. ppd = screen pixels per degree of head movement (about 38 keeps
    the screen fixed in space for the goggles' ~50 degree view). crop clamps at the screen edge.
    """

    def __init__(self, port, stats, ppd=38.0, invert_yaw=False, invert_pitch=False, smooth=0.35, hz=60):
        super().__init__(daemon=True)
        import zmq
        self.zmq = zmq
        self.port, self.stats, self.ppd = port, stats, ppd
        self.sy = -1.0 if invert_yaw else 1.0
        self.sp = -1.0 if invert_pitch else 1.0
        self.smooth, self.period = smooth, 1.0 / hz
        self.stop = threading.Event()
        self.centre = None
        self.dx = self.dy = 0.0

    def _connect(self):
        sock = self.zmq.Context.instance().socket(self.zmq.REQ)
        sock.setsockopt(self.zmq.LINGER, 0)
        sock.setsockopt(self.zmq.RCVTIMEO, 200)
        sock.setsockopt(self.zmq.SNDTIMEO, 200)
        sock.connect('tcp://127.0.0.1:%d' % self.port)
        return sock

    def recentre(self):
        self.centre = None

    def run(self):
        sock = self._connect()
        n = 0
        while not self.stop.wait(self.period):
            pose = self.stats.get('pose')
            n += 1
            if os.environ.get('SHRAMKO_POSE_DEBUG') and n % 30 == 0:
                print('POSE', pose, flush=True)
            if not pose:
                continue
            if self.centre is None:
                self.centre = (pose['yaw'], pose['pitch'])
            dyaw = (pose['yaw'] - self.centre[0] + 180.0) % 360.0 - 180.0
            dpitch = pose['pitch'] - self.centre[1]
            tx, ty = self.sy * dyaw * self.ppd, -self.sp * dpitch * self.ppd
            self.dx += (tx - self.dx) * self.smooth
            self.dy += (ty - self.dy) * self.smooth
            try:
                for arg, val in (('x', '(in_w-out_w)/2%+d' % round(self.dx)),
                                 ('y', '(in_h-out_h)/2%+d' % round(self.dy))):
                    sock.send_string('crop@pan %s %s' % (arg, val))
                    rep = sock.recv()
                    if os.environ.get('SHRAMKO_POSE_DEBUG') and n % 30 == 0:
                        print('PAN', arg, val, rep, flush=True)
            except self.zmq.ZMQError:
                sock.close()           # ffmpeg not listening yet, or restarted: reconnect
                sock = self._connect()
        sock.close()


class OpentrackForwarder:
    """Send yaw/pitch/roll to opentrack's 'UDP over network' input (6 doubles)."""

    def __init__(self, port):
        self.addr = ('127.0.0.1', port)
        self.sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM) if port else None

    def send(self, pose):
        if self.sock:
            pkt = struct.pack('<6d', 0.0, 0.0, 0.0, pose['yaw'], pose['pitch'], pose['roll'])
            self.sock.sendto(pkt, self.addr)


def reader_loop(sock, stats, opentrack, stop, on_log):
    rd = ep.Reader()
    sock.settimeout(0.5)
    while not stop.is_set():
        try:
            data = sock.recv(65536)
        except socket.timeout:
            continue
        except OSError:
            break
        if not data:
            break
        t_recv = perf_us()
        join, lock = stats.get('latency'), stats.get('lat_lock')
        for mtype, _flags, payload in rd.feed(data):
            if mtype == ep.EP_PONG and join is not None:
                pong = ep.parse_pong(payload)
                with lock:
                    join.pong(pong['t_pc_us'], pong['t_dev_us'], t_recv)
                if stats.get('recorder') is not None:
                    stats['recorder'].pong(pong['t_pc_us'], pong['t_dev_us'], t_recv)
                continue
            if mtype == ep.EP_POSE:
                pose = ep.parse_pose(payload)
                stats['pose'] = pose
                stats['pose_t'] = time.monotonic()      # vr360 player's clock (kept)
                stats['pose_pt'] = time.perf_counter()  # web360 pump: pose age at send
                stats['pose_seq'] = stats.get('pose_seq', 0) + 1
                ev = stats.get('pose_event')
                if ev is not None:
                    ev.set()                            # web360 pump sends this pose now
                opentrack.send(pose)
            elif mtype == ep.EP_FRAME:
                fr = ep.parse_frame(payload)
                stats['shown'] += 1
                stats['dropped'] = fr['dropped']
                stats['decode_us'] = fr['decode_us']
                stats['window'].add(time.monotonic(), fr['t_recv'], fr['t_shown'])
                if join is not None:
                    with lock:
                        join.frame(fr)
                if stats.get('recorder') is not None:
                    stats['recorder'].frame(fr, t_recv)
            elif mtype == ep.EP_INFO:
                stats['info'] = ep.parse_info(payload)
            elif mtype == ep.EP_LOG:
                line = payload.decode('utf-8', 'replace').rstrip()
                stats['goggles_log'].append(line)
                del stats['goggles_log'][:-200]
                if on_log:
                    on_log(line)
    # only a connection that ended by itself is lost; the sender stopping us (restart, end) is not
    if not stop.is_set():
        stats['lost'] = True
    stop.set()


def stats_tail(stats, w):
    """Second half of the 3 s stats line; carries the health state when a monitor feeds stats."""
    tail = (" | send %.1f fps | lat p50 %.1f p95 %.1f ms | shown %.1f fps | paused %s"
            % (stats['send_fps'], w['lat_p50_ms'], w['lat_p95_ms'], w['shown_fps'], stats.get('pause_reason') or stats['paused']))
    if stats.get('health') is not None:
        tail += f" | health {stats['health']}"
    return tail


def tune_kwargs(autotune, args):
    """Extra `autotune.Options` fields from the contract 9 flags (only ones this Options has)."""
    fields = getattr(autotune.Options, '__dataclass_fields__', None)
    out = {}
    if getattr(args, 'tune_full', False) and (fields is None or 'tune_full' in fields):
        out['tune_full'] = True
    return out


def load_plan(args, log=print, ffmpeg=None, analysis=None):
    """Contract 8: ask `autotune.plan(analysis, options, ffmpeg=...)` when autotune provides it.

    `ffmpeg` is the path the sender resolved (the tuning cache key names that file, request 4);
    `fps` goes as None when `--fps` was not given, so the preset's "50 when short" rule and the fps
    saved in settings.json apply. Returns the plan or None (autotune missing, without `plan`, or
    raising: one log line, the default order of `working_pipelines` and the sender's own numbers stay)."""
    try:
        import autotune
    except ImportError:
        return None
    if not (hasattr(autotune, 'plan') and hasattr(autotune, 'analyse')):
        return None
    try:
        options = autotune.Options(preset=getattr(args, 'preset', None), monitor=getattr(args, 'monitor', None),
                                   fps=getattr(args, 'fps', None) or None, encoder=getattr(args, 'encoder', None),
                                   capture=getattr(args, 'capture', None), **tune_kwargs(autotune, args))
        if analysis is None:
            analysis = autotune.analyse()
        kw = {'ffmpeg': ffmpeg} if ffmpeg else {}
        plan = autotune.plan(analysis, options, **kw)
    except Exception as e:  # autotune must never stop the picture
        log('Automatic tuning failed (%s: %s); using the default order.' % (type(e).__name__, str(e)[:160]))
        return None
    for line in getattr(plan, 'messages', None) or ():
        log(line)
    return plan


def apply_plan(args, plan, fps, user_fps=0):
    """Take the plan's encoder numbers into `args`; returns the frame rate to stream at.

    `user_fps` is the user's `--fps` at the start (0 = not given): a given one wins over the start plan's
    (request 4). A step-down passes none: its lower fps applies even under `--fps`. `fps` is the
    fallback when the plan has no fps."""
    if user_fps:
        runs = normalize_fps(int(user_fps))[0]        # what _stream_one will really stream
        # t2-w r1 m3: the step policy judges the fps that really runs, so the plan carries the user's fps
        # (before its StepPolicy exists: `Plan._policy` is made from `plan.fps` on the first step)
        if getattr(plan, 'fps', None) not in (None, runs) and dataclasses.is_dataclass(plan) \
                and getattr(plan, 'policy', None) is None:
            plan = dataclasses.replace(plan, fps=runs)
    args.plan = plan
    if getattr(plan, 'mbit', None):
        args.mbit = plan.mbit
    if getattr(args, 'keyframe_interval', None) is not None:
        args.keyframe_seconds = args.keyframe_interval      # u164-q Q3c: the tester's option wins over the plan
    elif getattr(plan, 'keyframe_s', None):
        args.keyframe_seconds = plan.keyframe_s
    if user_fps:
        return int(user_fps)
    return int(getattr(plan, 'fps', None) or fps)


def plan_encoder_numbers(plan, encoder):
    """(`plan.encoder_preset[encoder]` or '', `plan.vbv_frames` or 0) of a plan, (``, 0) without one.

    Lane u164-vbv: the pictures only when the user chose them (`plan.vbv_frames_set`: settings.json, the window's
    manual buffer); a preset's own number gives 0 = the encoder's default buffer, VBV_DEFAULT_MS of the bitrate."""
    presets = getattr(plan, 'encoder_preset', None)
    preset = presets.get(encoder, '') if isinstance(presets, dict) else ''
    try:
        chosen = getattr(plan, 'vbv_frames_set', False) is True or encoder in VBV_LEGACY_ENCODERS     # M2
        vbv = int(getattr(plan, 'vbv_frames', 0) or 0) if chosen else 0
    except (TypeError, ValueError):
        vbv = 0
    return str(preset or ''), max(vbv, 0)


def buffer_in_use(plan, encoder, mbit=None, cap_steps=0):
    """(ms, cut) of the encoder buffer the window shows when the user chose no pictures: the milliseconds of the
    bitrate `vbv_size` really gives the encoder at `mbit` (the plan's when not given), cut = True when the goggles'
    1 MiB rule cut it (lane u164-hz F2: 50 Mbit/s gets ~151 ms, not VBV_DEFAULT_MS). (None, False) when the user
    chose pictures (the window shows those), for the encoders that keep the 1.6.3 buffer and for vaapi (no buffer)."""
    if encoder in VBV_LEGACY_ENCODERS or encoder == 'h264_vaapi' or not encoder:
        return None, False
    if plan_encoder_numbers(plan, encoder)[1]:
        return None, False
    try:
        mbit = float(mbit or getattr(plan, 'mbit', 0) or 0)
    except (TypeError, ValueError):
        mbit = 0.0
    if mbit <= 0:
        return VBV_DEFAULT_MS, False
    bits, _source, cut = vbv_size(mbit, int(getattr(plan, 'fps', 0) or 0) or 100, encoder=encoder, cap_steps=cap_steps)
    return round(bits * 1000.0 / (mbit * 1_000_000), 1), bool(cut)


def buffer_ms_in_use(plan, encoder, mbit=None):
    """m (review 34): the milliseconds of `buffer_in_use` (None = the window shows pictures or nothing)."""
    return buffer_in_use(plan, encoder, mbit)[0]


def tester_encoder_line(args, fps, encoder=''):
    """u164-q Q3c: one log line naming the tester's `--keyframe-interval` / `--vbv-ms` as they reach the encoder,
    None without them. The buffer itself (cut to the goggles' 1 MiB rule) is `encoder_buffer_line`, said at every
    encoder start where it changed."""
    kf, ms = getattr(args, 'keyframe_interval', None), getattr(args, 'vbv_ms', None)
    if kf is None and not ms:
        return None
    parts = []
    if kf is not None:
        parts.append('a keyframe every %g s (every %d pictures at %d fps; after a late picture the goggles wait up '
                     'to that long for the next one)' % (kf, max(1, int(round(fps * kf))), fps))
    if ms and encoder == 'h264_vaapi':
        parts.append('--vbv-ms does not apply to h264_vaapi (constant quality)')
    elif ms:
        parts.append('--vbv-ms=%g (the encoder buffer line says what reaches the encoder)' % ms)
    return 'tester options: ' + '; '.join(parts)


def encoder_buffer_line(mbit, fps, encoder, vbv_frames=0, vbv_ms=0, cap_steps=0):
    """Lane u164-vbv V3: the encoder buffer as it reaches ffmpeg (`vbv_size`), in ms and bytes, and where it comes
    from: (default), (--vbv-ms) or (N pictures chosen in the settings), + the cut to the goggles' 1 MiB rule.
    None for h264_vaapi (constant quality: no buffer)."""
    if encoder == 'h264_vaapi':
        return None
    bits, source, cut = vbv_size(mbit, fps, vbv_frames, vbv_ms, encoder, cap_steps)
    why = source if source in ('default', '--vbv-ms') or source.endswith('1.6.3') else source + ' chosen in the settings'
    if cut:
        why += ', cut to %d bytes: the goggles drop a picture over 1 MiB' % (bits // 8)
    return ('encoder buffer %.0f ms = %d bytes (%d bits) at %g Mbit/s (%s)'
            % (bits * 1000.0 / max(mbit * 1_000_000, 1), bits // 8, bits, mbit, why))


def ask_step_down(plan, stats, log):
    """`plan.step_down(stats)` -> a new plan or None; an autotune error is logged and means no step."""
    step = getattr(plan, 'step_down', None)
    if step is None:
        return None
    try:
        return step(stats)
    except Exception as e:
        log('autotune step-down failed (%s: %s); keeping the current numbers' % (type(e).__name__, str(e)[:160]))
        return None


def ask_step_up(plan, stats, log, user_fps=0):
    """`plan.step_up(stats)` -> a new plan or None (request 6). An explicit `--fps` (`user_fps`) is a
    ceiling: a step up to a higher fps than the user's is not taken. An autotune error = no step."""
    step = getattr(plan, 'step_up', None)
    if step is None:
        return None
    try:
        new = step(stats)
    except Exception as e:
        log('autotune step-up failed (%s: %s); keeping the current numbers' % (type(e).__name__, str(e)[:160]))
        return None
    if new is not None and user_fps and int(getattr(new, 'fps', 0) or 0) > int(user_fps):
        return None
    return new


def tell_plan(args, event, *a):
    """u164-smooth S1: a session event for the step policy (`session_start(kind)`, `picture_confirmed()`,
    `hold_steps()`); no plan, a plan without the event or an autotune error = nothing (the stream goes on)."""
    fn = getattr(getattr(args, 'plan', None), event, None)
    if fn is None:
        return
    try:
        fn(*a)
    except Exception:  # noqa: BLE001 - the step policy never stops the picture
        pass


def step_reason(plan):
    """u164-smooth S2: why the policy made `plan` (`plan.messages[-1]` without 'step-down: ' and the numbers)."""
    msgs = getattr(plan, 'messages', None) or ()
    if not msgs:
        return ''
    m = str(msgs[-1])
    head, _, tail = m.partition(': ')
    if head in ('step-down', 'step-up'):
        m = tail
    return re.sub(r' -> \d+ fps [\d.]+ Mbit/s$', '', m)


def step_line(word, old_fps, old_mbit, fps, mbit, plan):
    """The session's line of a plan step (gui/stream.py STEP_LINE reads it up to 'restarting'), S2: + the reason."""
    why = step_reason(plan)
    # tests/test_gui_u161_quality.py checks this literal (split as it is) in the source
    return ('%s: %d fps %s Mbit/s -> %d fps %s Mbit/s, restarting the encoder in the same '
            'connection%s' % (word, old_fps, old_mbit, fps, mbit, ' (reason: %s)' % why if why else ''))


def _field(x, *names):
    for n in names:
        v = x.get(n) if isinstance(x, dict) else getattr(x, n, None)
        if v is not None:
            return v
    return None


class DdaOutput(int):
    """A ddagrab output_idx that also carries the ffmpeg args of its D3D11 device (lane t2-w, request 2).

    `int` on purpose: the display number travels through `working_pipelines`, the probes, `BetterCapture`
    and `capture_win` unchanged, and `encoder_command` puts `device_args` before the ddagrab graph.
    A monitor on DXGI adapter 1 has output_idx 0 *of that adapter*; without the device ffmpeg grabs
    output 0 of adapter 0 instead."""

    def __new__(cls, output_idx, device_args=(), name=''):
        obj = super().__new__(cls, int(output_idx))
        obj.device_args = list(device_args or ())
        obj.name = name or ''          # GDI device name (\\.\DISPLAY1) for display_mode(); '' = unknown

        return obj


def _autotune_monitor(text, analysis, autotune, log):
    """`autotune.resolve_monitor` -> DdaOutput; None when autotune has no monitor list (other OS, no DXGI).

    An unknown NAME/N prints autotune's message with the monitor list and exits with code 2 before any
    probe or connection (request 1)."""
    if not (analysis or {}).get('monitors'):
        return None
    try:
        m = autotune.resolve_monitor(analysis, text)
    except autotune.MonitorNotFound as e:
        log(str(e))
        raise SystemExit(2) from None
    if text is not None and m.get('hint'):
        log(m['hint'])
    t = autotune.ddagrab_target(m)
    return DdaOutput(t['output_idx'], t['device_args'], name=m.get('name') or '')


def resolve_monitor(args, log=print, analyse=None, analysis=None):
    """`--monitor N|NAME` (contract 9) -> the display to capture (ddagrab output_idx, 0-based, as DdaOutput
    when autotune resolved it).

    With autotune and a monitor list (Windows): `autotune.resolve_monitor` decides (index of
    `--list-monitors`, device name `\\\\.\\DISPLAY2` or `DISPLAY2`, label, monitor name); without
    `--monitor` the primary monitor, not output 0; an unknown name exits 2 with the list. The ddagrab
    index is `ddagrab_target(m)['output_idx']` (per adapter), not the monitor's flat index.
    Without autotune or its list: a number is the index itself; a name is matched in `analyse()`'s
    list if there is one, else `args.display` stays and one line says so."""
    m = getattr(args, 'monitor', None)
    display = getattr(args, 'display', 0)
    text = None if m is None or str(m).strip() == '' else str(m).strip()
    if text is None and getattr(args, 'display_given', False):
        return int(display)             # t2-w r1 m4: the sender's own --display N, as before autotune
    try:
        import autotune
        if not hasattr(autotune, 'resolve_monitor'):
            autotune = None
    except ImportError:
        autotune = None
    failed = False
    if autotune is not None and getattr(args, 'source', 'desktop') != 'test':
        if analysis is None:
            try:
                analysis = (analyse or autotune.analyse)()
            except Exception:  # autotune must never stop the picture: the old lookup below says what it streams
                analysis, failed = None, True
        if isinstance(analysis, dict):
            got = _autotune_monitor(text, analysis, autotune, log)
            if got is not None:
                return got
    if text is None:
        return display
    if text.isdigit():
        return int(text)
    monitors = None
    try:
        if failed:
            raise RuntimeError('monitor list failed above')
        if analysis is None:
            if analyse is None:
                import autotune
                analyse = autotune.analyse
            analysis = analyse()
        monitors = _field(analysis, 'monitors')
    except Exception:  # autotune missing or failing: the line below says which screen is streamed
        monitors = None
    for pos, mon in enumerate(monitors or ()):
        name = _field(mon, 'name', 'device', 'id')
        if name is not None and str(name).strip().lower() == text.lower():
            idx = _field(mon, 'index', 'monitor', 'output_idx')
            return int(idx) if isinstance(idx, int) else pos
    log('Monitor %r not found%s; streaming display %d instead.'
        % (text, '' if monitors else ' (no monitor list from autotune)', display))
    return display


def plan_display(args, capture, encoder):
    """Display for one session: `--monitor` wins; else `Pipeline.monitor` of the plan pipeline that runs.

    A display resolved by autotune (DdaOutput, with its adapter's device) is the plan's monitor already;
    it is kept so the device args reach the command."""
    if isinstance(getattr(args, 'display', None), DdaOutput):
        return args.display
    if getattr(args, 'monitor', None) is None and not getattr(args, 'display_given', False):
        for p in getattr(getattr(args, 'plan', None), 'pipelines', None) or ():
            if (getattr(p, 'capture', None), getattr(p, 'encoder', None)) == (capture, encoder):
                mon = getattr(p, 'monitor', None)
                if isinstance(mon, int) and not isinstance(mon, bool):
                    return mon
                break
    return args.display


def plan_order(pairs, plan):
    """Yield the working (capture, encoder) pairs in the plan's order, probing lazily.

    Pairs the plan names come first in its order (a plan pair that does not work is skipped); the rest
    follow in the default order."""
    wanted = [(p.capture, p.encoder) for p in (getattr(plan, 'pipelines', None) or ())]
    if not wanted:
        yield from pairs
        return
    it = iter(pairs)
    seen = []
    done = set()
    for w in wanted:
        if w in done:
            continue
        while w not in seen:
            nxt = next(it, None)
            if nxt is None:
                break
            seen.append(nxt)
        if w in seen:
            done.add(w)
            yield w
    for p in seen:
        if p not in done:
            yield p
    for p in it:
        if p not in done:
            yield p


def predict360_ms(args, stats):
    """Contract 15: `--predict360-ms` as a number, or for 'auto' the session's measured `lat_total_p95_ms`
    (contract 10) when present, else 50 ms."""
    value = getattr(args, 'predict360_ms', 'auto')
    if value != 'auto':
        return float(value)
    measured = stats.get('lat_total_p95_ms')
    return float(measured) if measured else PREDICT360_DEFAULT_MS


def player360_keys():
    """The player's keys (pause, seek, recentre, quit) only from a real Windows console."""
    stdin = sys.stdin
    return os.name == 'nt' and stdin is not None and stdin.isatty()


PLAYER360_STOPPED = '360 player stopped'   # session err when the player died; _stream_one counts them
WORLD_STOPPED = 'fixed-in-space screen stopped'   # the same for --world's frame source
PLAYER360_MAX_DEATHS = 3                   # review t5a-s5 m6: player deaths in a row before the run ends
PLAYER360_GOOD_RUN_S = 30.0                # review t5a-s6 m2: a stop after this long with pictures starts the count again


def new_player360(args, fps, stats, ffmpeg=None):
    """Contract 15: the 360 player for one encoder. The head pose comes from `stats` (set by reader_loop);
    `args.player360_factory` (tests) replaces `vr360.player.Player360`. The file's probe is kept in
    `args.play360_info`, so a restart does not probe again."""
    factory = getattr(args, 'player360_factory', None)
    if factory is None:
        from vr360.player import Player360 as factory

    def pose_fn():
        return stats.get('pose'), stats.get('pose_t')
    player = factory(args.play360, fps=fps, fov=args.fov360, predict_ms=predict360_ms(args, stats),
                     pose_fn=pose_fn, log=print, ffmpeg=ffmpeg,
                     info=getattr(args, 'play360_info', None))
    args.play360_info = player.info
    return player


_PARK_LINE = threading.Lock()      # taken once: the frame log's single line about the dead-man stop


def send_video(sock, au, pts, key, log=None, kind='capture'):
    """Log an outgoing AU before writing; size/recovery policy belongs to encoder_reader.
    Fix D6 (adversary of #64, minor-1): after dead-man the frame log gets one summary line for the whole process,
    never an 'attempt' line per frame, and the thread parks before a frame is logged or sent."""
    if log is not None and deadman_stopping() and _PARK_LINE.acquire(blocking=False):
        log('video_tx state=parked kind=%s reason=deadman: no frame leaves after the dead-man stop' % kind)
    park_if_stopping()
    message = ep.video_msg(au, pts, key)
    if log is not None:
        log('video_tx state=attempt mono_us=%d pts_us=%d kind=%s key=%d '
            'au_bytes=%d payload_bytes=%d wire_bytes=%d' %
            (time.monotonic_ns() // 1000, pts, kind, key, len(au),
             len(message) - ep.HDR_SIZE, len(message)))
    goggles_send(sock, message)


def new_world_source(args, fps, stats, ffmpeg):
    """--world: the fixed-in-space screen is the frame source (contract 15, like the 360 player). It grabs the
    screen itself (`args.capture`, else this system's first grabber) and draws it from the head pose."""
    import world_screen
    world_screen.start_keys(args.world_screen, args.on_stats)
    grab = world_screen.grab_command(ffmpeg, args.source, args.capture or CAPTURES[0], args.display, fps)
    return world_screen.WorldSource(args.world_screen, grab, fps, lambda: stats.get('pose'), log=args.on_stats,
                                    creationflags=NO_WINDOW)


def session(args, ffmpeg, capture, encoder, fps):
    """One connection to the goggles with one grabber + encoder.

    Returns a dict: reason ('lost' = goggles gone, 'ended' = ffmpeg stopped, 'blind' = the
    goggles never displayed a frame), shown, sent, seconds, err.
    """
    park_if_stopping()                   # fix D6: no new connection, capture or head-tracking request after dead-man
    pan_port = 0
    if getattr(args, 'pan', False) and capture in ('x11grab', PIPEWIRE) and args.source != 'test':
        with socket.socket() as probe_sock:
            probe_sock.bind(('127.0.0.1', 0))
            pan_port = probe_sock.getsockname()[1]
        args.headtrack = True
    # FLV capture stamps count ms from this Unix second; 100000 s back keeps them far from a 0-based
    # tag time (no stamp) and inside the 32-bit FLV millisecond field
    epoch = int(time.time()) - 100000
    display = plan_display(args, capture, encoder)

    native_sck = args.source == 'desktop' and capture == 'sck'
    play360 = capture == PIPE360
    world = play360 and getattr(args, 'world_screen', None) is not None    # --world rides the same path
    holder = {'player': None, 'portal': None}    # contract 15: the 360 player of the running encoder; L5: the portal
    portal_on = capture == PIPEWIRE and args.source != 'test'
    framing = 'annexb' if play360 and not world else getattr(args, 'framing', None) or DEFAULT_FRAMING
    # lane L2b: hand each raw picture on when its last byte is in (packet sizes from ffmpeg); else the next-AUD cut
    sized, hand_over = sized_cut_possible(args, ffmpeg, encoder, framing)
    sized_ok = sized       # lead 20 item 6: per start, only where sized_cut_applies (see start_pipeline)
    if hand_over and not getattr(args, 'quiet', False):
        print(hand_over)
    buffer_said = [None]

    def command(fps, pipe_input=()):
        if native_sck:
            return native_command(fps, args.mbit, display, args.keyframe_seconds,
                                  frames=args.frames, encoder=encoder, zoom=getattr(args, 'zoom', 1.0),
                                  low_latency=getattr(args, 'low_latency', False))
        # the current plan (a step changes it) gives this encoder's preset and the VBV size (request 5)
        preset, vbv_frames = plan_encoder_numbers(getattr(args, 'plan', None), encoder)
        gpu_path, native = session_gpu_chain(encoder, display, getattr(args, 'gpu_paths', None)) \
            if capture == 'ddagrab' else (False, False)
        if capture == 'ddagrab' and not gpu_path and encoder in (getattr(args, 'gpu_paths', None) or ()):
            args.on_stats('the screen is no longer %dx%d: %s goes on by the copy path (the chain probed for this '
                          'size)' % (WIDTH, HEIGHT, encoder))
        # u164-vbv V3: the buffer of this start (a step re-sizes it from the new bitrate), said when it changes
        said = encoder_buffer_line(args.mbit, fps, encoder, vbv_frames, getattr(args, 'vbv_ms', None) or 0,
                                   getattr(args, 'idr_cap_steps', 0))
        if said and said != buffer_said[0]:
            buffer_said[0] = said
            args.on_stats(said)
        return encoder_command(ffmpeg, args.source, fps, args.mbit, display, args.keyframe_seconds,
                               encoder_preset=preset, vbv_frames=vbv_frames,
                               vbv_ms=getattr(args, 'vbv_ms', None) or 0,
                               cap_steps=getattr(args, 'idr_cap_steps', 0),
                               frames=args.frames, encoder=encoder, capture=capture,
                               zoom=getattr(args, 'zoom', 1.0),
                               x264_threads=getattr(args, 'x264_threads', 1),
                               region=getattr(args, 'region', None), pan_port=pan_port,
                               gpu_path=gpu_path, native=native,
                               framing=framing, stamp_epoch=epoch, pipe_input=pipe_input, size_lines=sized)

    def start_pipeline(fps):
        """Spawn ffmpeg and its stderr drain, queue and reader; returns (proc, err_tail, fq)."""
        try:
            player = ((new_world_source if world else new_player360)(args, fps, stats, ffmpeg)
                      if play360 else None)
        except Exception as e:     # decode.Refused (not a 360 video) or a broken file: one line
            raise StreamError(str(e).splitlines()[0] if str(e) else repr(e)) from e
        nonlocal sized
        sized = sized_ok and sized_cut_applies(args, capture, display, fps)
        portal = None
        if portal_on:
            import capture_pipewire
            # L5: the helper shares the screen first (the portal's dialog on the first run), then says its size
            portal = capture_pipewire.PortalCapture(fps, capture_pipewire.token_path(), log=args.on_stats)
            try:
                portal.start()
            except capture_pipewire.PortalError as e:
                raise StreamError('screen share (PipeWire): %s' % e) from e
        cmd = command(fps, player.input_args() if player is not None else
                      portal.input_args() if portal is not None else ())
        if world and encoder == 'libx264' and getattr(args, 'x264_threads', 1) > 1:
            cmd[cmd.index('ultrafast')] = 'superfast'   # --world: sliced threads leave time for it (see parse_args)
        capture_clock = CaptureClock(epoch=epoch if encoder in STAMPED_ENCODERS else None)    # spawn anchor: perf_counter right before ffmpeg starts
        try:
            p = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, bufsize=0,
                                 stdin=portal.stdout if portal is not None else
                                 subprocess.PIPE if player is not None else None, creationflags=NO_WINDOW)
        except BaseException:
            if portal is not None:
                portal.stop()
            raise
        if portal is not None:
            portal.handed_over()
            holder['portal'] = portal
        # ffmpeg blocks when nobody reads its stderr and the 4 KB pipe fills (train-1 D1)
        sizes = SizeLines() if sized else None
        tail = StderrTail(p.stderr, sizes=sizes)
        tail.start()
        pts = PtsClock()
        if player is not None:
            try:
                player.start(p.stdin, keys=player360_keys(), pos_s=getattr(args, 'play360_pos', 0.0))
            except Exception as e:
                p.kill()
                tail.join(1.0)
                raise StreamError(str(e).splitlines()[0] if str(e) else repr(e)) from e
            holder['player'] = player
            pts = RenderPts(player, pts)              # pts = the moment the view was rendered (contract 7)
            stats['capture_clock'] = RENDER_CLOCK
        stats['render_pts'] = pts if player is not None else None
        q = FreshQueue(fps, args.keyframe_seconds)
        threading.Thread(target=encoder_reader,
                         args=(p.stdout, q, PileUpGuard(), stats, pts),
                         kwargs={'on_key': getattr(args, 'on_keyframe', None),
                                 'capture_clock': capture_clock, 'sizes': sizes, 'native': native_sck,
                                 'log': None if getattr(args, 'quiet', False) else print},
                         daemon=True).start()
        return p, tail, q

    def stop_player():
        portal, holder['portal'] = holder['portal'], None
        if portal is not None:
            portal.stop()
        player, holder['player'] = holder['player'], None
        if player is not None:
            args.play360_pos = player.media_time()   # the next encoder goes on from here
            player.stop()

    def stop_pipeline(p, tail):
        stop_player()
        p.kill()
        try:
            p.wait(timeout=3)
        except subprocess.TimeoutExpired:
            pass
        tail.join(1.0)

    park_if_stopping()
    try:
        sock = socket.create_connection((args.host, args.port), timeout=10)
    except OSError as e:
        raise GogglesLost('cannot reach the receiver in the goggles (%s)' % e)
    sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
    sock.settimeout(None)
    stats = dict(window=FrameWindow(), paused=False, sent=0, keys=0, filler_bytes=0, stale_dropped=0, bytes=0, shown=0, dropped=0, decode_us=0, pose=None, info=None,
                 goggles_log=[], lost=False, idr_over_cap=0,
                 latency=latency.FrameJoin(), lat_lock=threading.Lock(),
                 recorder=getattr(args, 'recorder', None))
    stats.update(dict.fromkeys(LAT_KEYS))
    last_ping = 0.0
    stop = threading.Event()
    result = dict(reason='ended', shown=0, sent=0, seconds=0.0, err='')
    proc = None
    pan = None
    # stage L6: one rate for the grabber, the encoder's GOP/VBV, FreshQueue's age limit, EP_STREAM and the plan
    fps = capture_rate(args, capture, display, fps, args.on_stats)
    tester = tester_encoder_line(args, fps, encoder)       # review 34 m: the rate the encoder gets
    if tester:
        args.on_stats(tester)
    # stage L5: under --web360 a later mode change (by anybody) restarts the capture once with the new size/rate
    mode_watch = None
    if getattr(args, 'web360', None) and capture == 'ddagrab' and getattr(display, 'name', ''):
        from web360.display import ModeWatch
        mode_watch = ModeWatch(lambda: display_mode(display))
    args.capture_follows_refresh = capture_follows_refresh(args, capture, display)     # review u166-8k m4
    frame_log = args.on_stats if getattr(args, 'log_frames', False) else None
    try:
        if frame_log is not None:
            frame_log('video_tx_session capture=%s encoder=%s fps=%d mbit=%g display=%d' %
                      (capture, encoder, fps, args.mbit, display))
        goggles_send(sock, ep.stream_msg(WIDTH, HEIGHT, fps))
        if args.headtrack:
            goggles_send(sock, ep.ctrl_msg(ep.EP_OP_HEADTRACK, 1))
        opentrack = OpentrackForwarder(args.opentrack_port)
        t = threading.Thread(target=reader_loop, args=(sock, stats, opentrack, stop, args.on_goggles_log),
                             daemon=True)
        t.start()
        proc, err_tail, fq = start_pipeline(fps)
        if pan_port:
            pan = PanController(pan_port, stats, ppd=args.pan_ppd, invert_yaw=args.pan_invert_yaw,
                                invert_pitch=args.pan_invert_pitch)
            pan.start()
        last_plan_check = time.monotonic()
        t0 = time.monotonic()
        tell_plan(args, 'session_start', 'web360' if getattr(args, 'web360', None) else
                  'play360' if play360 else 'desktop')       # u164-smooth S1: warm-up of the fps rule
        last = t0
        if getattr(args, 'latprobe', 0) and getattr(args, 'latprobe_deadline', None) is None:
            args.latprobe_deadline = t0 + args.latprobe       # contract 14: the clock starts with the picture
        confirmed = False
        shown_seen, unshown_since, unshown_sent = 0, None, 0     # t3-b: frames sent since `shown` last grew
        unshown_times = deque()          # t3-b r2: send times of those frames, the last SHOWN_STALL_S only
        back_s = getattr(args, 'shown_back_s', None)     # t3-b: set by _stream_one in RETRY (the one retry)
        back_from = getattr(args, 'shown_back_from', None) or t0     # t3-b r1: counted from the picture stop
        monitor = getattr(args, 'health_monitor', None)
        pause_au = getattr(args, 'pause_frame', None)
        pause_clock = PtsClock()
        last_pause_send = 0.0
        idle = getattr(args, 'idle_watch', None)
        idle_au = getattr(args, 'idle_frame', None)
        while not stop.is_set():
            item = fq.get(0.5)
            park_if_stopping()           # fix D6: no restart reason, no line, no byte after dead-man
            if monitor is not None:
                stats['health'] = monitor.health
            if idle is not None:
                idle.poll()
            heat = monitor is not None and monitor.paused
            idled = idle is not None and idle.paused
            if heat or idled:
                # no video while paused; the dark frame goes out once a second
                stats['paused'], stats['pause_reason'] = True, ('health' if heat else 'idle')
                fq.wait_for_key(time.monotonic(), held=True)
                item = None if item is not FreshQueue.END else item
                au = pause_au if heat else (idle_au or pause_au)
                if au and time.monotonic() - last_pause_send >= 1.0:
                    send_video(sock, au, pause_clock.next(), True, frame_log,
                               kind='health' if heat else 'idle')
                    last_pause_send = time.monotonic()
            else:
                stats['paused'], stats['pause_reason'] = False, None
            deadline = getattr(args, 'latprobe_deadline', None)
            if deadline is not None and time.monotonic() >= deadline:
                result['reason'] = 'probe done'
                break
            player = holder['player']
            if player is not None:
                if player.quit_requested.is_set():
                    result['reason'] = 'player quit'
                    break
                if player.error is not None or not player.alive:
                    result['err'] = '%s: %s' % (WORLD_STOPPED if world else PLAYER360_STOPPED, player.error or 'no reason given')
                    break
            if item is FreshQueue.END:
                if stats.get('reader_err'):
                    result['err'] = stats['reader_err']
                portal = holder['portal']
                gone = portal.ended() if portal is not None else None
                if gone is not None:
                    # L5: the helper stopped (share revoked, dialog refused...): its line; a fatal one ends the run
                    if gone.fatal:
                        raise StreamError('screen share (PipeWire): %s' % gone)
                    result['err'] = ('screen share (PipeWire): %s %s' % (gone, result['err'])).strip()
                break
            if fq.pileup:
                args.on_stats(f'pile-up guard: the encoder delivered over {GUARD_FPS} fps for '
                              f'{GUARD_WINDOW_S * GUARD_WINDOWS} s, restarting the pipeline')
                result['reason'], result['err'] = 'restart', 'pile-up guard'
                break
            over_cap = stats.pop('step_down', False)
            if over_cap:
                args.idr_cap_steps = getattr(args, 'idr_cap_steps', 0) + 1     # M1: the next buffer is smaller
            plan = getattr(args, 'plan', None)
            new_plan, step_word = None, 'autotune step-down'
            if plan is not None and (over_cap or time.monotonic() - last_plan_check >= PLAN_CHECK_S):
                last_plan_check = time.monotonic()
                new_plan = ask_step_down(plan, stats, args.on_stats)
                if new_plan is None and not over_cap:
                    # request 6: no step down in this tick -> may the plan go one step back up?
                    new_plan = ask_step_up(plan, stats, args.on_stats, getattr(args, 'user_fps', 0) or 0)
                    if new_plan is not None:
                        step_word = 'autotune step-up'
            cap_note = ('picture of %d bytes over the goggles\' 1 MiB limit dropped (not sent, nor the pictures '
                        'after it up to the next keyframe that fits)' % stats.get('idr_over_cap_bytes', 0))
            if over_cap and new_plan is None:
                old = args.mbit
                args.mbit = round(args.mbit * STEP_DOWN, 2)     # the sender's own step without a plan
                args.on_stats('%s; bitrate %s -> %s Mbit/s, restarting the pipeline' % (cap_note, old, args.mbit))
                result['reason'], result['err'] = 'restart', 'idr over cap'
                break
            if new_plan is not None:
                # t2-a stage 7: the plan's step-down restarts only ffmpeg; the connection stays and the
                # goggles get EP_STREAM again with the new rate before the first picture of the new encoder
                old_fps, old_mbit = fps, args.mbit
                fps = capture_rate(args, capture, display, apply_plan(args, new_plan, fps), args.on_stats)
                args.on_stats(step_line(cap_note if over_cap else step_word, old_fps, old_mbit, fps, args.mbit,
                                        new_plan))
                stop_pipeline(proc, err_tail)
                proc = None
                goggles_send(sock, ep.stream_msg(WIDTH, HEIGHT, fps))
                proc, err_tail, fq = start_pipeline(fps)
                counter = 'step_ups' if step_word == 'autotune step-up' else 'step_downs'
                stats[counter] = stats.get(counter, 0) + 1
                continue
            if mode_watch is not None and mode_watch.changed():
                args.on_stats('the monitor mode changed (now %dx%d at %d Hz), restarting the screen capture'
                              % mode_watch.base)
                result['reason'], result['err'] = 'restart', 'display mode changed'
                break
            better = getattr(args, 'better_capture', None)
            if better is not None and better.ready.is_set():
                args.on_stats('%s + %s works again (probe ok), restarting the pipeline with it' % better.found)
                result['reason'], result['err'] = 'restart', 'better capture'
                break
            if not stats['paused'] and fq.stalled(time.monotonic()):
                last_err = err_tail.last() or 'no message from ffmpeg'
                args.on_stats(f'encoder stalled: no picture from ffmpeg for {STALL_S:.0f} s while not paused '
                              f'(ffmpeg still running; last ffmpeg line: {last_err[:160]}), restarting the pipeline')
                result['reason'], result['err'] = 'restart', 'encoder stalled'
                break
            if fq.need_restart(time.monotonic()):
                args.on_stats('no keyframe after dropping late frames, restarting the pipeline')
                result['reason'], result['err'] = 'restart', 'no keyframe after drop'
                break
            if time.monotonic() - last_ping >= PING_S:
                # pinged from this thread only: two writers on one socket would interleave messages
                goggles_send(sock, ep.ping_msg(perf_us()))
                last_ping = time.monotonic()
            if item is not None:
                (au, pts), key = item
                send_video(sock, au, pts, key, frame_log)
                # pts is a capture time only with a trusted capture clock (wall/qpc). Annex-B pts is the
                # read time and a 'spawn' pts counts the ffmpeg startup: both give send->push, never an
                # unmeasured capture->push (line, lat_total_p95_ms, plan.step_down)
                with stats['lat_lock']:
                    t_send = perf_us()
                    trusted = stats.get('capture_clock') in CaptureClock.TRUSTED_MODES + (RENDER_CLOCK,)
                    render_pts = stats.get('render_pts')      # t5a-s5 m1: a read-time pts is not trusted
                    if trusted and render_pts is not None and not render_pts.trusted(pts):
                        trusted = False
                    stats['latency'].sent(pts, t_send, pts if trusted else None)
                if stats['recorder'] is not None:
                    stats['recorder'].sent(pts, t_send, len(au), key, au=au)
                stats['sent'] += 1
                stats['keys'] += key
                stats['bytes'] += len(au)
            stats['stale_dropped'] = fq.dropped
            stats['pause_held'] = fq.held
            now = time.monotonic()
            if not confirmed and stats['shown'] >= 30:
                confirmed = True
                tell_plan(args, 'picture_confirmed')
                args.on_picture(capture, encoder, fps, stats)
            # t3-b (#76): the guard never runs while paused (health, idle, the 360 player's own pause)
            held = stats['paused'] or bool(getattr(holder['player'], 'paused', False))
            if back_s is not None:
                # t3-b r2 (RETRY): success is the confirmed picture, not one shown frame; the deadline counts from
                # the picture stop across everything, a pause does not extend it
                if confirmed:
                    back_s = None
                    args.picture_back = True     # t3-b r3: the one event that promotes RETRY -> RECOVERED
                    args.on_stats(f'{PICTURE_BACK}: the goggles show the picture again')
                elif now - back_from >= back_s:
                    result['reason'], result['err'] = 'restart', PICTURE_NOT_BACK
                    break
            if held or not confirmed or stats['shown'] > shown_seen:
                shown_seen, unshown_since, unshown_sent = stats['shown'], None, stats['sent']
                unshown_times.clear()
            elif stats['sent'] > unshown_sent:
                # t3-b r2: `unshown_since` is the FIRST sent frame not shown yet; a gap in sending never moves it
                if unshown_since is None:
                    unshown_since = now
                unshown_sent = stats['sent']
                unshown_times.append(now)
                while unshown_times[0] < now - SHOWN_STALL_S:
                    unshown_times.popleft()
                # The evidence must be a frame that had SHOWN_ACK_S for its ack. A frame sent just now (the first
                # one after an encoder gap) cannot have been acked yet, so it alone never fires the guard; frames
                # from before such a gap (older than SHOWN_STALL_S) are not evidence about the picture now.
                # The allowance is at most half the window (only shorter windows of tests need that).
                ack_s = min(SHOWN_ACK_S, SHOWN_STALL_S / 2)
                if now - unshown_since >= SHOWN_STALL_S and unshown_times[0] <= now - ack_s:
                    args.on_stats(f'{PICTURE_STOPPED}: the goggles showed no new frame for {SHOWN_STALL_S:.0f} s '
                                  f'while the PC kept sending')
                    result['reason'], result['err'] = 'restart', PICTURE_STOPPED
                    result['stopped_at'] = now
                    break
            if not confirmed and now - t0 > args.blind_seconds and stats['sent'] > fps * 3:
                result['reason'] = 'blind'
                break
            if now - last >= 3:
                dt = now - last
                line = ("send %5.1f fps avg | %5.1f Mbit/s | keys %d | late-dropped %d | shown %d dropped %d"
                        " decode %dus"
                        % (stats['sent'] / max(now - t0, 1e-6), stats['bytes'] * 8 / dt / 1e6, stats['keys'],
                           stats['stale_dropped'], stats['shown'], stats['dropped'], stats['decode_us']))
                w = stats['window'].summary()
                stats.update(w)
                stats['send_fps'] = (stats['sent'] - stats.get('sent_prev', 0)) / dt
                stats['sent_prev'] = stats['sent']
                with stats['lat_lock']:
                    lat = stats['latency'].stats()
                    lat_line = stats['latency'].line(lat)
                stats.update(lat)
                line += ' | ' + lat_line + stats_tail(stats, w)
                player = holder['player']
                if player is not None:
                    player.predict_ms = predict360_ms(args, stats)
                    line = player.status_line() + ' | ' + line
                args.on_stats(line)
                stats['bytes'] = 0
                last = now
    except OSError as e:
        stats['lost'] = True
        result['err'] = result['lost_cause'] = str(e)      # #153: lost_cause without the ffmpeg tail added below
    finally:
        result['seconds'] = time.monotonic() - (locals().get('t0') or time.monotonic())
        stop_player()
        if proc is not None:
            proc.kill()
            try:
                proc.wait(timeout=3)
            except subprocess.TimeoutExpired:
                pass
            tail = locals().get('err_tail')
            if tail is not None:
                tail.join(1.0)
                result['err'] = (result['err'] + ' ' + tail.text()[-800:]).strip()
        stop.set()
        if pan is not None:
            pan.stop.set()
        try:
            sock.close()
        except OSError:
            pass
    result['shown'], result['sent'] = stats['shown'], stats['sent']
    result['idr_over_cap'] = stats['idr_over_cap']
    result['fps'], result['step_downs'] = fps, stats.get('step_downs', 0)
    with stats['lat_lock']:
        result.update(stats['latency'].stats())         # contract 10 keys, also for a short session
    result['goggles_log'] = stats['goggles_log'][-12:]
    if stats['lost'] and result['reason'] not in ('blind', 'restart'):
        result['reason'] = 'lost'
    return result


LATPROBE_SESSION_ENV = 'GGL_LATPROBE_SESSION'     # set by tools/latprobe/run_goggles.py (t2-c)


class RunDirWriter:
    """Contract 14: the sent AUs with send times, the PONGs and the EP_FRAMEs, as csv in a run dir.

    Read by tools/latprobe/analyze.py with the column meanings of latprobe's own writer:
    - sends.csv (i, pts, t_read, bytes, key): `pts` is the SEND time (analyze takes it as the send
      time and as the key of frames.csv); `t_read` is the pts on the wire (contract 7: the capture
      time with a trusted capture clock, else the read time). analyze never reads `t_read`.
    - frames.csv (pts, t_recv, t_shown, decode_us, convert_us, queue_depth, dropped, t_pc_arrival):
      the EP_FRAME's wire pts is translated to the send time of that AU, so it matches sends.csv;
      `t_pc_arrival` is when the message reached the PC. A frame for an AU not recorded is skipped.
    - pongs.csv (t_pc, t_dev, t_pc_recv), meta.json.
    Times are perf_counter (QPC) microseconds."""
    SEND_COLS = ('i', 'pts', 't_read', 'bytes', 'key')
    FRAME_COLS = ('pts', 't_recv', 't_shown', 'decode_us', 'convert_us', 'queue_depth', 'dropped')
    FRAME_HEAD = FRAME_COLS + ('t_pc_arrival',)
    MAX_PENDING = 4096          # wire pts -> send time kept for AUs the goggles have not reported yet

    def __init__(self, path, meta=None):
        self.path = Path(path)
        self.path.mkdir(parents=True, exist_ok=True)
        self.lock = threading.Lock()
        self.n = 0
        self.send_of = OrderedDict()
        self.files = {}
        for name, head in (('sends', ','.join(self.SEND_COLS)), ('pongs', 't_pc,t_dev,t_pc_recv'),
                           ('frames', ','.join(self.FRAME_HEAD))):
            fh = open(self.path / (name + '.csv'), 'w', newline='', encoding='utf-8')
            fh.write(head + '\n')
            self.files[name] = fh
        # sent.h264: the AUs as sent (Annex B), so run_goggles can decode segment A (request 7)
        self.files['h264'] = open(self.path / 'sent.h264', 'wb')
        # request 7: run_goggles checks that this process (it holds the connection to the receiver) and
        # the session id it put into the env started this run dir; no env -> null (the probe refuses)
        meta = dict(meta or {})
        meta.setdefault('pid', os.getpid())
        meta.setdefault('session_id', os.environ.get(LATPROBE_SESSION_ENV) or None)
        self.meta = meta
        (self.path / 'meta.json').write_text(json.dumps(meta), encoding='utf-8')

    def update_meta(self, **kw):
        """Rewrite meta.json when a value changed: `fps` = the frame rate the stream really runs at (the start
        plan's, then each step), which run_goggles hands to analyze (t2-w r1 m2: not the CLI's 0)."""
        with self.lock:
            if all(self.meta.get(k) == v for k, v in kw.items()):
                return
            self.meta.update(kw)
            (self.path / 'meta.json').write_text(json.dumps(self.meta), encoding='utf-8')

    def _row(self, name, *vals):
        with self.lock:
            fh = self.files.get(name)
            if fh is not None:
                fh.write(','.join(str(int(v)) for v in vals) + '\n')
                if name == 'frames':
                    fh.flush()      # the probe waits for the first EP_FRAME row while the session runs

    def sent(self, pts, t_send_us, size, key, au=None):
        """pts: the pts sent on the wire; t_send_us: when the AU went onto the socket; au: its bytes."""
        with self.lock:
            i, self.n = self.n, self.n + 1
            self.send_of[pts] = t_send_us
            while len(self.send_of) > self.MAX_PENDING:
                self.send_of.popitem(last=False)
            fh = self.files.get('h264')
            if au and fh is not None:
                fh.write(au)
        self._row('sends', i, t_send_us, pts, size, key)

    def pong(self, t_pc, t_dev, t_pc_recv):
        self._row('pongs', t_pc, t_dev, t_pc_recv)

    def frame(self, fr, t_pc_arrival):
        with self.lock:
            t_send = self.send_of.pop(fr['pts'], None)
        if t_send is None:
            return
        self._row('frames', t_send, *[fr[c] for c in self.FRAME_COLS[1:]], t_pc_arrival)

    def close(self):
        with self.lock:
            files, self.files = self.files, {}
        for fh in files.values():
            fh.close()


# web360: lane t3-a stage 4. With --web360 the head pose the sender already receives turns the 360 view of
# deovr.com or youtube.com in our own browser on the streamed monitor (web360.session.Web360Session). Nothing new
# goes to the goggles: they get the ordinary screen stream. Plan: docs/wip/train-plan/t3-a-web360.md.
_WEB360_OPEN = []   # web360: sessions not stopped yet; closed at interpreter exit as the last belt


def _web360_close_all():
    """web360: atexit belt, so the browser never outlives the program (stop() is safe twice)."""
    while _WEB360_OPEN:
        s = _WEB360_OPEN.pop()
        try:
            s.stop()
        except Exception:  # noqa: BLE001 - exit path: nothing to tell
            pass


def web360_check(args, error):
    """web360: refusals of `parse_args` (`error` = parser.error): the OS, the start, --play360, the view, Chrome/Edge."""
    if not WEB360_OS:
        error('--web360 (the 360 site mode) runs on Windows only for now: nothing was started')
    if args.play360:
        error('--web360 and --play360 cannot run together: choose one')
    if not args.web360.strip():
        error('--web360 needs deovr, youtube or a web address')
    from web360.session import start_url
    try:
        start_url(args.web360)
    except ValueError:
        error('--web360 must be deovr, youtube or a web address, not %r' % args.web360)
    if not WEB360_VIEW_MIN <= args.web360_fov <= WEB360_VIEW_MAX:
        error('--web360-fov must be between %g and %g degrees' % (WEB360_VIEW_MIN, WEB360_VIEW_MAX))
    from web360.browser import find_browser
    if not find_browser():
        error('--web360 needs Google Chrome or Microsoft Edge on this PC; install Chrome and start again')
    args.headtrack = True      # the head pose comes with the ordinary stream


def web360_monitor_rect(args, analysis):
    """web360: {'left','top','width','height'} of the streamed monitor from autotune's list; None = the primary
    monitor (no list: other OS, DXGI failed). Coordinates as DXGI gives them (DPI scaling: not verified)."""
    if not isinstance(analysis, dict) or not analysis.get('monitors'):
        return None
    m = None
    text = getattr(args, 'monitor', None)
    if (text is None or str(text).strip() == '') and getattr(args, 'display_given', False):
        m = {'adapter_index': 0, 'output_index': int(args.display)}    # the old --display N: adapter 0's output
    else:
        try:
            import autotune
            m = autotune.resolve_monitor(analysis, text)
        except Exception:  # noqa: BLE001 - the window then opens on the primary monitor
            return None
    for a in analysis.get('adapters') or ():
        if (a.get('index') or 0) != (m.get('adapter_index') or 0):
            continue
        for o in a.get('outputs') or ():
            if (o.get('index') or 0) == (m.get('output_index') or 0) and o.get('width') and o.get('height'):
                return {k: int(o.get(k) or 0) for k in ('left', 'top', 'width', 'height')}
    return None


class Web360Link:
    """web360: one browser per program. Started at the first confirmed picture, fed the newest session's stats
    (a restart or a reconnect makes a new stats dict), kept over a reconnect, stopped once."""

    def __init__(self, args, log=print):
        self.args, self.log = args, log
        self.stats = None
        self.session = None
        self.starts = 0
        self.closer = None
        self.ended = False      # stopped, refused or the window closed: no second browser in this program
        self.pose_event = threading.Event()     # reader_loop sets it on each pose (one event over reconnects)

    def pose(self):
        s = self.stats
        return s.get('pose') if s else None

    def pose_meta(self):
        """(sequence number, perf_counter time) of the newest pose, for the web360 pump."""
        s = self.stats
        return (s.get('pose_seq'), s.get('pose_pt')) if s else (None, None)

    def lat_meta(self):
        """(latency.FrameJoin, its lock) of the newest stream, for the web360 latency line (stage L1)."""
        s = self.stats
        return (s.get('latency'), s.get('lat_lock')) if s else (None, None)

    def picture(self, stats):
        self.stats = stats
        stats['pose_event'] = self.pose_event
        if self.session is not None or self.ended:
            return
        a = self.args
        cls = WEB360_FACTORY
        if cls is None:
            from web360.session import Web360Session as cls
        self.starts += 1
        try:
            s = cls(a.web360, self.pose, monitor=getattr(a, 'web360_monitor', None),
                    view_deg=getattr(a, 'web360_fov', WEB360_VIEW_DEFAULT), say=self.log,
                    direct=getattr(a, 'web360_hook', 'on') != 'off', pose_event=self.pose_event,
                    pose_meta=self.pose_meta, lat_meta=self.lat_meta, run_dir=getattr(a, 'latprobe_dir', None),
                    predict_ms=getattr(a, 'web360_predict_ms', None), stream_stats=lambda: self.stats,
                    refresh_hz=lambda: display_refresh_hz(a),
                    heavy_film=((lambda fps, dropped: web360_heavy_film(a, fps, dropped, self.log))
                                if heavy_film_on(a) else None))
        except Exception as e:  # noqa: BLE001 - the screen stream must go on
            self.ended = True
            self.log('web360: the 360 site could not start (%s); the goggles go on showing the screen.' % e)
            return
        self.session = s
        if not _WEB360_OPEN:
            import atexit
            atexit.register(_web360_close_all)
        _WEB360_OPEN.append(s)
        try:
            ok = s.start()
        except Exception as e:  # noqa: BLE001
            ok = False
            self.log('web360: the browser did not start (%s); the goggles go on showing the screen.' % e)
        tell_plan(a, 'hold_steps')      # u164-smooth S1: the launch windows are not judged
        if not ok:
            self.stop()

    def check(self):
        """The user closed the browser window: the stream goes on as an ordinary screen stream, one line."""
        s = self.session
        fs = getattr(s, 'fs', None) if s is not None else None
        if fs is not None and fs != getattr(self, 'fs_seen', False):
            self.fs_seen = fs
            tell_plan(self.args, 'hold_steps')      # u164-smooth S1: a full-screen change is not judged
        if s is not None and not s.alive:
            self.session, self.ended = None, True
            # called from the streaming loop: the join of the browser thread must not hold the picture
            self.closer = threading.Thread(target=self._close, args=(s,), name='web360-close', daemon=True)
            self.closer.start()
            self.log('web360: the browser window is closed; the goggles go on showing the screen as usual.')

    def stop(self):
        self.ended = True
        s, self.session = self.session, None
        if s is not None:
            self._close(s)

    @staticmethod
    def _close(s):
        try:
            s.stop()
        except Exception:  # noqa: BLE001 - stop() never raises by contract; the exit path must go on
            pass
        try:
            _WEB360_OPEN.remove(s)
        except ValueError:      # the atexit belt or another close took it already
            pass


def web360_prepare(args, log=print):
    """web360: once per args, wrap `on_picture` (opens the browser) and `on_stats` (notices a closed window).
    None without --web360."""
    if not getattr(args, 'web360', None):
        return None
    link = getattr(args, 'web360_link', None)
    if link is None:
        link = args.web360_link = Web360Link(args, log)
        picture = getattr(args, 'on_picture', None) or (lambda *a: None)
        stats_line = getattr(args, 'on_stats', None) or (lambda line: None)

        def on_picture(capture, encoder, fps, stats):
            picture(capture, encoder, fps, stats)
            link.picture(stats)

        def on_stats(line):
            stats_line(line)
            link.check()
        args.on_picture, args.on_stats = on_picture, on_stats
    return link


def web360_stop(args):
    """web360: close the browser of this run; safe twice and without --web360."""
    link = getattr(args, 'web360_link', None)
    if link is not None:
        link.stop()
    hold = getattr(args, 'web360_display_hold', None)
    if hold is not None:
        hold.restore()      # stage L5: exactly once (atexit and the console handler call the same)


# web360 stage L5: the display mode for the 360 session (web360/display.py). Tests put a fake user32 here.
DISPLAY_USER32 = None
DISPLAY_STATE_PATH = None   # None = %LOCALAPPDATA%/ShramkoGogglesLink/web360-display.json
_DISPLAY_STARTUP = []       # the left-over check runs once per process


def _display_backend():
    if DISPLAY_USER32 is None and sys.platform != 'win32':
        return None
    from web360.display import Win32Display
    return Win32Display(DISPLAY_USER32)


def display_refresh_hz(args):
    """u164-q Q2b: the refresh rate (Hz) the captured monitor runs at now (EnumDisplaySettingsW current mode), None =
    unknown (other OS, no monitor name, unreadable). Read only, never changes the mode."""
    try:
        name = getattr(getattr(args, 'display', None), 'name', '')
        backend = _display_backend() if name else None
        cur = backend.current(name) if backend is not None else None
        return int(cur.hz) if cur is not None and cur.hz else None
    except Exception:  # noqa: BLE001
        return None


def display_startup(log=print):
    """Any start (stream, web360 or not): a mode left by a killed 360 session comes back, one line. Never raises."""
    if _DISPLAY_STARTUP:
        return
    _DISPLAY_STARTUP.append(True)
    try:
        backend = _display_backend()
        if backend is not None:
            from web360.display import restore_stale
            restore_stale(backend, DISPLAY_STATE_PATH, say=log)
    except Exception as e:  # noqa: BLE001 - the picture must start anyway
        log('Display mode check skipped (%s).' % e)


MATCH_AUTO = 'auto'     # 1.6.4 (u164-res): `--match-display=auto`, the launcher's default for a Goggles 3 stream


def _match_display_value(value):
    """argparse type of `--match-display=VALUE`: only 'auto' (the bare flag is the 1.6.2 switch, True)."""
    if value == MATCH_AUTO:
        return MATCH_AUTO
    raise argparse.ArgumentTypeError("only 'auto' (or the flag alone)")


class _NoMatchDisplay(argparse.Action):
    """`--no-match-display`: match_display False as before, and (u166-8k) `display_kept`: the user chose to keep
    the monitor mode, so a heavy film does not lower the refresh either."""

    def __call__(self, parser, namespace, values, option_string=None):
        namespace.match_display = False
        namespace.display_kept = True


def _web360_predict_ms(value):
    """argparse type of --web360-predict-ms (stage L3): 'auto' or 0..80."""
    from web360.predict import parse_ms
    return parse_ms(value)


def web360_display_switch(args, log=print):
    """Stage L5: `--web360` + `--web360-display auto` on a named monitor: switch once per program. True = switched
    now (the caller reads the monitor list again)."""
    if not getattr(args, 'web360', None) or getattr(args, 'web360_display', 'auto') not in ('auto', 'size'):
        return False
    if getattr(args, 'web360_display_hold', None) is not None:
        return False        # a reconnect of the launcher: the mode is held already
    name = getattr(getattr(args, 'display', None), 'name', '')
    if not name:
        return False
    try:
        backend = _display_backend()
        if backend is None:
            return False
        from web360.display import DisplayHold
        hold = DisplayHold(name, backend, say=log, path=DISPLAY_STATE_PATH,
                           kernel32=getattr(args, 'display_kernel32', None))
    except Exception as e:  # noqa: BLE001 - the picture goes on in the current mode
        log('web360: the monitor mode stays (%s).' % e)
        return False
    args.web360_display_hold = hold
    return hold.apply('auto')


def heavy_film_on(args):
    """u166-8k: the heavy-film refresh mode is on for this run: a --web360 session with `--web360-display auto` (the
    default) and no display choice of the user (`--web360-display keep|size`, the bare `--match-display`,
    `--no-match-display`: the user named the mode they want, it is not lowered behind their back)."""
    return bool(getattr(args, 'web360', None) and getattr(args, 'web360_display', 'auto') == 'auto'
                and getattr(args, 'match_display', False) is not True and not getattr(args, 'display_kept', False))


def capture_follows_refresh(args, capture, display):
    """Review u166-8k m4: True when this session's capture follows a new refresh of the monitor: ModeWatch restarts
    it (`--web360`, ddagrab, a named monitor) and `capture_rate` then reads the new rate (CAPTURE_AT_REFRESH, not the
    test picture). A fallback grabber (gdigrab after a failed ddagrab probe) keeps its rate: a 60 Hz screen under a
    100 fps capture repeats about 40 % of the pictures, worse in the goggles than the heavy film itself, so the
    heavy-film switch is not offered there (capping that grabber would need a capture restart it does not have)."""
    return bool(getattr(args, 'web360', None) and capture == 'ddagrab' and getattr(display, 'name', '')
                and CAPTURE_AT_REFRESH and getattr(args, 'source', 'desktop') != 'test')


def web360_heavy_film(args, fps, dropped, log=print):
    """u166-8k: the 360 session saw a heavy film (web360.videoq.heavy, twice in a row): the streamed monitor's refresh
    goes down to the lowest mode that still shows every film frame (web360.display.choose_film), once per program,
    through the run's DisplayHold (the restore at the end, atexit, console, deadman, note). The size never changes.
    The capture follows by itself: the mode change restarts it (ModeWatch) and `capture_rate` reads the new refresh.
    True = switched. Never raises."""
    if not heavy_film_on(args):
        return False
    if not getattr(args, 'capture_follows_refresh', False):
        log('web360: the film loses frames, but this capture does not follow a lower refresh (it is not Desktop '
            'Duplication); the monitor mode stays.')
        return False
    try:
        hold = getattr(args, 'web360_display_hold', None)
        if hold is None:
            name = getattr(getattr(args, 'display', None), 'name', '')
            backend = _display_backend() if name else None
            if backend is None:
                return False
            from web360.display import DisplayHold
            hold = args.web360_display_hold = DisplayHold(name, backend, say=log, path=DISPLAY_STATE_PATH,
                                                          kernel32=getattr(args, 'display_kernel32', None))
        return hold.lower_for_film(fps, dropped)
    except Exception as e:  # noqa: BLE001 - the film goes on in the current mode
        log('web360: the monitor refresh stays (%s).' % e)
        return False


def match_display_switch(args, log=print):
    """Train 1.6.2 `--match-display` (not with --web360: the 360 rules win): the captured monitor goes to 1920x1080
    for the session through the 360 mode's DisplayHold. True = switched now (the caller reads the monitor list
    again). `args.match_display_ok` = the monitor is at 1920x1080 for this run (switched, or already there).
    1.6.4 (u164-res): `match_display` 'auto' (the launcher's default) switches only a monitor larger than
    1920x1080 or not 16:9 (the Quality screen's condition) and never for the 360 player (it does not capture the
    monitor). R5 (lead 32, owner: minimal latency): a monitor already at 1920x1080 gets exactly what the bare flag
    gives it (no switch, `match_display_ok`, so the no-resize chain of `native_chain_on`); a smaller 16:9 or an
    unread monitor: exactly a run without the flag (no hold, the old chain)."""
    mode = getattr(args, 'match_display', False)
    if (mode is not True and mode != MATCH_AUTO) or getattr(args, 'web360', None):
        return False
    if mode == MATCH_AUTO and getattr(args, 'play360', None):
        return False
    hold = getattr(args, 'web360_display_hold', None)
    if hold is not None:
        # a reconnect of the launcher (goggles lost, dead-man round): held already, or (review 32 B1) the monitor
        # was already at 1920x1080 ('same': the hold never became active) and still reads 1920x1080 now
        ok = bool(hold.active)
        if not ok:
            try:
                from web360.display import TARGET
                cur = hold.backend.current(hold.name)
                ok = cur is not None and (cur.width, cur.height) == TARGET
            except Exception:  # noqa: BLE001 - unread now: the old chain, as a run without the flag
                ok = False
        args.match_display_ok = ok
        return False
    args.match_display_ok = False
    name = getattr(getattr(args, 'display', None), 'name', '')
    if not name:
        log('display: this monitor cannot be switched here; the mode stays.')
        return False
    try:
        backend = _display_backend()
        if backend is None:
            return False
        from web360.display import TARGET, DisplayHold, match_wanted, text
        if mode == MATCH_AUTO:
            cur = backend.current(name)
            at_target = cur is not None and (cur.width, cur.height) == TARGET     # R5: as the bare flag
            if not at_target and not match_wanted(cur):
                log('display: the monitor %s runs %s (smaller than 1920x1080, 16:9); the mode stays.'
                    % (name, text(cur) if cur else 'an unknown mode'))
                return False
        hold = DisplayHold(name, backend, say=log, path=DISPLAY_STATE_PATH,
                           kernel32=getattr(args, 'display_kernel32', None))
        args.web360_display_hold = hold
        switched = hold.apply('match')
        cur = backend.current(name)
        args.match_display_ok = bool(cur is not None and (cur.width, cur.height) == TARGET)
        return switched
    except Exception as e:  # noqa: BLE001 - the picture goes on in the current mode
        log('display: the monitor mode stays (%s).' % e)
        return False


def run(args, log=print):
    """Keep the picture in the goggles: pick a working pipeline, restart it when capture stops.

    ``args.on_stop`` (callable or None) is called once before this returns or raises.
    """
    if getattr(args, 'latprobe_dir', None) and getattr(args, 'recorder', None) is None:
        args.recorder = RunDirWriter(args.latprobe_dir, dict(latprobe=getattr(args, 'latprobe', 0),
                                                              fps=args.fps, mbit=args.mbit, source=args.source))
    _WEB360_RUN[0] = bool(getattr(args, 'web360', None))    # native_chain_on(): only a --web360 session
    display_startup(log)    # stage L5: a mode left by a killed 360 session comes back first
    # web360: the browser opens at the first picture in the goggles (Web360Link), once per program
    web360_prepare(args, log)
    keep_web360 = False
    try:
        return _run(args, log)
    # web360: the launcher reconnects with the same args after a lost connection: the browser stays for that
    except GogglesLost:
        keep_web360 = True
        raise
    finally:
        if getattr(args, 'recorder', None) is not None:
            args.recorder.close()
        monitor = getattr(args, 'health_monitor', None)
        if monitor is not None:
            monitor.close()
        on_stop = getattr(args, 'on_stop', None)
        if on_stop is not None:
            try:
                on_stop()
            except Exception as e:  # the hook must not hide the original error
                log('Stop hook failed: %s' % e)
        # web360: every other end closes the browser (normal end, Ctrl+C, StreamError, SystemExit), after the
        # goggles' stop hook above
        if not keep_web360:
            web360_stop(args)


def _analysis(log=print):
    """`autotune.analyse()` once per run, or None (autotune missing or failing: the old lookups stay)."""
    try:
        import autotune
        analyse = autotune.analyse
    except (ImportError, AttributeError):
        return None
    try:
        return analyse()
    except Exception as e:  # autotune must never stop the picture
        log('Monitor list not available (%s: %s).' % (type(e).__name__, str(e)[:160]))
        return None


def _run(args, log=print):
    ffmpeg = find_ffmpeg(args.ffmpeg)
    log('Choosing how to grab and encode the screen on this PC...')
    failed = {}                # first error per grabber that failed its probe (for the fallback note)
    args.gpu_paths = set()     # GPU encoders whose zero-copy path opened (t2-a stage 3)
    analysis = _analysis(log)                       # one DXGI walk for the monitor and the plan
    # contract 9 / request 1: --monitor (or the primary monitor) picks the captured screen; unknown -> exit 2
    args.display = resolve_monitor(args, log, analysis=analysis)
    # web360 stage L5: the monitor mode is switched BEFORE anything reads its size or rate (probes, capture rate,
    # the browser's rectangle); after a switch the monitor list is read again
    if web360_display_switch(args, log):
        analysis = _analysis(log)
        args.display = resolve_monitor(args, log, analysis=analysis)
    # train 1.6.2: `--match-display` switches the captured monitor to 1920x1080 here, before the probes read it
    if match_display_switch(args, log):
        analysis = _analysis(log)
        args.display = resolve_monitor(args, log, analysis=analysis)
    _MATCH_RUN[0] = bool(getattr(args, 'match_display_ok', False))
    # web360: the browser window goes on the streamed monitor
    if getattr(args, 'web360', None):
        args.web360_monitor = web360_monitor_rect(args, analysis)
    if args.source == 'analog':
        global ANALOG_DEVICE
        did, name = pick_analog_device(ffmpeg, getattr(args, 'analog_device', None))
        ANALOG_DEVICE = did
        log('Analog input: %s' % name)
    if getattr(args, 'play360', None) or getattr(args, 'world_screen', None) is not None:
        # contract 15: the 360 player (or --world) feeds the encoder; encoders are probed on ffmpeg's test picture
        args.headtrack = True
        if getattr(args, 'play360', None):
            args.framing = 'annexb'
        pipelines = working_pipelines(ffmpeg, 'test', args.display, args.encoder, None, log=log,
                                      failed=None, gpu_paths=None, backend=Pipe360Backend())
    else:
        pipelines = working_pipelines(ffmpeg, args.source, args.display, args.encoder, args.capture, log=log,
                                      failed=failed, gpu_paths=args.gpu_paths)
    # contract 8 (t2-a stage 7): candidate order and encoder numbers. --world keeps its own numbers (set in
    # parse_args for head-motion delay); the plan's bitrate, preset and fps steps would replace them.
    args.plan = None if getattr(args, 'world_screen', None) is not None else load_plan(args, log, ffmpeg=ffmpeg,
                                                                                         analysis=analysis)
    if args.plan is not None:
        args.user_fps = args.fps or 0       # the ceiling of an in-session step-up (request 6)
        args.fps = apply_plan(args, args.plan, args.fps, user_fps=args.fps)
        pipelines = plan_order(pipelines, args.plan)
    total = dict(sent=0, shown=0, sessions=0)
    tried = []
    probe_fn = getattr(args, 'health_probe', None)
    # each make_pause_frame may take up to 2 x 20 s with no log line; the launcher's keep-alive for the goggles'
    # watchdog stops after 45 s without main-loop progress, so mark progress before each (defect D, gate 5)
    beat = getattr(args, 'on_progress', None) or (lambda: None)
    if probe_fn is not None:
        args.health_monitor = HealthMonitor(probe_fn, log=log)
        beat()
        args.pause_frame = make_pause_frame(ffmpeg)
        if args.pause_frame is None:
            log('Could not make the pause picture; the picture will stop without a message when paused.')
        args.health_monitor.start()
    idle_min = getattr(args, 'idle_minutes', 0) or 0
    thumbs = None
    if idle_min > 0 and getattr(args, 'idle_watch', None) is None:
        args.idle_watch = IdleWatch(idle_min, log=log)
        beat()
        args.idle_frame = make_pause_frame(ffmpeg, text=IDLE_TEXT)
        beat()
        thumbs = KeyframeThumbs(ffmpeg, args.idle_watch.thumb, log=log).start()
        args.on_keyframe = thumbs.feed
    keep = KeepAwake(log=log).hold() if args.source != 'test' else None
    try:
        return _stream(args, ffmpeg, pipelines, failed, total, tried, log)
    finally:
        if keep is not None:
            keep.release()
        if thumbs is not None:
            thumbs.close()
            args.on_keyframe = None


def _stream(args, ffmpeg, pipelines, failed, total, tried, log):
    while True:
        upgrade = _stream_pipelines(args, ffmpeg, pipelines, failed, total, tried, log)
        if total.pop('done', False):
            return total
        if not upgrade:
            raise StreamError('could not get a picture into the goggles with any encoder (tried: %s)'
                              % (', '.join(tried) or 'none worked on this PC'))
        log('%s works again; switching back to it.' % CAPTURES[0])
        failed.clear()
        pipelines = working_pipelines(ffmpeg, args.source, args.display, args.encoder, args.capture,
                                      log=log, failed=failed, gpu_paths=getattr(args, 'gpu_paths', None))
        pipelines = plan_order(pipelines, getattr(args, 'plan', None))


def _stream_pipelines(args, ffmpeg, pipelines, failed, total, tried, log):
    """Run the pipelines in order; True when a better grabber works again (start over)."""
    for capture, encoder in pipelines:
        note = None if args.capture else fallback_note(capture, encoder, failed)
        better = None
        if note:
            log(note)
            better = BetterCapture(ffmpeg, args.source, args.display,
                                   [args.encoder] if args.encoder else ENCODERS).start()
        args.better_capture = better
        try:
            if _stream_one(args, ffmpeg, capture, encoder, total, tried, log):
                return True
            if total.get('done'):
                return False
        finally:
            if better is not None:
                better.close()
            args.better_capture = None
    return False


def _record_fps(args, fps):
    """The stream's fps into the latprobe run dir's meta.json (t2-w r1 m2); no recorder = nothing."""
    update = getattr(getattr(args, 'recorder', None), 'update_meta', None)
    if update is not None:
        update(fps=int(fps))


def _picture_not_back(log, cause):
    """t3-b r2: the end of the run in RETRY. The log keeps the measured cause; people read the picture-stop text."""
    log('The picture did not come back after the retry (%s). Stopping the stream.' % cause)
    return PictureStopped(PICTURE_STOPPED_TEXT)


def _stream_one(args, ffmpeg, capture, encoder, total, tried, log):
    """Keep one grabber + encoder going; True = switch to the better grabber."""
    if True:
        fps, fps_note = normalize_fps(args.fps)
        if fps_note:
            log(fps_note)
        fps = fps or (SOFTWARE_FPS if encoder == 'libx264' else 100)
        tried.append('%s+%s' % (capture, encoder))
        on_gpu = capture == 'ddagrab' and encoder in (getattr(args, 'gpu_paths', None) or ())
        gpu = ", on the screen's GPU, no copy" if on_gpu else ''
        log('Streaming with %s (%s%s), %d frames per second.' % (ENCODER_NAMES.get(encoder, encoder), capture, gpu, fps))
        quick_fails = 0
        while True:
            _record_fps(args, fps)
            # t3-b r2: the run's picture state NORMAL -> RETRY -> RECOVERED, in `total` across sessions and encoders
            state = total.setdefault('picture_state', PICTURE_NORMAL)
            args.shown_back_s = SHOWN_BACK_S if state == PICTURE_RETRY else None
            args.shown_back_from = total.get('picture_stop_at')    # t3-b r1: the bound counts from the picture stop
            args.picture_back = False          # t3-b r3: set by session together with the `picture back:` line
            try:
                r = session(args, ffmpeg, capture, encoder, fps)
            except Exception as e:  # noqa: BLE001 - t3-b: in RETRY any failure ends the run the same way
                park_if_stopping()       # fix D6: no GogglesLost to the launcher's reconnect after dead-man
                if state == PICTURE_RETRY and args.picture_back:
                    total['picture_state'] = PICTURE_RECOVERED      # t3-b r3: the picture was back; its own cause
                elif state == PICTURE_RETRY:
                    raise _picture_not_back(log, '%s: %s' % (type(e).__name__, (str(e).splitlines() or [''])[0][:200])) from e
                raise
            park_if_stopping()           # fix D6: no restart line, no reconnect, no redeploy after dead-man
            fps = r.get('fps', fps)          # a step-down inside the session lowered it
            total['fps'] = fps               # what the goggles' last EP_STREAM said (self-test G2 checks it)
            _record_fps(args, fps)
            total['sent'] += r['sent']
            total['shown'] += r['shown']
            total['sessions'] += 1
            if args.frames or r['reason'] in ('probe done', 'player quit'):
                total['done'] = True
                return False
            err = r.get('err') or ''
            # t3-b r2 (#76): RETRY succeeds only when the retry session reached the confirmed picture before the
            # deadline; any other end of it (lost, blind, any restart, ended) ends the run: never a GogglesLost
            # (the launcher would redeploy) and never a second new connection
            if state == PICTURE_RETRY:
                if args.picture_back:          # t3-b r3: only with the `picture back:` line, never by a count
                    state = total['picture_state'] = PICTURE_RECOVERED
                else:
                    raise _picture_not_back(log, '%s: %s' % (r['reason'], (err.splitlines() or ['no message'])[0][:200]))
            if r['reason'] == 'restart' and err.startswith(PICTURE_STOPPED):
                if state == PICTURE_RECOVERED:
                    raise PictureStopped(PICTURE_STOPPED_TEXT)      # the second stop in the run: no second retry
                log('The goggles stopped showing the picture. Connecting once more to send them a fresh picture.')
                total['picture_state'] = PICTURE_RETRY
                total['picture_stop_at'] = r.get('stopped_at') or time.monotonic()
                time.sleep(0.2)
                continue
            if r['reason'] == 'lost':
                raise GogglesLost('the goggles stopped answering (%s)' % (r['err'][:200] or 'connection closed'),
                                  cause=r.get('lost_cause') or 'connection closed')
            died = r['reason'] == 'ended' and (r.get('err') or '').startswith((PLAYER360_STOPPED, WORLD_STOPPED))
            # review t5a-s5 m9: in a 360 run an encoder stall (the player hung or the encoder hung: only "no
            # picture from the encoder" is measured) counts like a death
            hung = bool(getattr(args, 'play360', None)) and r['reason'] == 'restart' and r.get('err') == 'encoder stalled'
            if died or hung:
                # review t5a-s6 m2: a session that showed pictures for a while starts the count again; only stops
                # close together end the run
                if r.get('seconds', 0) >= PLAYER360_GOOD_RUN_S and r.get('shown', 0) > 0:
                    total['player_deaths'] = 0
                total['player_deaths'] = total.get('player_deaths', 0) + 1
                if total['player_deaths'] >= PLAYER360_MAX_DEATHS:
                    # review t5a-s5 m6: no endless restarts; the run ends the normal way (on_stop, as Ctrl+C)
                    # review t5a-s6 m1: name what was measured, not a cause that was not checked
                    why = ('no picture from the encoder for %.0f s' % STALL_S) if hung else r['err'].splitlines()[0][:160]
                    log('The 360 session stopped %d times in a row (last: %s). Ending the session.'
                        % (total['player_deaths'], why))
                    total['done'] = True
                    return False
            else:
                total['player_deaths'] = 0
            if r['reason'] == 'restart' and r['err'] == 'better capture':
                return True
            if r['reason'] == 'restart':
                log(f"Restarting the screen capture ({r['err']}).")
                time.sleep(0.2)
                continue
            if r['reason'] == 'blind':
                log('The goggles received %d frames but showed none with this encoder - trying the next one.'
                    % r['sent'])
                for line in r['goggles_log'][-4:]:
                    log('  [goggles] ' + line)
                break
            # ffmpeg stopped by itself
            if r['shown'] >= 30:
                quick_fails = 0
                log('Screen capture stopped (%s). Starting it again...'
                    % ((r['err'].splitlines() or ['no message'])[-1][:160]))
            else:
                quick_fails += 1
                log('Capture ended after %d frames (%s).' % (r['sent'], r['err'][-300:] or 'no message'))
                if quick_fails >= 3 and on_gpu and getattr(args, 'web360', None):
                    # review B r1 R1: a GPU chain that fails in the session falls back to the copy path of the
                    # same encoder (what 1.4.0 ran there) before the next encoder is tried. Review B r2: only in a
                    # --web360 session; without it Intel QSV keeps 1.4.0's order (3 quick fails -> next encoder)
                    args.gpu_paths.discard(encoder)
                    on_gpu, quick_fails = False, 0
                    log('%s on the screen\'s GPU stopped 3 times; going on with the copy path.' % encoder)
                elif quick_fails >= 3:
                    break
            time.sleep(1.0)
    return False


def utf8_line_output():
    """Print any text (the goggles' log has arrows and such) and flush each line."""
    for s in (sys.stdout, sys.stderr):
        try:
            s.reconfigure(encoding='utf-8', errors='replace', line_buffering=True)
        except Exception:  # noqa: BLE001 - not a TextIOWrapper (embedded console, a tee, etc.)
            pass


def parse_args(argv=None):
    p = argparse.ArgumentParser(description='Stream the PC screen into DJI Goggles 3 (Eyepiece).')
    p.add_argument('--host', default='127.0.0.1')
    p.add_argument('--port', type=int, default=ep.EP_PORT)
    p.add_argument('--source', choices=('desktop', 'test', 'analog'), default='desktop',
                   help="'analog' feeds a 5.8 GHz analog receiver / AV-to-USB capture device into the "
                        "goggles (route 3 of shramko-analog-fpv-link)")
    p.add_argument('--analog-device', dest='analog_device', default=None,
                   help='capture device for --source analog (Linux: /dev/videoN; macOS: avfoundation '
                        'index, e.g. 0; Windows: dshow name). Auto-picked if omitted')
    p.add_argument('--display', type=int, default=None,
                   help='capture this ddagrab output / avfoundation screen as is (old option; --monitor wins; '
                        'without both: the primary monitor)')
    p.add_argument('--pan', action='store_true', help='Linux: head-track pans a 1920x1080 window over the whole screen')
    p.add_argument('--pan-ppd', type=float, default=38.0, help='screen pixels per degree of head turn (default 38)')
    p.add_argument('--pan-invert-yaw', action='store_true')
    p.add_argument('--pan-invert-pitch', action='store_true')
    p.add_argument('--region', default=None, help='Linux x11grab: grab only WxH+X+Y of the screen, e.g. 1920x1080+0+600')
    p.add_argument('--zoom', type=float, default=1.0,
                   help='zoom into the centre of the screen so it looks bigger in the goggles '
                        '(1 = whole screen, 1.5 = 1.5x, 2 = half the screen filling the view)')
    p.add_argument('--fps', type=int, default=0, choices=(0, 50, 60, 75, 90, 100, 120),
                   help='0 = automatic (100 on a graphics card encoder, 50 on the processor); '
                        'only 50 and 100 are used, 60/75/90/120 are mapped to the nearest')
    p.add_argument('--mbit', type=int, default=40,
                   help='stream bitrate in Mbit/s. On Linux with VAAPI (h264_vaapi) the stream uses constant '
                        'quality, not a fixed bitrate, so --mbit has no effect: the bitrate follows the screen '
                        'content. If the picture stutters or drops on a busy screen, raise SHRAMKO_VAAPI_QP '
                        '(default 22, range 0 to 51; higher means fewer bits and a softer picture)')
    p.add_argument('--x264-threads', type=int, default=1, dest='x264_threads',
                   help='processor encoder (x264) only. 1 = one slice per frame, which the goggles want. '
                        'More threads are faster on a weak processor but make x264 cut each frame into '
                        'as many slices as threads; the goggles may then show nothing or a broken picture')
    p.add_argument('--keyframe-seconds', type=int, default=1)
    # u164-q Q3c: tester options, defaults unchanged (not given = the plan's keyframe period and buffer)
    p.add_argument('--keyframe-interval', type=float, default=None, dest='keyframe_interval', metavar='SECONDS',
                   help='testers: a keyframe every SECONDS, %g to %g (default: the plan\'s, 1 s); after a late '
                        'picture the goggles wait up to that long for the next keyframe'
                        % KEYFRAME_INTERVAL_RANGE)
    p.add_argument('--vbv-ms', type=float, default=None, dest='vbv_ms', metavar='MS',
                   help='testers: the encoder\'s rate buffer (VBV) as MS milliseconds of the bitrate, %g to %g '
                        '(default: the plan\'s, 2 pictures)' % VBV_MS_RANGE)
    p.add_argument('--frames', type=int, default=0, help='stop after N frames (testing)')
    p.add_argument('--headtrack', action='store_true', help='ask goggles for head pose')
    p.add_argument('--idle-minutes', type=float, default=10.0,
                   help='dim the picture after it has not changed for this many minutes (protects '
                        'the goggles\' OLED screens from a still picture; 0 disables)')
    p.add_argument('--opentrack-port', type=int, default=4242, help='0 disables')
    p.add_argument('--encoder', choices=ALL_ENCODERS, default=os.environ.get('SHRAMKO_ENCODER') or None,
                   help='force one encoder instead of trying them in order')
    captures = ALL_CAPTURES + (['sck'] if IS_MAC else [])
    p.add_argument('--capture', choices=captures, default=os.environ.get('SHRAMKO_CAPTURE') or None,
                   help='force one screen grabber')
    if IS_MAC:      # PR #13 (kot-ezhva); the Windows parser stays as it was
        p.add_argument('--low-latency', action='store_true',
                       default=os.environ.get('SHRAMKO_LOW_LATENCY', '') not in ('', '0'),
                       help='with --capture sck: VideoToolbox low-latency rate control in the helper (off by '
                            'default: M-series Macs measured it both ways); also SHRAMKO_LOW_LATENCY=1')
    p.add_argument('--blind-seconds', type=float, default=10.0,
                   help='give up on an encoder when the goggles show nothing for this long')
    p.add_argument('--framing', choices=('flv', 'annexb'), default=DEFAULT_FRAMING,
                   help='how ffmpeg hands over the pictures: annexb (default, raw H.264 as in 1.3) or flv '
                        '(each picture leaves when complete, with its capture time; measured slower here)')
    p.add_argument('--preset', choices=('latency', 'fps', 'quality'), default=None,
                   help='tuning preset for the automatic plan (needs autotune)')
    p.add_argument('--monitor', default=None, metavar='N|NAME', help='monitor number or name for the plan')
    p.add_argument('--list-monitors', action='store_true', dest='list_monitors',
                   help='print the monitors and the GPU that owns each, then exit')
    p.add_argument('--tune-full', action='store_true', dest='tune_full',
                   help='let the plan take the long measuring path')
    p.add_argument('--tuning-json', action='store_true', dest='tuning_json',
                   help='print {analysis, options, plan, messages} as JSON, then exit')
    p.add_argument('--latprobe', type=float, default=0, metavar='SECONDS',
                   help='probe mode: stream normally, record into --latprobe-dir, stop after SECONDS')
    p.add_argument('--latprobe-dir', default=None, dest='latprobe_dir', metavar='DIR',
                   help='probe mode: run directory for the sent pictures, PONGs and EP_FRAMEs')
    # contract 15 (t5-a stage 5): the 360 player is the frame source instead of the screen
    p.add_argument('--play360', default=None, metavar='FILE',
                   help='play this 360 video in the goggles; the view follows the head')
    p.add_argument('--fov360', type=float, default=60.0, metavar='DEG',
                   help='360 player: field of view in degrees (default 60)')
    p.add_argument('--predict360-ms', default='auto', dest='predict360_ms', metavar='MS',
                   help='360 player: head prediction in ms, 0 to 200; auto (default) = measured latency, 0 = off')
    # web360: lane t3-a stage 4; a 360 video site in our own browser, the head pose turns its view
    p.add_argument('--web360', nargs='?', const='deovr', default=None, metavar='deovr|youtube|URL',
                   help='open a 360 video site (default deovr) in Chrome or Edge on the streamed monitor; '
                        'turning the head turns the view of the site\'s player')
    p.add_argument('--web360-fov', type=float, default=WEB360_VIEW_DEFAULT, dest='web360_fov', metavar='DEG',
                   help='360 site: field of view in degrees, %g to %g (default %g)'
                        % (WEB360_VIEW_MIN, WEB360_VIEW_MAX, WEB360_VIEW_DEFAULT))
    p.add_argument('--web360-hook', choices=('on', 'off'), default='on', dest='web360_hook',
                   help='DeoVR: off = use the site\'s own gyroscope setting instead of setting the view directly')
    p.add_argument('--web360-display', choices=('auto', 'size', 'keep'), default='auto', dest='web360_display',
                   help='360 site: auto (default) = the streamed monitor runs 1920x1080 at 60 Hz or more during '
                        'the session when it is slower than 60 Hz, larger than 1920x1080 or not 16:9, and a film of '
                        '50 fps or more that loses many frames lowers the refresh (never the size) to the film\'s '
                        'rate; your mode comes back at the end; size = the same without the film\'s refresh; '
                        'keep = never change the monitor mode')
    p.add_argument('--web360-predict-ms', type=_web360_predict_ms, default=None, dest='web360_predict_ms',
                   metavar='auto|MS', help='360 site: send the head pose this far ahead of the delay, auto (default) '
                   '= the measured delay, 0 = the raw pose, at most 80; P in the browser switches it off and on')
    p.add_argument('--match-display', nargs='?', const=True, default=False, type=_match_display_value,
                   dest='match_display', metavar='auto',
                   help='the streamed monitor runs 1920x1080 (the goggles size) at its best refresh of 60 Hz or '
                        'more while streaming, so the PC does not shrink the picture; your mode comes back at the '
                        'end; =auto switches only a monitor larger than 1920x1080 or not 16:9 and treats a '
                        'monitor already at 1920x1080 as the flag alone does (the launcher\'s default for '
                        'Goggles 3 since 1.6.4; off when the sender runs alone; with --web360 the 360 rules apply)')
    p.add_argument('--no-match-display', action=_NoMatchDisplay, nargs=0, dest='display_kept', default=False,
                   help='keep the monitor mode while streaming')
    p.add_argument('--world', action='store_true',
                   help='fixed-in-space screen: the picture stays put as you turn your head (needs numpy and '
                        'opencv-python). In a terminal: m mirror / fixed, r recenter, + - size, ] [ curve')
    p.add_argument('--world-size', type=float, default=52.0, help='--world: screen width in degrees (default 52)')
    p.add_argument('--world-curve', type=float, default=0.1, help='--world: 0 flat .. 1 a cylinder around you (default 0.1)')
    p.add_argument('--world-predict-ms', type=float, default=25.0,
                   help='--world: draw the head pose this far ahead to hide the delay (default 25)')
    p.add_argument('--ffmpeg')
    p.add_argument('--quiet', action='store_true')
    p.add_argument('--log-frames', action='store_true',
                   help='log each video send attempt and its exact byte size (diagnostic; adds log I/O)')
    args = p.parse_args(argv)
    # argparse does not check string defaults supplied through the environment.
    if args.capture is not None and args.capture not in captures:
        p.error('unsupported SHRAMKO_CAPTURE value %r; choose from %s' % (args.capture, ', '.join(captures)))
    if args.capture == 'sck' and args.source != 'test' and args.encoder not in (None, 'h264_videotoolbox'):
        p.error('--capture sck requires --encoder h264_videotoolbox')
    args.world_screen = None
    if args.world:
        if not (IS_MAC or IS_LINUX):
            p.error('--world is not available on Windows yet (macOS and Linux)')
        for flag, used in (('--pan', args.pan), ('--play360', args.play360), ('--web360', args.web360),
                           ('--capture sck', args.capture == 'sck'), ('--zoom', args.zoom != 1.0),
                           ('--region', args.region), ('--capture pipewire', args.capture == PIPEWIRE)):
            if used:
                p.error('--world cannot be used with %s' % flag)
        if wayland_would_be_black(args):
            # before the numpy/opencv check: --world refuses --capture pipewire, so do not point there either
            p.error('--world is not available on Wayland yet: x11grab would send a black picture to the goggles. '
                    'Give --capture x11grab to use it anyway')
        if args.match_display is not True:      # =auto: --world grabs the monitor at its own size
            args.match_display = False
        try:
            import world_screen
        except ImportError:
            p.error('--world needs the Python packages numpy and opencv-python (pip install numpy opencv-python-headless)')
        args.world_screen = world_screen.WorldScreen(size=args.world_size, curve=args.world_curve,
                                                     predict_ms=args.world_predict_ms)
        if IS_MAC and args.encoder is None:
            # Head motion goes through the encoder. VideoToolbox via ffmpeg holds about 11 frames
            # (112 ms at 100 fps, 223 ms at 50, measured on an M1 Max); x264 at 100 fps about 18 ms.
            # The turning picture changes every pixel each frame: at 40 Mbit and one slice, ultrafast
            # lost thin low-contrast lines (they stuck to the view). Superfast in 6 slices at 80 Mbit:
            # +5 dB, half the line error, 134 fps encode (several slices decode fine on the goggles).
            # FLV: each picture leaves when encoded instead of at the next AUD (pose -> AU p50 36 -> 21 ms).
            # only what was not given: an explicit value always wins, even one equal to the plain default
            given = {a.split('=')[0] for a in (sys.argv[1:] if argv is None else argv)}
            args.encoder, args.fps = 'libx264', args.fps or 100
            args.x264_threads = args.x264_threads if '--x264-threads' in given else 6
            args.mbit = args.mbit if '--mbit' in given else 80
            args.framing = args.framing if '--framing' in given else 'flv'
    if args.play360 is not None and not args.play360.strip():
        p.error('--play360 needs a video file')
    # web360: a wrong start, --play360 with it, or no Chrome/Edge: one line before any step toward the goggles
    if args.web360 is not None:
        web360_check(args, p.error)
    # u164-q Q3c: a value out of range (or nan) stops here; the launcher runs this parse before anything starts
    if args.keyframe_interval is not None:
        if not KEYFRAME_INTERVAL_RANGE[0] <= args.keyframe_interval <= KEYFRAME_INTERVAL_RANGE[1]:
            p.error('--keyframe-interval must be %g to %g seconds' % KEYFRAME_INTERVAL_RANGE)
        args.keyframe_seconds = args.keyframe_interval
    if args.vbv_ms is not None and not VBV_MS_RANGE[0] <= args.vbv_ms <= VBV_MS_RANGE[1]:
        p.error('--vbv-ms must be %g to %g milliseconds' % VBV_MS_RANGE)
    if not FOV360_MIN <= args.fov360 <= FOV360_MAX:
        p.error('--fov360 must be between %g and %g degrees' % (FOV360_MIN, FOV360_MAX))
    if args.predict360_ms != 'auto':
        try:
            args.predict360_ms = float(args.predict360_ms)
        except ValueError:
            args.predict360_ms = -1.0
        if not 0 <= args.predict360_ms <= PREDICT360_MAX_MS:
            p.error('--predict360-ms must be auto or 0 to %d' % PREDICT360_MAX_MS)
    # t2-w r1 m4: a given --display (without --monitor) keeps its old meaning; absent = the primary monitor
    args.display_given = args.display is not None
    if args.display is None:
        args.display = 0
    if bool(args.latprobe) != bool(args.latprobe_dir) or args.latprobe < 0:
        p.error('--latprobe SECONDS and --latprobe-dir DIR go together')
    if not IS_LINUX:
        for flag, used in (('--pan', args.pan), ('--region', args.region),
                           ('--encoder h264_vaapi', args.encoder == 'h264_vaapi'),
                           ('--capture x11grab', args.capture == 'x11grab'),
                           ('--capture pipewire', args.capture == PIPEWIRE)):
            if used:
                p.error('%s is only available on Linux' % flag)
    else:
        if args.pan:
            try:
                import zmq  # noqa: F401
            except ImportError:
                p.error('--pan needs the Python package pyzmq (pip install pyzmq)')
        if args.capture == PIPEWIRE and args.region:
            p.error('--region does not apply to --capture pipewire: the screen is picked in the desktop\'s share '
                    'dialog')
        if wayland_would_be_black(args):
            import capture_pipewire
            # L5: stop before anything starts instead of streaming black; an explicit --capture x11grab still runs
            p.error(capture_pipewire.wayland_stop_line(capture_pipewire.missing_text()))
    args.on_stats = (lambda line: print(line, flush=True)) if args.log_frames else print
    args.on_goggles_log = None if args.quiet else (lambda line: print('[goggles]', line))
    args.on_picture = lambda capture, encoder, fps, stats: print(
        'PICTURE IN GOGGLES: %d frames displayed (%s + %s, %d fps)' % (stats['shown'], capture, encoder, fps))
    return args


def wayland_would_be_black(args, env=None):
    """L5: a Wayland session about to grab the desktop with the default grabber (x11grab through XWayland gives
    a black picture). Not for the test picture or the 360 player (no screen grab), nor an explicit --capture."""
    if not (IS_LINUX and args.source == 'desktop' and args.capture is None and not args.play360):
        return False
    import capture_pipewire
    return capture_pipewire.is_wayland(env)


def _ffmpeg_or_none(explicit):
    """The sender's ffmpeg path for the tuning cache key, or None (autotune then looks for one itself)."""
    try:
        return find_ffmpeg(explicit)
    except (SystemExit, Exception):
        return None


def list_monitor_notes(autotune, analysis, args):
    """`autotune.explain` lines for `--list-monitors` (request 3), with nothing probed.

    `selected` = the first static candidate's encoder and the monitor `--monitor` (or the primary) names,
    so the "frames copied between adapters" case shows before a start; probe results are empty here
    (`explain` accepts `(ok, err)` or `{ok, error, skipped}` entries; no probe runs for a list)."""
    if not hasattr(autotune, 'explain'):
        return []
    try:
        selected = None
        cands = autotune.candidates(analysis, autotune.Options(monitor=args.monitor, encoder=args.encoder,
                                                               capture=args.capture))
        mon = autotune.resolve_monitor(analysis, args.monitor) if analysis.get('monitors') else None
        if cands:
            selected = {'encoder': cands[0].encoder, 'monitor': (mon or {}).get('index')}
        return list(autotune.explain(analysis, {}, selected))
    except Exception:  # the list itself was printed; notes are extra
        return []


def tuning_report(args, out=print):
    """--list-monitors / --tuning-json: answer from `autotune` and return an exit code, or None."""
    if not (args.list_monitors or args.tuning_json):
        return None
    try:
        import autotune
        analyse = autotune.analyse
        plan_fn = None if args.list_monitors else autotune.plan      # --list-monitors needs no plan
    except (ImportError, AttributeError):
        out('autotune not available')
        return 2

    def plain(x):
        if hasattr(x, '__dataclass_fields__'):
            import dataclasses
            return plain(dataclasses.asdict(x))
        if isinstance(x, dict):
            return {str(k): plain(v) for k, v in x.items()}
        if isinstance(x, (list, tuple, set)):
            return [plain(v) for v in x]
        if isinstance(x, (int, float, str, bool, type(None))):
            return x
        return plain(vars(x)) if hasattr(x, '__dict__') else str(x)
    analysis = analyse()
    if args.list_monitors:
        if not hasattr(autotune, 'monitor_lines'):            # an older autotune: its raw list
            out(json.dumps(plain(getattr(analysis, 'monitors', analysis)), indent=1))
            return 0
        for line in autotune.monitor_lines(analysis):
            out(line)
        for line in list_monitor_notes(autotune, analysis, args):
            out(line)
        return 0
    options = autotune.Options(preset=args.preset, monitor=args.monitor, fps=args.fps or None,
                               encoder=args.encoder, capture=args.capture, **tune_kwargs(autotune, args))
    plan = plan_fn(analysis, options, ffmpeg=_ffmpeg_or_none(args.ffmpeg))
    out(json.dumps(dict(analysis=plain(analysis), options=plain(options), plan=plain(plan),
                        messages=list(getattr(plan, 'messages', None) or ())), indent=1))
    return 0


def main(argv=None):
    utf8_line_output()
    args = parse_args(argv)
    code = tuning_report(args)
    if code is not None:
        sys.exit(code)
    # web360: run() keeps the browser over a lost connection for a reconnect; this program does not reconnect
    try:
        total = run(args)
    finally:
        web360_stop(args)
    print('done: sent %d frames, goggles displayed %d' % (total['sent'], total['shown']))


if __name__ == '__main__':
    main()
