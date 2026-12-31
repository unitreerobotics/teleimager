# Copyright 2025-2026 YuShu TECHNOLOGY CO.,LTD ("Unitree Robotics")
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.
import logging_mp
logging_mp.basicConfig(level=logging_mp.INFO)
logger_mp = logging_mp.getLogger(__name__)
import os
import sys
import argparse
import glob
import numpy as np
try:
    import av
    from aiohttp import web
    from aiortc import RTCPeerConnection, RTCSessionDescription, MediaStreamTrack
    from aiortc.rtcrtpsender import RTCRtpSender
    from aiortc.contrib.media import MediaRelay
    from aiortc.codecs import h264, vpx
except ImportError as e:
    logger_mp.error(
        f"[Teleimager] Server dependencies not installed (missing '{e.name}').\n"
        "    The server needs the `[server]` extra (av / aiortc / aiohttp). Install with:\n"
        "        pip install \"teleimager[server]\"   # or [uvc] / [realsense] / [all]"
    )
    sys.exit(1)
import yaml
import time
import threading
import signal
import functools
import grp
import pwd
import re
import shutil
import subprocess
import tempfile
from . import __version__
from .client import PLATFORM, DepthPacket, TripleRingBuffer, ZMQ_PublisherManager, ZMQ_Responder, zstd
# Shared JPEG codec (libturbojpeg): encode(BGR)->jpeg bytes, decode(jpeg)->BGR.
from turbojpeg import TurboJPEG
_turbojpeg = TurboJPEG()
import asyncio
import json
import ssl
from pathlib import Path
import queue
import fractions
from typing import Dict, Optional, Tuple, Any, NamedTuple


# ========================================================
# teleimager_server.yaml path + TLS cert/key defaults
# ========================================================
CONFIG_DIR = Path(os.environ.get("XDG_CONFIG_HOME") or (Path.home() / ".config")) / "teleimager"
SERVER_CONFIG_PATH = str(CONFIG_DIR / "teleimager_server.yaml")
CERT_PEM_PATH = CONFIG_DIR / "cert.pem"
KEY_PEM_PATH = CONFIG_DIR / "key.pem"

def load_server_config(cli_path=None):
    """Resolve the server config path, seeding the default from the bundled
    template if needed, then load and return the parsed yaml dict. Exits on failure."""
    if cli_path:
        path = Path(cli_path).expanduser().resolve()
    elif os.environ.get("TELEIMAGER_CONFIG"):
        path = Path(os.environ["TELEIMAGER_CONFIG"]).expanduser().resolve()
    else:
        path = Path(SERVER_CONFIG_PATH)
        if not path.exists():
            # First run: copy the bundled default template into the user config dir.
            try:
                from importlib import resources
                template = resources.files("teleimager").joinpath("teleimager_server.yaml").read_text(encoding="utf-8")
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text(template, encoding="utf-8")
                logger_mp.info(
                    f"[Teleimager] Created default config at {path}\n"
                    "  Next:\n"
                    "    1) Discover your cameras (see 'teleimager-server --help').\n"
                    "    2) Edit the config file above per the discovery results.\n"
                    "    3) Start the server: teleimager-server"
                )
            except Exception as e:
                logger_mp.error(f"[Teleimager] Failed to create default config at {path}: {e}")
                sys.exit(1)
    try:
        with open(path, "r") as f:
            config = yaml.safe_load(f)
        logger_mp.info(f"[Teleimager] Loaded server config from {path}")
        return config
    except Exception as e:
        logger_mp.error(f"[Teleimager] Failed to load configuration file at {path}: {e}")
        sys.exit(1)


# ========================================================
# WebRTC encoder (process-wide; configure before starting senders)
# ========================================================
class H264EncoderSpec(NamedTuple):
    name: str
    options: Optional[Dict[str, str]] = None
    live_bitrate: bool = False
    synchronous: bool = False  # each input frame must produce output immediately


_SW_H264 = H264EncoderSpec("libx264", {"preset": "ultrafast", "tune": "zerolatency", "threads": "1"})
_H264_NVENC = H264EncoderSpec("h264_nvenc", {"preset": "p1", "tune": "ull", "zerolatency": "1", "bf": "0", "delay": "0"})
_H264_NVMPI = H264EncoderSpec("h264_nvmpi")
_H264_NVV4L2 = H264EncoderSpec("h264_nvv4l2enc")
_H264_JETSON = H264EncoderSpec("h264_jetson", live_bitrate=True, synchronous=True)
_H264_RKMPP = H264EncoderSpec("h264_rkmpp", live_bitrate=True)
_H264_V4L2 = H264EncoderSpec("h264_v4l2m2m")


class WebRTCConfig(NamedTuple):
    fps: int = 30
    gop_length: int = 60
    h264_encoder: H264EncoderSpec = _SW_H264


class HardwareProfile(NamedTuple):
    h264_candidates: Tuple[H264EncoderSpec, ...]
    jpeg_decoder: Optional[str]
    cpu_cores: Optional[tuple]


def _make_hardware_profile():
    """Select immutable platform defaults; probing determines actual availability."""
    available = av.codecs_available
    jpeg = None
    cores = None
    if PLATFORM.vendor == "rockchip":
        candidates = (_H264_RKMPP, _H264_V4L2)
        if PLATFORM.is_rk3588:
            jpeg = "mjpeg_rkmpp_ti" if "mjpeg_rkmpp_ti" in available else None
            cores = (1, 2, 3)
    elif PLATFORM.is_jetson:
        jpeg = "mjpeg_jetson" if "mjpeg_jetson" in available else None
        cores = (0, 1, 2) if PLATFORM.soc in ("tegra194", "tegra234") else None
        if PLATFORM.jetson_module == "Orin Nano":
            # No NVENC: retain only generic V4L2, which may still be usable.
            candidates = (_H264_V4L2,)
        else:
            candidates = (_H264_JETSON, _H264_NVMPI, _H264_NVV4L2, _H264_NVENC, _H264_V4L2)
    else:
        candidates = (_H264_NVENC, _H264_NVMPI, _H264_NVV4L2, _H264_RKMPP, _H264_V4L2)
    return HardwareProfile(candidates, jpeg, cores)


HARDWARE_PROFILE = _make_hardware_profile()

# Process defaults; each sender keeps its own fallback state.
WEBRTC_CONFIG = WebRTCConfig()

# Original aiortc implementation (bitstream splitting and RTP packetization)
_H264_ENCODE_FRAME = h264.H264Encoder._encode_frame


def _open_h264(encoder: H264EncoderSpec, width, height, bitrate, config: WebRTCConfig):
    """Open an H.264 encoder with TeleImager's latency and GOP options."""
    options = dict(encoder.options or {})
    options["g"] = str(config.gop_length)
    if encoder == _H264_RKMPP:
        # RKMPP uses these as the initial 90%-110% CBR range and
        # rescales them when WebRTC updates codec.bit_rate.
        options.update(rc="cbr", minrate=str(bitrate * 9 // 10), maxrate=str(bitrate * 11 // 10))
    codec = av.CodecContext.create(encoder.name, "w")
    codec.width = width
    codec.height = height
    codec.bit_rate = bitrate
    codec.pix_fmt = "yuv420p"
    codec.framerate = fractions.Fraction(config.fps, 1)
    codec.time_base = fractions.Fraction(1, config.fps)
    codec.options = options
    codec.open()
    return codec


def _supports_rkmpp_wheel():
    """Match the RKMPP wheel ABI, not device access or driver readiness."""
    libc, version = PLATFORM.libc
    return (PLATFORM.is_rk3588 and PLATFORM.system == "Linux" and PLATFORM.machine == "aarch64"
            and sys.implementation.name == "cpython" and sys.version_info >= (3, 11)
            and libc == "glibc" and version.count(".") >= 1
            and all(part.isdigit() for part in version.split(".")[:2])
            and tuple(map(int, version.split(".")[:2])) >= (2, 31))


def _probe_h264(config: WebRTCConfig):
    available = av.codecs_available
    for encoder in HARDWARE_PROFILE.h264_candidates:
        if encoder.name not in available:
            logger_mp.debug(f"[Teleimager] H.264 encoder {encoder.name} not built into FFmpeg")
            continue
        # Retry only synchronous first-frame timeouts or empty output, never open failures.
        try:
            for _ in range(3 if encoder.synchronous else 1):
                codec = _open_h264(encoder, 640, 480, 1_000_000, config)
                try:
                    packets = codec.encode(av.VideoFrame(640, 480, format="yuv420p"))
                    if packets or not encoder.synchronous:
                        return encoder
                except TimeoutError as e:
                    logger_mp.debug(f"[Teleimager] {encoder.name} probe timed out: {e}")
                finally:
                    del codec  # discard late output before opening another context
        except Exception as e:
            logger_mp.debug(f"[Teleimager] H.264 hardware encoder {encoder.name} not available: {e}")
    if _supports_rkmpp_wheel() and _H264_RKMPP.name not in available:
        logger_mp.info("[Teleimager] RK3588 detected. For H.264 hardware encoding, see the RKMPP wheel in README 1.3.3.")
    return _SW_H264


def _h264_encode_frame(self, frame, *, force_keyframe, target_bitrate):
    config = WEBRTC_CONFIG
    encoder = getattr(self, "_teleimager_encoder", config.h264_encoder)
    codec = self.codec
    if codec:
        if frame.width != codec.width or frame.height != codec.height:
            self.reset()
        elif not encoder.live_bitrate and abs(target_bitrate - codec.bit_rate) > 0.1 * codec.bit_rate:
            # Mirror aiortc's threshold so reset() does not reopen with stock x264.
            self.reset()
    if self.codec is None:
        try:
            self.codec = _open_h264(encoder, frame.width, frame.height, target_bitrate, config)
        except Exception as e:
            if encoder == _SW_H264:
                raise
            logger_mp.warning(f"[Teleimager] {encoder.name} failed to open, using libx264: {e}")
            self._teleimager_encoder = _SW_H264
            encoder = _SW_H264
            self.codec = _open_h264(_SW_H264, frame.width, frame.height, target_bitrate, config)
        self._frame_count = 0

    # Keep aiortc's keyframe requests, bitstream handling and RTP packetization.
    force_keyframe = force_keyframe or self._frame_count % config.gop_length == 0
    self._frame_count += 1
    try:
        # Live controls belong to the selected codec; both the Python assignment
        # and its deferred application during encode share this fallback boundary.
        if encoder.live_bitrate and self.codec.bit_rate != target_bitrate:
            self.codec.bit_rate = target_bitrate
        units = _H264_ENCODE_FRAME(self, frame, force_keyframe=force_keyframe, target_bitrate=target_bitrate)
        if encoder.synchronous:
            first = next(units, None)
            if first is None:
                raise av.error.FFmpegError(-1, f"{encoder.name} returned no data")
            yield first
        yield from units
    except av.error.FFmpegError as e:
        if encoder == _SW_H264:
            raise
        logger_mp.warning(f"[Teleimager] {encoder.name} encode/control failed, falling back to libx264: {e}")
        self._teleimager_encoder = _SW_H264
        self.reset()
        self.codec = _open_h264(_SW_H264, frame.width, frame.height, target_bitrate, config)
        self._frame_count = 1
        yield from _H264_ENCODE_FRAME(self, frame, force_keyframe=True, target_bitrate=target_bitrate)


def _apply_webrtc_config(server_config):
    global WEBRTC_CONFIG
    rates, codecs = set(), set()
    for name, camera in (server_config or {}).get("camera", {}).items():
        if not camera.get("enable_webrtc"):
            continue
        fps = int(camera.get("fps", 30))
        if fps <= 0:
            raise ValueError(f"[Teleimager] camera.{name}.fps must be positive, got {fps}")
        rates.add(fps)
        codecs.add((camera.get("webrtc_codec") or "h264").lower())
    if not rates:
        return

    cfg = server_config.get("webrtc", {})
    bitrate = cfg.get("bitrate", {})
    for key, attr in (("min", "MIN_BITRATE"), ("default", "DEFAULT_BITRATE"), ("max", "MAX_BITRATE")):
        if key in bitrate and int(bitrate[key]) >= 100_000:
            setattr(h264, attr, int(bitrate[key]))
            setattr(vpx, attr, int(bitrate[key]))

    fps = rates.pop() if len(rates) == 1 else 30
    gop = int(cfg.get("gop_length") or 0)
    config = WebRTCConfig(fps, gop if gop > 0 else fps * 2)
    if codecs - {"vp8"}:
        config = config._replace(h264_encoder=_probe_h264(config))
    WEBRTC_CONFIG = config
    h264.H264Encoder._encode_frame = _h264_encode_frame
    name = config.h264_encoder.name
    encoders = ", ".join("vp8 (libvpx)" if c == "vp8" else f"h264 ({name})" for c in sorted(codecs))
    logger_mp.info(f"[Teleimager] WebRTC encoder: {encoders}, bitrate min/default/max="
                   f"{h264.MIN_BITRATE}/{h264.DEFAULT_BITRATE}/{h264.MAX_BITRATE}, gop={config.gop_length}, fps={fps}")
    if codecs - {"vp8"}:
        candidates = ", ".join(e.name for e in HARDWARE_PROFILE.h264_candidates)
        logger_mp.info(f"[Teleimager] H.264 candidates: {candidates}; selected: {name}")


# ========================================================
# Embed HTML and JS directly
# ========================================================
with open(Path(__file__).resolve().with_name("unitree_logo.svg"), "r", encoding="utf-8") as f:
    UNITREE_LOGO_SVG = f.read()

INDEX_HTML = """
<!DOCTYPE html>
<html>
<head>
    <meta charset="UTF-8"/>
    <meta name="viewport" content="width=device-width, initial-scale=1.0" />
    <title>WebRTC Stream</title>
    <style>
    body { 
        font-family: sans-serif; 
        background: #fff; 
        color: #000; 
        text-align: center; 
    }
    button { padding: 10px 20px; font-size: 16px; cursor: pointer; }
    video { width: 100%; max-width: 1280px; background: #000; margin-top: 10px; }
    
    /* Title link style */
    h1 a {
        text-decoration: none;
        color: #000;
    }
    h1 a:hover {
        color: #555;
    }
    .brand-logo svg {
        width: min(180px, 40vw);
        height: auto;
        display: block;
        margin: 0 auto;
    }
    </style>
</head>
<body>
    <h1>
        <a href="https://github.com/unitreerobotics/teleimager" target="_blank">
            Teleimager · WebRTC Stream
        </a>
    </h1>

    <div class="brand-logo" style="margin-bottom: 20px;">
        <a href="https://www.unitree.com/" target="_blank">
            __UNITREE_LOGO_SVG__
        </a>
    </div>

    <button id="start" onclick="start()">Start</button>
    <button id="stop" style="display: none" onclick="stop()">Stop</button>
    
    <div id="media">
        <video id="video" autoplay playsinline muted></video>
        <audio id="audio" autoplay></audio>
    </div>
    
    <script src="client.js"></script>
</body>
</html>
""".replace("__UNITREE_LOGO_SVG__", UNITREE_LOGO_SVG)

CLIENT_JS = """
var pc = null;
var _fallback = false;
var FALLBACK_MS = 20000;

function negotiate(codec) {
    pc.addTransceiver('video', { direction: 'recvonly' });
    return pc.createOffer().then((offer) => {
        return pc.setLocalDescription(offer);
    }).then(() => {
        return new Promise((resolve) => {
            if (pc.iceGatheringState === 'complete') {
                resolve();
            } else {
                const checkState = () => {
                    if (pc.iceGatheringState === 'complete') {
                        pc.removeEventListener('icegatheringstatechange', checkState);
                        resolve();
                    }
                };
                pc.addEventListener('icegatheringstatechange', checkState);
            }
        });
    }).then(() => {
        var offer = pc.localDescription;
        return fetch('/offer', {
            body: JSON.stringify({
                sdp: offer.sdp,
                type: offer.type,
                codec: codec || null
            }),
            headers: {
                'Content-Type': 'application/json'
            },
            method: 'POST'
        });
    }).then((response) => {
        return response.json();
    }).then((answer) => {
        return pc.setRemoteDescription(answer);
    }).catch((e) => {
        alert(e);
    });
}

function start() {
    var config = {
        sdpSemantics: 'unified-plan'
    };

    pc = new RTCPeerConnection(config);

    pc.addEventListener('track', (evt) => {
        if (evt.track.kind == 'video') {
            var v = document.getElementById('video');
            v.srcObject = evt.streams[0];
            // H.264 -> VP8 fallback: if no frames in FALLBACK_MS, reconnect with VP8
            if (!_fallback) {
                var t0 = v.currentTime;
                setTimeout(function() {
                    if (v.currentTime === t0 && !_fallback) {
                        stop();
                        _fallback = true;
                        start();
                    }
                }, FALLBACK_MS);
            }
        } else {
            document.getElementById('audio').srcObject = evt.streams[0];
        }
    });

    document.getElementById('start').style.display = 'none';
    negotiate(_fallback ? 'vp8' : null);
    document.getElementById('stop').style.display = 'inline-block';
}

function stop() {
    document.getElementById('stop').style.display = 'none';
    document.getElementById('start').style.display = 'inline-block';
    if (pc) {
        pc.close();
        pc = null;
    }
    _fallback = false;
}
"""

# ========================================================
# JPEG -> YUV video frame
# ========================================================
def _jpeg_to_yuv_frame(jpeg_bytes):
    """Decode MJPEG into a YUV VideoFrame (4:2:0 / 4:2:2 / 4:4:4)."""
    planes = _turbojpeg.decode_to_yuv_planes(jpeg_bytes)
    if len(planes) == 3:
        h, w = planes[0].shape
        if planes[1].shape == (h // 2, w // 2) and planes[2].shape == (h // 2, w // 2):
            pix_fmt = "yuvj420p"
        elif planes[1].shape == (h, w // 2) and planes[2].shape == (h, w // 2):
            pix_fmt = "yuvj422p"
        elif planes[1].shape == (h, w) and planes[2].shape == (h, w):
            pix_fmt = "yuvj444p"
        else:
            pix_fmt = None
        if pix_fmt:
            frame = av.VideoFrame(w, h, format=pix_fmt)
            for plane, data in zip(frame.planes, planes):
                if plane.line_size == data.shape[1]:
                    plane.update(data)
                else:
                    # PyAV pads rows when the JPEG width is not aligned.
                    rows = np.frombuffer(plane, dtype=np.uint8).reshape(plane.height, plane.line_size)
                    rows[:, :data.shape[1]] = data
            return frame

    # Grayscale / 4:4:0 / 4:1:1 and other uncommon JPEG layouts: decode via BGR.
    bgr = _turbojpeg.decode(jpeg_bytes)
    return av.VideoFrame.from_ndarray(bgr, format="bgr24").reformat(format="yuv420p")

# ========================================================
# WebRTC publish
# ========================================================
class VideoFrameStreamTrack(MediaStreamTrack):
    """MediaStreamTrack exposing VideoFrames with latest-frame semantics."""
    kind = "video"

    def __init__(self):
        super().__init__()
        self._queue: asyncio.Queue = asyncio.Queue(maxsize=1)
        self._start_time = None
        self._pts = 0

    async def recv(self) -> av.VideoFrame:
        # This will suspend execution until a frame is available
        # preventing CPU busy-waiting
        frame = await self._queue.get()
        return frame

    def push_frame(self, frame, loop: Optional[asyncio.AbstractEventLoop] = None):
        if frame is None:
            return

        # 1. Calculate PTS immediately
        # MediaRelay requires consistent PTS to function correctly
        try:
            if self._start_time is None:
                self._start_time = time.monotonic()
                self._pts = 0
            else:
                # 90000 is the standard RTP clock rate for video
                # This ensures smooth playback
                self._pts = int((time.monotonic() - self._start_time) * 90000)

            frame.pts = self._pts
            frame.time_base = fractions.Fraction(1, 90000)

        except Exception as e:
            logger_mp.debug(f"[Teleimager] Conversion failed: {e}")
            return

        # 2. Push to queue thread-safely
        target_loop = loop or asyncio.get_event_loop()
        if target_loop.is_closed():
            return

        def _put():
            try:
                # Drop old frame if queue is full (Low Latency strategy)
                if self._queue.full():
                    self._queue.get_nowait()
                self._queue.put_nowait(frame)
            except Exception:
                pass

        target_loop.call_soon_threadsafe(_put)


class WebRTC_PublisherThread(threading.Thread):
    """
    Runs aiohttp + aiortc in a separate THREAD (not Process).
    This enables shared memory and removes Pickling overhead.
    """
    def __init__(self, port: int, host: str = "0.0.0.0", codec_pref: str = None):
        super().__init__(daemon=True)
        self._host = host
        self._port = port
        self._codec_pref = codec_pref
        self._app = web.Application()
        self._runner: Optional[web.AppRunner] = None
        self._pcs = set()
        self._connected = threading.Event()  # set while at least one client is connected
        self._start_event = threading.Event()
        self._stop_event = threading.Event()
        self._frame_queue = queue.Queue(maxsize=1)

        self._video_track: Optional[VideoFrameStreamTrack] = None
        self._relay: Optional[MediaRelay] = None
        self._loop: Optional[asyncio.AbstractEventLoop] = None

        # register routes
        self._app.router.add_get("/", self._index)
        self._app.router.add_get("/client.js", self._javascript)
        self._app.router.add_post("/offer", self._offer)

        self._app.router.add_options("/", self._options)
        self._app.router.add_options("/client.js", self._options)
        self._app.router.add_options("/offer", self._options)

    async def _index(self, request: web.Request) -> web.Response:
        return web.Response(content_type="text/html", text=INDEX_HTML)
    
    async def _javascript(self, request: web.Request) -> web.Response:
        return web.Response(content_type="application/javascript", text=CLIENT_JS)

    async def _options(self, request):
        return web.Response(
            status=200,
            headers={
                "Access-Control-Allow-Origin": "*",
                "Access-Control-Allow-Methods": "POST, GET, OPTIONS",
                "Access-Control-Allow-Headers": "Content-Type",
            }
        )

    def _error_response(self, status: int, message: str) -> web.Response:
        return web.Response(
            status=status,
            content_type="application/json",
            text=json.dumps({"error": message}),
            headers={
                "Access-Control-Allow-Origin": "*",
                "Access-Control-Allow-Methods": "POST, OPTIONS",
                "Access-Control-Allow-Headers": "Content-Type",
            }
        )

    async def _offer(self, request: web.Request) -> web.Response:
        try:
            params = await request.json()
        except Exception:
            return self._error_response(400, "Invalid JSON body")

        # Reject malformed offers (e.g. scanners or non-conforming clients)
        # instead of letting them raise unhandled exceptions and spam logs.
        if not isinstance(params, dict) or "sdp" not in params or "type" not in params:
            logger_mp.warning(f"[Teleimager] Rejected malformed offer (missing sdp/type) for port:{self._port}")
            return self._error_response(400, "Missing 'sdp' or 'type'")

        user_agent = request.headers.get("User-Agent", "").lower()
        is_firefox = "firefox" in user_agent and "chrome" not in user_agent

        offer_sdp = params["sdp"]
        if is_firefox and ".local" in offer_sdp:
            # Keep ICE open when aioice cannot resolve Firefox mDNS candidates.
            offer_sdp = re.sub(r"a=end-of-candidates\s*\r?\n", "", offer_sdp)
        offer = RTCSessionDescription(sdp=offer_sdp, type=params["type"])

        pc = RTCPeerConnection()
        self._pcs.add(pc)
        self._connected.set()

        # Share source frames across peers; each sender encodes independently.
        if self._video_track and self._relay:
            try:
                relayed_track = self._relay.subscribe(self._video_track, buffered=False)
                transceiver = pc.addTransceiver(relayed_track, direction="sendonly")
                capabilities = RTCRtpSender.getCapabilities("video")
                client_codec = params.get("codec")
                pref = (client_codec or self._codec_pref or "h264").lower()

                if pref == "h264":
                    h264_codecs = [c for c in capabilities.codecs if c.mimeType == "video/H264"]
                    if h264_codecs:
                        transceiver.setCodecPreferences(h264_codecs)
                        logger_mp.info(f"[Teleimager] Preferred H264 for port:{self._port} (encoder: {WEBRTC_CONFIG.h264_encoder.name})")
                    else:
                        logger_mp.warning(f"[Teleimager] H264 preferred but not found, using auto-negotiation for port:{self._port}")
                        
                elif pref == "vp8":
                    vp8_codecs = [c for c in capabilities.codecs if c.mimeType == "video/VP8"]
                    if vp8_codecs:
                        transceiver.setCodecPreferences(vp8_codecs)
                        logger_mp.info(f"[Teleimager] Preferred VP8 for port:{self._port} (encoder: libvpx)")
                    else:
                        logger_mp.warning(f"[Teleimager] VP8 preferred but not found, using auto-negotiation for port:{self._port}")
                
                else:
                    h264_codecs = [c for c in capabilities.codecs if c.mimeType == "video/H264"]
                    if h264_codecs:
                        transceiver.setCodecPreferences(h264_codecs)
                        logger_mp.info(f"[Teleimager] Preferred codec '{pref}' not found, falling back to H264 for port:{self._port} (encoder: {WEBRTC_CONFIG.h264_encoder.name})")
                    else:
                        logger_mp.warning(f"[Teleimager] Preferred codec '{pref}' not found, using auto-negotiation for port:{self._port}")
                    
            except Exception as e:
                logger_mp.error(f"[Teleimager] Relay subscription failed: {e}")
                await self._cleanup_pc(pc)
                return self._error_response(500, "Relay subscription failed")

        @pc.on("connectionstatechange")
        async def on_connectionstatechange():
            if pc.connectionState in ["failed", "closed"]:
                await self._cleanup_pc(pc)

        try:
            await pc.setRemoteDescription(offer)
            answer = await pc.createAnswer()
            await pc.setLocalDescription(answer)
        except Exception as e:
            # Malformed SDP (missing ICE ufrag/pwd) or codec negotiation failure
            # (e.g. client offers no codec compatible with our H264 preference).
            logger_mp.warning(f"[Teleimager] Negotiation failed for port:{self._port}: {e}")
            await self._cleanup_pc(pc)
            return self._error_response(400, f"Negotiation failed: {e}")

        return web.Response(
            content_type="application/json",
            text=json.dumps({"sdp": pc.localDescription.sdp, "type": pc.localDescription.type}),
            headers={
                "Access-Control-Allow-Origin": "*",
                "Access-Control-Allow-Methods": "POST, OPTIONS",
                "Access-Control-Allow-Headers": "Content-Type",
            }
        )

    async def _cleanup_pc(self, pc):
        self._pcs.discard(pc)
        if not self._pcs:
            self._connected.clear()
        try:
            await pc.close()
        except: pass

    def wait_for_start(self, timeout=1.0):
        return self._start_event.wait(timeout=timeout)

    def run(self):
        # Create a new Event Loop for this thread
        self._loop = asyncio.new_event_loop()
        asyncio.set_event_loop(self._loop)
        
        async def _main():
            self._runner = web.AppRunner(self._app)
            await self._runner.setup()
            
            # Init Track and Relay inside the loop
            self._video_track = VideoFrameStreamTrack()
            self._relay = MediaRelay()

            ssl_context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
            ssl_context.load_cert_chain(CERT_PEM_PATH, KEY_PEM_PATH)
            site = web.TCPSite(self._runner, self._host, self._port, ssl_context=ssl_context)
            await site.start()
            self._start_event.set()

            # Frames wake the loop via call_soon_threadsafe; only stop needs polling.
            self._drain_frames()
            while not self._stop_event.is_set():
                await asyncio.sleep(0.1)

        try:
            self._loop.run_until_complete(_main())
        except Exception as e:
            logger_mp.error(f"[Teleimager] WebRTC Thread Error: {e}")
        finally:
            if self._loop:
                try:
                    self._loop.run_until_complete(self._shutdown())
                except Exception as e:
                    logger_mp.warning(f"[Teleimager] WebRTC cleanup failed: {e}")
                self._loop.close()

    async def _shutdown(self):
        for pc in list(self._pcs):
            try:
                await pc.close()
            except Exception:
                pass
        self._pcs.clear()
        if self._runner is not None:
            try:
                await self._runner.cleanup()
            except Exception:
                pass

        tasks = [t for t in asyncio.all_tasks() if t is not asyncio.current_task()]
        for t in tasks:
            t.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)

    def _drain_frames(self):
        try:
            frame = self._frame_queue.get_nowait()
        except queue.Empty:
            return
        self._video_track.push_frame(frame, loop=self._loop)

    def send(self, data: Any):
        """Send data to the processing thread, keeping only the latest frame."""
        # Simple drop-frame logic if queue is full
        if not self._frame_queue.full():
            self._frame_queue.put(data)
        else:
            try:
                self._frame_queue.get_nowait()
                self._frame_queue.put(data)
            except: pass

        loop = self._loop
        if loop is not None and self._video_track is not None and not loop.is_closed():
            try:
                loop.call_soon_threadsafe(self._drain_frames)
            except RuntimeError:
                pass

    def stop(self):
        self._stop_event.set()
        self.join(timeout=1.0)


# ========================================================
# WebRTC Manager
# ========================================================
class WebRTC_PublisherManager:
    """Manages WebRTC_PublisherThreads."""
    _instance: Optional["WebRTC_PublisherManager"] = None
    _publisher_threads: Dict[Tuple[str, int], WebRTC_PublisherThread] = {}
    _lock = threading.Lock()
    _running = True

    def __init__(self):
        pass

    @classmethod
    def get_instance(cls) -> "WebRTC_PublisherManager":
        if cls._instance is None:
            with cls._lock:
                if cls._instance is None:
                    cls._instance = cls()
        return cls._instance

    def _create_publisher(self, port: int, host: str, codec_pref: str):
        t = WebRTC_PublisherThread(port, host, codec_pref)
        t.start()
        if not t.wait_for_start(timeout=10.0):  # Increase timeout to 10 seconds
             logger_mp.error(f"[Teleimager] WebRTC publisher on {host}:{port} failed to start.")
        return t

    def _get_publisher(self, port, host, codec_pref):
        key = (host, port)
        with self._lock:
            if key not in self._publisher_threads:
                self._publisher_threads[key] = self._create_publisher(port, host, codec_pref)
            return self._publisher_threads[key]

    def connected_event(self, port, host="0.0.0.0", codec_pref=None):
        return self._get_publisher(port, host, codec_pref)._connected

    def publish(self, data: Any, port: int, host: str = "0.0.0.0", codec_pref: str = None) -> None:
        if not self._running: return
        try:
            pub = self._get_publisher(port, host, codec_pref)
            pub.send(data)
        except Exception as e:
            logger_mp.error(f"[Teleimager] Unexpected error in publish: {e}")
            pass

    def close(self) -> None:
        self._running = False
        with self._lock:
            for key, pub in list(self._publisher_threads.items()):
                try:
                    pub.stop()
                except Exception: pass
            self._publisher_threads.clear()


# ========================================================
# UVC driver reload
# ========================================================
def reload_uvcvideo_module():
    """Reset the UVC driver so a stale device state cannot carry over.

    Worth doing on every start: after a crash or a replug libuvc may not have
    reattached the kernel driver, and the camera is then stuck half-open.

    No module parameter is passed. `debug=0` used to be, but uvcvideo has no
    such parameter (the real one is `trace`, which already defaults to 0), so
    the kernel logged "unknown parameter 'debug' ignored" on every start.

    The unload is best-effort: it fails while something still holds the device,
    and in that case re-loading is both unnecessary and harmless to skip -- but
    the load below must still run, otherwise a successful unload would leave
    the machine with no driver at all.
    """
    # Root already has the privilege, and a sudoers entry may not exist.
    sudo = [] if os.geteuid() == 0 else ["sudo", "-n"]
    try:
        # -n for non-interactive: without it, a user who has not run
        # --setup-permissions gets a password prompt on a tty, and a silent
        # hang on a tty-less start (systemd, CI). With it, the missing entry
        # fails immediately into the message below.
        subprocess.run([*sudo, "modprobe", "-r", "uvcvideo"], capture_output=True, timeout=30)
        subprocess.run([*sudo, "modprobe", "uvcvideo"], check=True, capture_output=True, timeout=30)
        # No sudo: settle only waits for the event queue to drain, and keeping
        # it unprivileged means the sudoers entry stays down to modprobe.
        subprocess.run(["udevadm", "settle"], capture_output=True, timeout=30)
        logger_mp.info("[Teleimager] UVC driver reloaded.")
    except (subprocess.CalledProcessError, subprocess.TimeoutExpired, OSError) as e:
        logger_mp.error(f"[Teleimager] Failed to reload driver: {e}")
        if isinstance(e, subprocess.CalledProcessError) and e.stderr:
            logger_mp.error("[Teleimager] " + e.stderr.decode(errors="replace").strip())
        rel = os.uname().release
        if glob.glob(f"/lib/modules/{rel}/**/uvcvideo.ko*", recursive=True):
            logger_mp.error('[Teleimager] Grant it once with:\n'
                            '    sudo "$(which teleimager-server)" --setup-permissions')
        else:
            logger_mp.error(
                f"[Teleimager] No uvcvideo driver for kernel {rel}, so this machine cannot serve UVC cameras as-is.\n"
                "    On Debian/Ubuntu it is a separate module package; please install it with:\n"
                f"      sudo apt install linux-modules-extra-{rel}\n"
                "    If apt has no candidate for that version, the driver cannot be added to this kernel."
            )


# ========================================================
# host permissions (one-shot, run as root)
# ========================================================
def _run(argv, required=True):
    """Run a host command; report failure instead of silently carrying on.

    `required=False` is for steps that are allowed to fail on a stripped-down
    image (a missing group, no modprobe) without making the whole setup look
    like it worked.
    """
    try:
        subprocess.run(argv, check=required, timeout=30)
        return True
    except FileNotFoundError:
        logger_mp.error(f"[Teleimager] {argv[0]} not found; skipping: {' '.join(argv)}")
    except (subprocess.CalledProcessError, subprocess.TimeoutExpired) as e:
        logger_mp.error(f"[Teleimager] {' '.join(argv)} failed: {e}")
    return False


def setup_permissions(requested_user=None):
    """Grant a normal user access to the cameras. Run once, as root.

    Installs a udev rule, adds the invoking user to 'video', and grants the
    passwordless modprobe that reload_uvcvideo_module() needs.
    """
    if os.geteuid() != 0:
        logger_mp.error("[Teleimager] This writes to /etc/udev and /etc/sudoers.d, "
                        "so it needs root:\n"
                        '    sudo "$(which teleimager-server)" --setup-permissions')
        return 1

    # Whoever ran this under sudo. No "ALL" fallback: that would hand the
    # passwordless modprobe to every account on the machine.
    user = requested_user or os.environ.get("SUDO_USER") or None
    if user == "root":
        user = None
    if requested_user:
        try:
            pwd.getpwnam(requested_user)
        except KeyError:
            logger_mp.error(f"[Teleimager] No such user: {requested_user}")
            return 1

    # The two backends reach the hardware through different nodes and the distro
    # treats them very differently:
    #   /dev/video*        GROUP="video" + a uaccess tag, so a desktop session gets
    #                      an ACL for free -> V4L2 works out of the box.
    #   /dev/bus/usb/*/*   MODE="0664" with no group, and 70-uaccess.rules only tags
    #                      HID devices (060101), never video class (0e01xx) -> the
    #                      node stays root-owned and libusb_open() returns EACCES.
    # libuvc (the "uvc" backend) goes through usbfs, which is why it is the one
    # that breaks.
    udev_rule_path = "/etc/udev/rules.d/70-teleimager.rules"
    # The 70- prefix matters: 73-seat-late.rules is where RUN{builtin}+="uaccess"
    # applies the ACL, so the tag must be set before it. 0e01?? rather than 0e0100
    # because udev uses shell globs ("?" = any single char, man 7 udev) and UVC 1.5
    # devices report protocol 01. Both GROUP= and TAG+= are set on purpose: uaccess
    # covers the desktop session immediately, the group is the fallback for SSH /
    # headless, which have no seat.
    udev_rule = ('SUBSYSTEM=="usb", ENV{DEVTYPE}=="usb_device", '
                 'ENV{ID_USB_INTERFACES}=="*:0e01??:*", '
                 'GROUP="video", MODE="0660", TAG+="uaccess"\n'
                 'SUBSYSTEM=="mpp_class", GROUP="video", MODE="0660", TAG+="uaccess"\n'
                 'SUBSYSTEM=="dma_heap", GROUP="video", MODE="0660", TAG+="uaccess"\n')
    try:
        with open(udev_rule_path, "w") as f:
            f.write(udev_rule)
        os.chmod(udev_rule_path, 0o644)
        logger_mp.info(f"[Teleimager] Installed {udev_rule_path}")
    except OSError as e:
        logger_mp.error(f"[Teleimager] Cannot write {udev_rule_path}: {e}")
        return 1

    # Rules only apply to new events, so already-plugged cameras need a
    # synthetic 'change' to pick up the ACL without a replug.
    _run(["udevadm", "control", "--reload-rules"])
    _run(["udevadm", "trigger", "--subsystem-match=usb", "--action=change"])
    _run(["udevadm", "trigger", "--subsystem-match=mpp_class", "--action=change"])
    _run(["udevadm", "trigger", "--subsystem-match=dma_heap", "--action=change"])

    needs_relogin = False
    if user:
        try:
            grp.getgrnam("video")
        except KeyError:
            # uaccess still covers a desktop session; only the SSH/headless
            # fallback is lost, so this is a warning rather than a failure.
            logger_mp.warning("[Teleimager] No 'video' group on this system; "
                              "desktop sessions still work via uaccess.")
        else:
            if user in grp.getgrnam("video").gr_mem:
                logger_mp.info(f"[Teleimager] {user} is already in the 'video' group.")
            elif _run(["usermod", "-aG", "video", user]):
                needs_relogin = True

    # Root needs no grant of its own; the steps left are all per-account.
    if not user:
        logger_mp.info("[Teleimager] Running as root; the udev rule is in place. "
                       "Pass --user <name> to grant a normal account.")
        return 0

    # sudo matches the whole command line, so this must stay in sync with
    # reload_uvcvideo_module() above. Validate before installing: a malformed
    # file in /etc/sudoers.d/ locks sudo out of the machine.
    modprobe = shutil.which("modprobe") or "/usr/sbin/modprobe"
    rule = ("# Teleimager: reload the UVC driver without a password.\n"
            "%s ALL=(ALL) NOPASSWD: %s -r uvcvideo, %s uvcvideo\n"
            % (user, modprobe, modprobe))
    # tempfile puts this in /tmp rather than in the udev rules dir, where an
    # abandoned file would be parsed as a rule on every reload.
    try:
        fd, tmp = tempfile.mkstemp(prefix="teleimager-sudoers-")
    except OSError as e:
        logger_mp.error(f"[Teleimager] Cannot create a temp file: {e}")
        return 1
    # Must be 0440 and owned by root, or sudo refuses to read the directory.
    sudoers_path = "/etc/sudoers.d/uvc_modprobe"
    try:
        with os.fdopen(fd, "w") as f:
            f.write(rule)
        check = subprocess.run(["visudo", "-c", "-f", tmp],
                               capture_output=True, text=True)
        if check.returncode != 0:
            out = (check.stdout or check.stderr or "").strip()[:500]
            logger_mp.error("[Teleimager] Generated sudoers entry is invalid, "
                            "not installing it:\n" + out)
            return 1
        shutil.copyfile(tmp, sudoers_path)
        os.chmod(sudoers_path, 0o440)
        logger_mp.info(f"[Teleimager] Installed {sudoers_path}")
    except OSError as e:
        logger_mp.error(f"[Teleimager] Cannot install the sudoers entry: {e}")
        return 1
    finally:
        try:
            os.unlink(tmp)
        except OSError:
            pass

    logger_mp.info("[Teleimager] Done.")
    logger_mp.info("[Teleimager] Desktop sessions: UVC works now, nothing to restart.")
    if needs_relogin:
        # usermod only edits /etc/group; a process keeps the group set it was
        # started with. sshd reads the group list fresh on every login, so an
        # SSH reconnect is enough -- but a terminal started from the desktop
        # inherits the already-running user manager's stale set, so that one
        # needs a logout (or reboot).
        logger_mp.info("[Teleimager] SSH: reconnect ('sshd' re-reads groups per "
                       "login).  Desktop terminal: log out and back in.")
    logger_mp.info("[Teleimager] Verify with:  teleimager-server --cf --uvc")
    return 0


def setup_service(requested_user=None):
    """Install and enable a systemd unit that starts this server on boot. Run once, as root.

    The unit pins the interpreter to the one running this command (no conda
    activate needed) and the service account to the invoking user, so it reads
    the same ~/.config/teleimager yaml you have already configured.
    """
    if os.geteuid() != 0:
        logger_mp.error("[Teleimager] This writes to /etc/systemd/system, "
                        "so it needs root:\n"
                        '    sudo "$(which teleimager-server)" --setup-service')
        return 1
    if not shutil.which("systemctl"):
        logger_mp.error("[Teleimager] systemctl not found; this machine does not run systemd, "
                        "so there is nothing this flag can install.")
        return 1

    user = requested_user or os.environ.get("SUDO_USER") or "root"
    try:
        pw = pwd.getpwnam(user)
    except KeyError:
        logger_mp.error(f"[Teleimager] No such user: {user}")
        return 1

    # The interpreter running right now is the one with teleimager (and its
    # camera backends) installed; pointing ExecStart at it sidesteps all the
    # conda-activate dance the shell script needed.
    exe = os.path.abspath(sys.executable)
    pkg_root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    unit = (
        "[Unit]\n"
        "Description=TeleImager Image Server\n"
        "After=network.target\n"
        "\n"
        "[Service]\n"
        "Type=simple\n"
        f"User={user}\n"
        f"WorkingDirectory={pw.pw_dir}\n"
        f"ExecStart={exe} -m teleimager.server\n"
        "Restart=always\n"
        "RestartSec=5\n"
        f"Environment=PYTHONPATH={pkg_root}\n"
        "Environment=PYTHONUNBUFFERED=1\n"
        "StandardOutput=journal+console\n"
        "StandardError=journal+console\n"
        "\n"
        "[Install]\n"
        "WantedBy=multi-user.target\n"
    )
    unit_path = "/etc/systemd/system/teleimager.service"
    try:
        with open(unit_path, "w") as f:
            f.write(unit)
        os.chmod(unit_path, 0o644)
        logger_mp.info(f"[Teleimager] Installed {unit_path}")
    except OSError as e:
        logger_mp.error(f"[Teleimager] Cannot write {unit_path}: {e}")
        return 1

    if not _run(["systemctl", "daemon-reload"]) or not _run(["systemctl", "enable", "--now", "teleimager.service"]):
        logger_mp.error("[Teleimager] systemctl failed; check 'journalctl -u teleimager.service'.")
        return 1

    logger_mp.info(f"[Teleimager] teleimager.service enabled and started (runs as {user}).")
    logger_mp.info("[Teleimager] It serves the config in ~/.config/teleimager/teleimager_server.yaml — edit that, then restart.")
    logger_mp.info(
        "[Teleimager] Day-to-day management is all systemctl; the ones that change state need sudo:\n"
        "    🔍 systemctl status teleimager.service       # is it running, plus recent log lines\n"
        "    📜 journalctl -u teleimager.service -f       # follow the live log\n"
        "    🔄 sudo systemctl restart teleimager.service # apply edits to the yaml\n"
        "    🛑 sudo systemctl stop teleimager.service    # stop it now, still starts at boot\n"
        "    🚫 sudo systemctl disable teleimager.service # stop starting it at boot"
    )
    return 0


# ========================================================
# camera finder and cameras
# ========================================================
class CameraFinder:
    """
    Discover connected cameras and their properties.
    """
    def __init__(self, enable_uvc=False, enable_v4l2=False, enable_gstreamer=False, enable_realsense=False):
        self.enable_uvc = enable_uvc
        self.enable_v4l2 = enable_v4l2
        self.enable_gstreamer = enable_gstreamer
        self.enable_realsense = enable_realsense
        self.report()

    def report(self):
        if self.enable_uvc or self.enable_v4l2 or self.enable_gstreamer:
            reload_uvcvideo_module()

        rs_cards = RealSenseCamera.scan(all_config_modes=True) if self.enable_realsense else []
        rs_video_paths = set(RealSenseCamera._list_video_paths())
        rs_depth_ir_paths = set(RealSenseCamera._list_depth_ir_paths())

        uvc_cards = [c for c in UVCCamera.scan() if c["video_path"] not in rs_video_paths] if self.enable_uvc else []
        v4l2_cards = [c for c in V4L2Camera.scan() if c["video_path"] not in rs_depth_ir_paths] if self.enable_v4l2 else []
        gst_cards = [c for c in GStreamerCamera.scan() if c["video_path"] not in rs_depth_ir_paths] if self.enable_gstreamer else []

        branches = []
        if self.enable_realsense:
            branches.append(self._report_realsense(rs_cards))
        if self.enable_uvc:
            branches.append(self._report_uvc(uvc_cards))
        if self.enable_v4l2:
            branches.append(self._report_v4l2(v4l2_cards))
        if self.enable_gstreamer:
            branches.append(self._report_gstreamer(gst_cards))

        logger_mp.info("[Teleimager] 🎯 Camera Finder Report")
        self._print_children(branches, "")
        if not any([self.enable_uvc, self.enable_v4l2, self.enable_gstreamer, self.enable_realsense]):
            logger_mp.warning(
                "[Teleimager] 🖼️  No camera backends enabled — nothing to scan.  Add one flag per camera type:\n"
                "    teleimager-server --cf --uvc --v4l2 --gst --rs\n"
                "    --uvc (USB UVC)  --v4l2 (V4L2)  --gst (GStreamer)  --rs (RealSense)")
        elif rs_cards or uvc_cards or v4l2_cards or gst_cards:
            logger_mp.info("[Teleimager] 👉 Use the results above to edit your server config yaml.")
        else:
            # A backend ran but came back empty, so there is nothing to configure.
            logger_mp.warning("[Teleimager] 👉 No cameras found — check the camera is connected and the driver is loaded.")

    @staticmethod
    def _print_children(children, prefix):
        n = len(children)
        for i, (label, sub) in enumerate(children):
            last = i == n - 1
            logger_mp.info("%s%s%s", prefix, "└─ " if last else "├─ ", label)
            if sub:
                CameraFinder._print_children(sub, prefix + ("   " if last else "│  "))

    @staticmethod
    def _leaf(text):
        return (text, [])

    def _report_realsense(self, cards):
        cams = []
        for c in cards:
            sn = c.get("serial_number") or "(none)"
            fields = [self._leaf("serial_number : %s" % sn)]
            by_config = c.get("modes_by_config_mode")
            if by_config:
                # Dual-RGB camera: each sensors_config_mode exposes different color
                # streams, so list them under the `binocular` value that selects them.
                # binocular streams both eyes side by side, so the per-eye resolution
                # maps to image_shape [height, 2 x width].
                labels = {1: "binocular: true   (dual RGB, 2C)", 0: "binocular: false  (single RGB, 3C)"}
                config_kids = [(labels[m], self._group_by_stream(by_config[m], composite=(m == 1)))
                               for m in sorted(by_config, reverse=True)]
                fields.append(("modes  [format  width x height @ fps]:", config_kids))
            elif c.get("modes"):
                fields.append(("modes  [format  width x height @ fps]:", self._group_by_stream(c["modes"])))
            cams.append(("📷 RealSense", fields))
        return ("RealSenseCamera (%d found)   [type: realsense]" % len(cams), cams)

    def _group_by_stream(self, modes, composite=False):
        # group by stream (Color / Color 1 / Color 2 ...), then list each mode
        from collections import defaultdict
        by_stream = defaultdict(list)
        for mode in modes:
            by_stream[mode["stream"]].append(mode)
        stream_kids = []
        for stream in sorted(by_stream):
            mode_kids = []
            for mode in sorted(by_stream[stream], key=lambda x: (x["format"], x["width"], x["height"])):
                fps_str = ", ".join(str(f) for f in mode["fps"])
                text = "%-6s %dx%d @ [%s]" % (mode["format"], mode["width"], mode["height"], fps_str)
                if composite:
                    text += "   -> image_shape [%d, %d]" % (mode["height"], mode["width"] * 2)
                mode_kids.append(self._leaf(text))
            stream_kids.append((stream, mode_kids))
        return stream_kids

    def _report_uvc(self, cards):
        cams = []
        for cam in cards:
            dev_info = cam.get("dev_info") or {}
            uid = cam.get("uid") or "?"
            vid = dev_info.get("idVendor") or "?"
            pid = dev_info.get("idProduct") or "?"
            bcd = cam.get("bcd_device") or "?"
            sn = cam.get("serial_number") or "(none)"
            name = dev_info.get("name") or "?"
            mfr = dev_info.get("manufacturer") or "?"

            if isinstance(vid, int) and isinstance(pid, int):
                vidpid_str = f"{vid:04x}:{pid:04x}"
            else:
                vidpid_str = f"{vid}:{pid}"

            fields = [
                self._leaf("%-14s: %s" % ("physical_path", cam.get("physical_path"))),
                self._leaf("%-14s: %s" % ("serial_number", sn)),
                self._leaf("%-14s: %-15s(USB device release number)" % ("bcdDevice", bcd)),
                self._leaf("%-14s: %-15s(VendorID : ProductID)" % ("vid : pid", vidpid_str)),
                self._leaf("%-14s: %-15s(/dev/video%s)" % ("video_id", cam.get("video_id"), cam.get("video_id"))),
            ]

            # group by resolution, collapse identical fps lists
            try:
                uvc = UVCCamera.get_uvc_module()
                cap = uvc.Capture(uid)
                from collections import defaultdict
                by_res = defaultdict(list)
                fmt_names = set()
                for m in cap.available_modes:
                    by_res[(m.width, m.height)].append(m.fps)
                    fmt_names.add(m.format_name)
                cap.close()

                mode_kids = []
                for (w, h), fps_list in sorted(by_res.items()):
                    fps_str = ", ".join(str(f) for f in sorted(fps_list))
                    mode_kids.append(self._leaf("%dx%d @ [%s]" % (w, h, fps_str)))
                fmt_str = ", ".join(sorted(fmt_names))
                fields.append(("modes (%s)  [width x height @ fps]:" % fmt_str, mode_kids))
            except Exception as e:
                # scan() is pure sysfs and never opens the device, so the card
                # renders either way -- without this the only symptom is a
                # missing "modes" line, which reads as "this camera has no
                # resolutions" instead of "libuvc could not open it".
                # libuvc goes through /dev/bus/usb/..., which gets no logind ACL:
                # 70-uaccess.rules only tags HID (060101), not video (0e01xx).
                if "denied" in str(e).lower():
                    fields.append(self._leaf(
                        "⚠️  modes unavailable: USB access denied, run: "
                        'sudo "$(which teleimager-server)" --setup-permissions'))
                else:
                    fields.append(self._leaf("⚠️  modes unavailable: %s" % e))

            cams.append(("📷 %s (%s)" % (name, mfr), fields))
        return ("UVCCamera (%d found)   [type: uvc]" % len(cams), cams)

    def _report_v4l2(self, cards):
        # The scan drives `v4l2-ctl`; when it is absent every node is skipped and
        # "(0 found)" would read as "no camera plugged in". Report it as a child
        # node so the reason sits next to the count instead of inside it.
        if not shutil.which("v4l2-ctl"):
            return ("V4L2Camera (0 found)   [type: v4l2]",
                    [self._leaf("⚠️  v4l2-ctl not installed, run: sudo apt install -y v4l-utils")])
        cams = []
        for c in cards:
            fields = [
                self._leaf("%-14s: %s" % ("physical_path", c.get("physical_path"))),
                self._leaf("%-14s: %s" % ("serial_number", c.get("serial_number") or "(none)")),
                self._leaf("%-14s: %-15s(USB device release number)" % ("bcdDevice", c.get("bcd_device") or "?")),
                self._leaf("%-14s: %-15s(VendorID : ProductID)" % ("vid : pid", c.get("vid_pid") or "(none)")),
                self._leaf("%-14s: %-15s(/dev/video%s)" % ("video_id", c.get("video_id"), c.get("video_id"))),
            ]
            modes = c.get("modes") or []
            if modes:
                mode_kids = []
                for m in modes:
                    fps_str = ", ".join(str(f) for f in m.get("fps", []))
                    mode_kids.append(self._leaf("%-6s %dx%d @ [%s]" % (
                        m.get("format"), m.get("width"), m.get("height"), fps_str)))
                fields.append(("modes  [width x height @ fps]:", mode_kids))

            name = c.get("name") or c["video_path"]
            mfr = c.get("manufacturer") or "?"
            cams.append(("📷 %s (%s)" % (name, mfr), fields))
        return ("V4L2Camera (%d found)   [type: v4l2]" % len(cams), cams)

    def _report_gstreamer(self, cards):
        cams = []
        for c in cards:
            fields = []
            if c.get("device_physical_path"):
                fields.append(self._leaf("device (physical_path) : %s" % c["device_physical_path"]))
            if c.get("device_serial_number"):
                fields.append(self._leaf("device (serial_number) : %s" % c["device_serial_number"]))
            cams.append(("📷 " + (c.get("name") or "?"), fields))
        children = cams
        if cams:
            children = cams + [
                self._leaf("⚠️  NOTE: GStreamer is intended for GMSL/MIPI and other non-USB cameras; "
                           "for USB cameras prefer uvc or v4l2; build gst_pipeline with AI assistance."),
            ]
        return ("GStreamerCamera (%d found)   [type: gstreamer]" % len(cams), children)

class BaseCamera:
    def __init__(self, cam_topic, server_cfg):
        self._ready = threading.Event()
        self._cam_topic = cam_topic
        # ---- common keys: parsed here once for every camera ----
        self._img_shape = server_cfg.get("image_shape", None) # (H, W)
        self._fps = server_cfg.get("fps", 30)

        # Color stream over ZMQ
        self._enable_color_zmq = server_cfg.get("enable_color_zmq", False)
        self._color_zmq_port = server_cfg.get("color_zmq_port", None)
        if self._enable_color_zmq:
            if self._color_zmq_port is None:
                raise ValueError(f"[Teleimager] {cam_topic}: enable_color_zmq requires color_zmq_port")
            self._color_zmq_buffer = TripleRingBuffer()
        else:
            self._color_zmq_buffer = None
        self._color_zmq_seq = 0

        # Depth stream over ZMQ
        self._enable_depth_zmq = server_cfg.get("enable_depth_zmq", False)
        self._depth_zmq_port = server_cfg.get("depth_zmq_port", None)
        if self._enable_depth_zmq:
            if self._depth_zmq_port is None:
                raise ValueError(f"[Teleimager] {cam_topic}: enable_depth_zmq requires depth_zmq_port")
            if zstd is None:
                raise RuntimeError("[Teleimager] depth streaming requires zstandard: pip install 'teleimager[depth]'")
            self._depth_zmq_buffer = TripleRingBuffer()
        else:
            self._depth_zmq_buffer = None
        self._depth_zmq_seq = 0

        # WebRTC stream configuration
        self._enable_webrtc = server_cfg.get("enable_webrtc", False)
        self._webrtc_port = server_cfg.get("webrtc_port", None)
        self._webrtc_codec = server_cfg.get("webrtc_codec", None)
        if self._enable_webrtc:
            if self._webrtc_port is None:
                raise ValueError(f"[Teleimager] {cam_topic}: enable_webrtc requires webrtc_port")
            self._webrtc_buffer = TripleRingBuffer()
        else:
            self._webrtc_buffer = None
        self._webrtc_seq = 0
        self._webrtc_connected = threading.Event()  # set while a WebRTC client is connected
        self._jpeg_decoder = None
        self._jpeg_hw_codec = HARDWARE_PROFILE.jpeg_decoder
        self._jpeg_hw_failures = 0

    def _write_webrtc_jpeg(self, jpeg_bytes):
        """Decode on the capture thread, only while WebRTC needs frames."""
        if self._jpeg_hw_codec:
            try:
                first = self._jpeg_decoder is None
                if first:
                    self._jpeg_decoder = av.CodecContext.create(self._jpeg_hw_codec, "r")
                    self._jpeg_decoder.open()
                frame, = self._jpeg_decoder.decode(av.Packet(jpeg_bytes))
            except Exception as e:
                self._jpeg_decoder = None
                self._jpeg_hw_failures += 1
                if self._jpeg_hw_failures == 1:
                    logger_mp.warning(f"[Teleimager] {self._cam_topic}: {self._jpeg_hw_codec} JPEG decode failed, using TurboJPEG: {e}")
                if self._jpeg_hw_failures >= 3:
                    self._jpeg_hw_codec = None
                    logger_mp.warning(f"[Teleimager] {self._cam_topic}: hardware JPEG decode unavailable, keeping TurboJPEG")
            else:
                self._jpeg_hw_failures = 0
                if first:
                    logger_mp.info(f"[Teleimager] {self._cam_topic}: WebRTC JPEG decoder: {self._jpeg_hw_codec}")
                self._webrtc_buffer.write(frame)
                return

        try:
            frame = _jpeg_to_yuv_frame(jpeg_bytes)
        except (ValueError, RuntimeError, OSError) as e:
            logger_mp.debug(f"[Teleimager] {self._cam_topic}: dropping invalid JPEG: {e}")
            return
        self._webrtc_buffer.write(frame)

    def __str__(self):
        raise NotImplementedError
    
    def __repr__(self):
        return self.__str__()

    # Common camera methods

    def _update_frame(self):
        """Return a jepg frame as bytes, and a bgr frame as numpy array"""
        raise NotImplementedError

    def wait_until_ready(self, timeout=None):
        """Block until the camera is ready (first frame is available) or timeout occurs."""
        return self._ready.wait(timeout=timeout)

    def get_fps(self):
        """Return the camera FPS setting."""
        return self._fps

    def release(self):
        """Release camera resources."""
        raise NotImplementedError

    # Color related methods
    def enable_color_zmq(self):
        return self._enable_color_zmq
    
    def get_color_zmq_port(self):
        """Return the zmq port number the camera is serving on."""
        return self._color_zmq_port

    def get_color_zmq_message(self, timeout=None):
        """Wait for the next new ZMQ frame; None if none arrives within timeout."""
        if not self._enable_color_zmq or self._color_zmq_buffer is None:
            return None
        seq = self._color_zmq_buffer.wait_new(self._color_zmq_seq, timeout=timeout)
        if seq == self._color_zmq_seq:
            return None
        self._color_zmq_seq = seq
        return self._color_zmq_buffer.read()

    # Depth related methods
    def enable_depth_zmq(self):
        return self._enable_depth_zmq

    def get_depth_zmq_port(self):
        return self._depth_zmq_port

    def get_depth_zmq_message(self, timeout=None):
        """Wait for the next depth frame; returns header + zstd payload bytes, or None."""
        if self._depth_zmq_buffer is None:
            return None
        seq = self._depth_zmq_buffer.wait_new(self._depth_zmq_seq, timeout=timeout)
        if seq == self._depth_zmq_seq:
            return None
        self._depth_zmq_seq = seq
        item = self._depth_zmq_buffer.read()
        if item is None:
            return None
        return DepthPacket(*item).encode()

    # WebRTC related methods
    def enable_webrtc(self):
        return self._enable_webrtc
    
    def get_webrtc_port(self):
        """Return the webrtc port number the camera is serving on."""
        return self._webrtc_port

    def get_webrtc_frame(self, timeout=None):
        """Wait for the next new WebRTC frame; None on timeout."""
        if not self._enable_webrtc or self._webrtc_buffer is None:
            return None
        seq = self._webrtc_buffer.wait_new(self._webrtc_seq, timeout=timeout)
        if seq == self._webrtc_seq:
            return None
        self._webrtc_seq = seq
        return self._webrtc_buffer.read()

    def get_webrtc_codec(self):
        """Return the webrtc codec setting."""
        return self._webrtc_codec

    def set_webrtc_connected(self, event):
        """Share the publisher's connection state with the capture thread."""
        self._webrtc_connected = event

class RealSenseCamera(BaseCamera):
    def __init__(self, cam_topic, serial_number, server_cfg):
        rs = self.get_realsense_module()
        super().__init__(cam_topic, server_cfg)
        self._serial_number = serial_number
        self._binocular = server_cfg.get("binocular", False)
        try:
            # Dual-RGB cameras: binocular streams the 2C configuration, monocular the 3C one
            if self._binocular and self._get_config_mode(self._serial_number) is None:
                raise RuntimeError("binocular requires a dual-RGB RealSense camera")
            self._set_config_mode(self._serial_number, 1 if self._binocular else 0)

            align_to = rs.stream.color
            self.align = rs.align(align_to)
            self.pipeline = rs.pipeline()
            config = rs.config()
            config.enable_device(self._serial_number)

            if self._binocular:
                # image_shape is the side-by-side composite, so each eye is half as wide
                for index in (1, 2):
                    config.enable_stream(rs.stream.color, index, self._img_shape[1] // 2, self._img_shape[0], rs.format.bgr8, self._fps)
            else:
                config.enable_stream(rs.stream.color, self._img_shape[1], self._img_shape[0], rs.format.bgr8, self._fps)
            if self._enable_depth_zmq:
                # Depth matches the per-eye color resolution ([H, W] composite splits in two)
                depth_w = self._img_shape[1] // 2 if self._binocular else self._img_shape[1]
                config.enable_stream(rs.stream.depth, depth_w, self._img_shape[0], rs.format.z16, self._fps)

            try:
                profile = self.pipeline.start(config)
            except RuntimeError as e:
                if self._enable_depth_zmq and "cannot stream together" in str(e):
                    raise RuntimeError(f"{e} — with depth enabled, color+depth are limited to 45 fps or lower")
                raise
            self._device = profile.get_device()
            if self._device is None:
                logger_mp.error('[Teleimager] pipe_profile.get_device() is None .')

            if self._enable_depth_zmq:
                assert self._device is not None
                self._depth_scale = self._device.first_depth_sensor().get_depth_scale()
                self._align_warned = False

            self.intrinsics = profile.get_stream(rs.stream.color).as_video_stream_profile().get_intrinsics()
            logger_mp.info(str(self))
        except Exception as e:
            if getattr(self, "pipeline", None):
                try:
                    self.pipeline.stop()
                except:
                    pass
            raise RuntimeError(f"[RealSenseCamera] Failed to initialize RealSense camera {self._serial_number}: {e}")

    def __str__(self):
        color = f"color_zmq=on (port={self._color_zmq_port})" if self._enable_color_zmq else "color_zmq=off"
        depth = f"depth_zmq=on (port={self._depth_zmq_port})" if self._depth_zmq_buffer is not None else "depth_zmq=off"
        webrtc = f"webrtc=on (port={self._webrtc_port})" if self._enable_webrtc else "webrtc=off"
        kind = "realsense binocular" if self._binocular else "realsense"
        return f" 📷 Camera {self._cam_topic!r:<22} {kind}, {self._img_shape[0]}x{self._img_shape[1]}@{self._fps}fps, {color}, {depth}, {webrtc}"

    def _update_frame(self):
        frames = self.pipeline.wait_for_frames()
        aligned = False
        if self._enable_depth_zmq:
            # Depth is published aligned to the color frame (SDK align); on a dual-RGB
            # camera it is natively registered to Color 1, so this is near-identity.
            try:
                frames = self.align.process(frames)
                aligned = True
            except RuntimeError as e:
                if not self._align_warned:
                    logger_mp.warning(f"[RealSenseCamera] {self._cam_topic}: depth align failed, "
                                      f"dropping depth frames until it recovers: {e}")
                    self._align_warned = True

        if self._binocular:
            left, right = frames.get_color_frame(1), frames.get_color_frame(2)
            if not left or not right:
                return None
            bgr_numpy = np.hstack((np.asanyarray(left.get_data()), np.asanyarray(right.get_data())))
        else:
            color_frame = frames.get_color_frame()
            if not color_frame:
                return None
            bgr_numpy = np.asanyarray(color_frame.get_data())

        if self._enable_depth_zmq and aligned:
            depth_frame = frames.get_depth_frame()
            if depth_frame is not None:
                depth_image = np.asanyarray(depth_frame.get_data()).copy()
                self._depth_zmq_buffer.write((depth_image, self._depth_scale))

        if self._webrtc_connected.is_set():
            self._webrtc_buffer.write(av.VideoFrame.from_ndarray(bgr_numpy, format="bgr24"))

        if self._enable_color_zmq:
            self._color_zmq_buffer.write(_turbojpeg.encode(bgr_numpy, quality=95))

        if not self._ready.is_set():
            self._ready.set()


    def release(self):
        if self.pipeline is not None and hasattr(self.pipeline, "stop"):
            try:
                self.pipeline.stop()
            except Exception as e:
                logger_mp.warning(f"[Teleimager] pipeline.stop() failed: {e}")
        self.pipeline = None
        logger_mp.info(f"[Teleimager] Released {self._cam_topic}")

    @staticmethod
    def get_realsense_module():
        try:
            import pyrealsense2 as rs
            return rs
        except ImportError:
            msg = (
                "[RealSense] pyrealsense2 not installed. Try pip first:\n"
                "    pip install pyrealsense2\n"
            )

            if PLATFORM.system == "Linux" and PLATFORM.machine.startswith("aarch64"):
                msg += (
                    "  On ARM/Jetson a matching wheel isn't guaranteed for every Python version.\n"
                    "  If pip reports no matching wheel, build from source instead:\n"
                    "    git clone https://github.com/IntelRealSense/librealsense.git\n"
                    "    cd librealsense && git checkout v2.50.0   # or a tag matching your firmware\n"
                    "    mkdir build && cd build\n"
                    "    cmake .. -DBUILD_PYTHON_BINDINGS=ON -DPYTHON_EXECUTABLE=$(which python3)\n"
                    "    make -j$(nproc) && sudo make install\n"
                )
            logger_mp.error(msg)
            sys.exit(1)

    @classmethod
    def _find_device(cls, serial_number):
        rs = cls.get_realsense_module()
        for dev in rs.context().query_devices():
            try:
                if dev.get_info(rs.camera_info.serial_number) == serial_number:
                    return dev
            except Exception:
                continue
        return None

    @classmethod
    def _get_config_mode(cls, serial_number):
        """Dual-RGB cameras: sensors_config_mode (0 = 3C single RGB, 1 = 2C dual RGB); None for other cameras."""
        rs = cls.get_realsense_module()
        try:
            return int(cls._find_device(serial_number).first_depth_sensor().get_option(rs.option.sensors_config_mode))
        except Exception:
            return None

    @classmethod
    def _set_config_mode(cls, serial_number, mode):
        """
        Switch a dual-RGB camera to sensors_config_mode `mode` (no-op for other cameras or when
        already set). The mode persists on the device and takes effect on a hardware
        reset, which re-enumerates the USB device.
        """
        current = cls._get_config_mode(serial_number)
        if current is None or current == mode:
            return
        rs = cls.get_realsense_module()
        dev = cls._find_device(serial_number)
        logger_mp.info(f"[RealSenseCamera] {serial_number}: switching sensors_config_mode {current} -> {mode}, re-enumerating...")
        dev.first_depth_sensor().set_option(rs.option.sensors_config_mode, mode)
        dev.hardware_reset()
        # The old device keeps answering for a moment after the reset (already reporting
        # the new mode), and opening it then fails with "Couldn't resolve requests":
        # wait for it to drop off the bus, then for the re-enumerated one to come back.
        deadline = time.monotonic() + 5
        while cls._find_device(serial_number) is not None and time.monotonic() < deadline:
            time.sleep(0.1)
        deadline = time.monotonic() + 30
        while cls._find_device(serial_number) is None:
            if time.monotonic() > deadline:
                raise RuntimeError(f"{serial_number} did not come back after the sensors_config_mode switch")
            time.sleep(0.2)

    @classmethod
    def _list_serial_numbers(cls):
        rs = cls.get_realsense_module()
        ctx = rs.context()
        serials = []
        for dev in ctx.query_devices():
            try:
                serials.append(dev.get_info(rs.camera_info.serial_number))
            except Exception:
                continue
        return serials

    @staticmethod
    def _list_video_paths():
        def _read_text(path):
            try:
                with open(path, "r", encoding="utf-8", errors="ignore") as f:
                    return f.read().strip()
            except Exception:
                return None

        ports = []
        for devnode in sorted(glob.glob("/dev/video*")):
            sysdir = Path("/sys/class/video4linux") / Path(devnode).name
            name = _read_text(sysdir / "name")

            # Match RealSense by its USB product name; the vendor ID varies across
            # OEM / prototype units, so it must not be part of the match.
            if name and "realsense" in name.lower():
                ports.append(devnode)

        return ports

    # Depth + infrared v4l2 fourccs. The color sensor node advertises none of
    # these (only YUYV/MJPG/UYVY color formats); every depth/IR node carries at
    # least one. Used to keep the RealSense RGB node available to UVC/V4L2 while
    # still routing its depth/IR nodes to the realsense driver only.
    _DEPTH_IR_FMTS = {"Z16", "GREY", "Y8", "Y8I", "Y12I", "Y16", "Y10", "RW16", "W10", "CONFIDENCE"}

    @staticmethod
    def _list_pixel_formats(video_path):
        """Fourcc set a node advertises (self-contained v4l2-ctl crawl)."""
        try:
            r = subprocess.run(["v4l2-ctl", "-d", video_path, "--list-formats"],
                               capture_output=True, text=True, timeout=5)
            out = r.stdout or ""
        except Exception:
            return set()
        return {m.group(1) for m in re.finditer(r"\[\d+\]:\s*'(\w+)", out)}

    @classmethod
    def _classify_video_nodes(cls):
        """
        Split this RealSense's /dev/video* nodes into (color, depth_ir) by each
        node's advertised pixel formats. The color (RGB) sensor node exposes
        only color formats; depth/IR nodes expose at least one depth/mono
        format. Nodes with no capture format (metadata siblings) are ignored.
        """
        color, depth_ir = [], []
        for vpath in cls._list_video_paths():
            fmts = cls._list_pixel_formats(vpath)
            if not fmts:
                continue
            if fmts & cls._DEPTH_IR_FMTS:
                depth_ir.append(vpath)
            else:
                color.append(vpath)
        return color, depth_ir

    @classmethod
    def _list_depth_ir_paths(cls):
        """RealSense depth/IR nodes only — the ones UVC/V4L2 must NOT surface."""
        return cls._classify_video_nodes()[1]

    @classmethod
    def scan(cls, all_config_modes=False):
        """
        all_config_modes (camera-finder report only): a dual-RGB camera exposes different color
        streams in each sensors_config_mode, so it is briefly switched to the other
        mode to list those too, then switched back. This re-enumerates the device,
        so do not run it while another process is streaming from the camera.
        """
        serials = cls._list_serial_numbers()
        video_paths = cls._list_video_paths()
        cards = []
        for sn in serials:
            card = {"type": "realsense", "serial_number": sn, "video_paths": video_paths, "modes": cls._list_modes(sn)}
            mode = cls._get_config_mode(sn) if all_config_modes else None
            if mode is not None:
                card["modes_by_config_mode"] = {mode: card["modes"]}
                try:
                    cls._set_config_mode(sn, 1 - mode)
                    card["modes_by_config_mode"][1 - mode] = cls._list_modes(sn)
                except Exception as e:
                    logger_mp.warning(f"[RealSenseCamera] {sn}: cannot list sensors_config_mode {1 - mode} modes: {e}")
                finally:
                    cls._set_config_mode(sn, mode)
            cards.append(card)
        if not serials and video_paths:
            cards.append({"type": "realsense", "serial_number": None, "video_paths": video_paths, "modes": []})
        return cards

    @classmethod
    def _list_modes(cls, serial_number):
        """
        Color stream profiles the given RealSense exposes, via the pyrealsense2
        SDK. Returns a list of {"stream", "format", "width", "height", "fps"}
        dicts, one per (stream, format, resolution) with its fps values collapsed.
        Only color streams are reported ("Color", or "Color 1" / "Color 2" in
        dual-RGB mode); depth / IR / motion streams are handled by the
        realsense driver, not surfaced here.
        """
        rs = cls.get_realsense_module()
        dev = cls._find_device(serial_number)
        if dev is None:
            return []
        grouped = {}  # (stream, format, w, h) -> set(fps)
        for sensor in dev.query_sensors():
            for p in sensor.get_stream_profiles():
                try:
                    if p.stream_type() != rs.stream.color:
                        continue
                    vp = p.as_video_stream_profile()
                    key = (p.stream_name(), str(p.format()).split(".")[-1], vp.width(), vp.height())
                    grouped.setdefault(key, set()).add(p.fps())
                except Exception:
                    continue
        modes = []
        for (stream, fmt, w, h), fps_set in grouped.items():
            modes.append({"stream": stream, "format": fmt, "width": w, "height": h, "fps": sorted(fps_set)})
        return modes

    @classmethod
    def from_config(cls, cam_topic, server_cfg):
        serial_number = str(server_cfg.get("serial_number")) if server_cfg.get("serial_number") else None
        # Self-contained resolution: RealSense runs its OWN scan (no CameraFinder).
        serials = [c.get("serial_number") for c in cls.scan()]
        if serial_number not in serials:
            logger_mp.error(f"[Teleimager] Cannot find RealSenseCamera for {cam_topic}")
            return None
        return cls(cam_topic, serial_number, server_cfg)

class UVCCamera(BaseCamera):
    def __init__(self, cam_topic, uid, server_cfg):
        super().__init__(cam_topic, server_cfg)
        uvc = self.get_uvc_module()
        self.uid = uid
        self.cap = None
        try:
            self.cap = uvc.Capture(self.uid)
        except Exception as e:
            self.cap = None
            raise RuntimeError(
                f"[UVCCamera] Failed to open camera {self._cam_topic}: {e}\n"
                '    If this is a permissions problem:  sudo "$(which teleimager-server)" --setup-permissions')

        try:
            self.cap.frame_mode = self._choose_mode(self.cap, width=self._img_shape[1], height=self._img_shape[0], fps=self._fps)
        except Exception as e:
            self.cap = None
            raise RuntimeError(f"[UVCCamera] Failed to set mode for {self._cam_topic}: {e}")

        # Keep the frame rate constant in low light when the camera supports it.
        control = next((c for c in self.cap.controls if c.display_name == "Auto Exposure Priority"), None)
        if control is None:
            logger_mp.debug(f"[UVCCamera] {cam_topic}: Auto Exposure Priority not supported")
        else:
            try:
                control.value = 0
            except Exception as e:
                logger_mp.debug(f"[UVCCamera] {cam_topic}: failed to set Auto Exposure Priority=0: {e}")

        logger_mp.info(str(self))

    @staticmethod
    def get_uvc_module():
        try:
            import uvc
            return uvc
        except ImportError:
            msg = (
                f"[UVC] pupil-labs-uvc (import name 'uvc') not installed, for interpreter {sys.executable}.  You can try:\n"
                "    [1/2] sudo apt install -y libusb-1.0-0-dev libturbojpeg-dev\n"
                "    [2/2] pip install \"teleimager[uvc]\"\n"
            )
            logger_mp.error(msg)
            sys.exit(1)

    def __str__(self):
        color = f"color_zmq=on (port={self._color_zmq_port})" if self._enable_color_zmq else "color_zmq=off"
        webrtc = f"webrtc=on (port={self._webrtc_port})" if self._enable_webrtc else "webrtc=off"
        return f" 📷 Camera {self._cam_topic!r:<22} uvc, {self._img_shape[0]}x{self._img_shape[1]}@{self._fps}fps, MJPG, {color}, {webrtc}"

    def _choose_mode(self, cap, width=None, height=None, fps=None):
        for m in cap.available_modes:
            if m.width == width and m.height == height and m.fps == fps and m.format_name == "MJPG":
                return m
        raise ValueError("[UVCCamera] No matching uvc mode found")

    def _update_frame(self):
        if self.cap is not None:
            frame = self.cap.get_frame_robust() # get_frame(timeout=500)
            if frame is not None:
                if self._enable_color_zmq:
                    if frame.jpeg_buffer is not None:
                        self._color_zmq_buffer.write(bytes(frame.jpeg_buffer))

                if self._webrtc_connected.is_set():
                    if frame.jpeg_buffer is not None:
                        self._write_webrtc_jpeg(bytes(frame.jpeg_buffer))
                    elif frame.bgr is not None:
                        self._webrtc_buffer.write(av.VideoFrame.from_ndarray(frame.bgr, format="bgr24"))

                if not self._ready.is_set():
                    self._ready.set()
            else:
                raise RuntimeError

    def release(self):
        # if usbhub is plugged out, calling stop_streaming and close may hang forever.
        # try:
        #     self.cap.stop_streaming()
        # except Exception:
        #     pass
        # try:
        #     self.cap.close()
        # except Exception:
        #     pass
        # self.cap = None
        logger_mp.info(f"[Teleimager] Released {self._cam_topic}")

    @staticmethod
    def _list_video_paths():
        base = Path("/sys/class/video4linux")
        if not base.exists():
            return []
        return [f"/dev/{name}" for name in sorted(p.name for p in base.iterdir()) if name.startswith("video")]

    @staticmethod
    def _is_like_rgb(video_path):
        try:
            container = av.open(video_path, format="v4l2")
        except Exception:
            return False
        try:
            for frame in container.decode(container.streams.video[0]):
                return not frame.format.name.startswith("gray")
            return False
        except Exception:
            return False
        finally:
            container.close()

    @staticmethod
    def _get_ppath_from_vpath(video_path):
        sysfs_path = Path("/sys/class/video4linux") / Path(video_path).name / "device"
        return str(sysfs_path.resolve())

    @staticmethod
    def _get_uid_from_ppath(physical_path):
        def read_file(path):
            return path.read_text().strip() if path.exists() else None

        pdir = Path(physical_path)
        busnum_file = pdir / "busnum"
        devnum_file = pdir / "devnum"
        if not (busnum_file.exists() and devnum_file.exists()):
            pdir = pdir.parent
            busnum_file = pdir / "busnum"
            devnum_file = pdir / "devnum"
        if busnum_file.exists() and devnum_file.exists():
            return f"{read_file(busnum_file)}:{read_file(devnum_file)}"
        return None

    @staticmethod
    def _usb_attrs_from_ppath(physical_path):
        """
        Walk up from a video node's interface dir to the parent USB device dir
        and read its identifier attributes straight from sysfs. Pure sysfs — no
        libuvc, so it works even when the camera cannot be opened. Deliberately
        duplicated from V4L2Camera (each camera class harvests its own ids).
        Returns serial_number / bcd_device / vid_pid, plus name / manufacturer /
        idVendor / idProduct for the discovery report.
        """
        def _read(path):
            try:
                with open(path, "r", encoding="utf-8", errors="ignore") as f:
                    return f.read().strip()
            except Exception:
                return None

        d = Path(physical_path) if physical_path else None
        for _ in range(10):
            if d is None or not d.is_dir():
                break
            vid = _read(d / "idVendor")
            pid = _read(d / "idProduct")
            if vid and pid:
                return {
                    "serial_number": _read(d / "serial"),
                    "bcd_device": _read(d / "bcdDevice"),
                    "vid_pid": f"{vid}:{pid}",
                    "name": _read(d / "product"),
                    "manufacturer": _read(d / "manufacturer"),
                    "idVendor": vid,
                    "idProduct": pid,
                }
            if d.parent == d:
                break
            d = d.parent
        return {"serial_number": None, "bcd_device": None, "vid_pid": None,
                "name": None, "manufacturer": None, "idVendor": None, "idProduct": None}

    @classmethod
    def scan(cls):
        """
        Discover all UVC RGB cameras via a self-contained sysfs crawl (decoupled
        from V4L2's; the duplication is intentional). Each card's fields map to
        this class's yaml identifier keys (physical_path / serial_number /
        bcd_device / vid_pid / video_id). The uid (busnum:devnum) that libuvc
        needs to OPEN the device at runtime is likewise read from sysfs.
        RealSense-owned nodes are NOT excluded here — that cross-driver
        reconciliation is done by CameraFinder, which sees all drivers.
        """
        cards = []
        for vpath in cls._list_video_paths():
            if not cls._is_like_rgb(vpath):
                continue
            ppath = cls._get_ppath_from_vpath(vpath)
            uid = cls._get_uid_from_ppath(ppath)
            attrs = cls._usb_attrs_from_ppath(ppath)
            cards.append({
                "type": "uvc",
                "video_path": vpath,
                "video_id": int(vpath.replace("/dev/video", "")),
                "physical_path": ppath,
                "uid": uid,
                "dev_info": {
                    "name": attrs["name"],
                    "manufacturer": attrs["manufacturer"],
                    "idVendor": attrs["idVendor"],
                    "idProduct": attrs["idProduct"],
                },
                "serial_number": attrs["serial_number"],
                "bcd_device": attrs["bcd_device"],
                "vid_pid": attrs["vid_pid"],
            })
        return cards

    @classmethod
    def from_config(cls, cam_topic, server_cfg):
        physical_path = str(server_cfg.get("physical_path")) if server_cfg.get("physical_path") else None
        serial_number = str(server_cfg.get("serial_number")) if server_cfg.get("serial_number") else None
        _bcd = server_cfg.get("bcd_device")
        bcd_device = f"{_bcd:04d}" if type(_bcd) is int else (str(_bcd) if _bcd else None)
        vid_pid = str(server_cfg.get("vid_pid")) if server_cfg.get("vid_pid") else None

        # Self-contained resolution: UVC runs its OWN scan and maps the yaml
        # identifier to the libuvc uid needed to open the device. RealSense-owned
        # nodes are dropped (libuvc cannot open them); this cross-driver exclusion
        # is duplicated here on purpose so the driver needs no CameraFinder.
        rs_paths = set(RealSenseCamera._list_video_paths())
        cards = [c for c in cls.scan() if c["video_path"] not in rs_paths]

        def _uid(key, value, unique):
            matches = [c for c in cards if c.get(key) == value]
            if unique and len(matches) > 1:
                raise ValueError(f"Multiple UVCCamera found with {key} {value}")
            return matches[0]["uid"] if matches else None

        if physical_path is not None:
            uid = _uid("physical_path", physical_path, unique=False)
            if uid is None:
                logger_mp.error(f"[Teleimager] Cannot find UVCCamera for {cam_topic} with physical path {physical_path}")
                return None
            else:
                return cls(cam_topic, uid, server_cfg)

        # once you specify either `physical_path` or `serial_number`, the system will no longer fall back to searching by `video_id`.
        # ——— even if no camera matches the given path/serial.
        if serial_number is not None:
            uid = _uid("serial_number", serial_number, unique=True)
            if uid is None:
                logger_mp.error(f"[Teleimager] Cannot find UVCCamera for {cam_topic} with serial number {serial_number}")
                return None
            return cls(cam_topic, uid, server_cfg)

        if bcd_device is not None:
            uid = _uid("bcd_device", bcd_device, unique=True)
            if uid is None:
                logger_mp.error(f"[Teleimager] Cannot find UVCCamera for {cam_topic} with bcd_device {bcd_device}")
                return None
            return cls(cam_topic, uid, server_cfg)

        if vid_pid is not None:
            uid = _uid("vid_pid", vid_pid, unique=True)
            if uid is None:
                logger_mp.error(f"[Teleimager] Cannot find UVCCamera for {cam_topic} with vid_pid {vid_pid}")
                return None
            return cls(cam_topic, uid, server_cfg)

        video_id = server_cfg.get("video_id", 0)
        video_id = int(video_id) if video_id is not None else 0
        uid = _uid("video_id", video_id, unique=True)
        if uid is None:
            logger_mp.error(f"[Teleimager] Cannot find UVCCamera for {cam_topic} with video_id {video_id}")
            return None
        return cls(cam_topic, uid, server_cfg)

class V4L2Camera(BaseCamera):
    def __init__(self, cam_topic, video_path, server_cfg):
        super().__init__(cam_topic, server_cfg)
        self._video_path = video_path

        # JPEG-first: default to MJPG (raw JPEG straight to ZMQ, decode lazily for
        # WebRTC); fall back to YUYV (decode to BGR, re-encode for ZMQ) only when the
        # device offers no MJPG. Captured through PyAV (libav v4l2 demuxer).
        if not shutil.which("v4l2-ctl"):
            raise RuntimeError(
                f"[V4L2Camera] Camera {self._cam_topic}: v4l2-ctl is required to pick the "
                "pixel format. Install it:  sudo apt install -y v4l-utils")
        info = self._v4l2_device_info(video_path) or {}
        formats = {m["format"] for m in info.get("modes", [])}
        self._passthrough = "MJPG" in formats
        input_format = "mjpeg" if self._passthrough else "yuyv422"

        # Keep the frame rate constant in low light if the control exists.
        result = subprocess.run(["v4l2-ctl", "-d", self._video_path, "--set-ctrl=exposure_dynamic_framerate=0"], capture_output=True, text=True)
        if result.returncode != 0:
            logger_mp.debug(f"[V4L2Camera] {cam_topic}: exposure_dynamic_framerate not supported")

        self.container = av.open(self._video_path, format="v4l2", options={
            "input_format": input_format,
            "video_size": f"{self._img_shape[1]}x{self._img_shape[0]}",
            "framerate": str(self._fps),
        })
        self._demux = self.container.demux(self.container.streams.video[0])

        try:
            can_read = len(bytes(next(self._demux))) > 0
        except StopIteration:
            can_read = False
        except Exception:
            self.release()
            raise
        if not can_read:
            self.release()
            raise RuntimeError(f"[V4L2Camera] Camera {self._cam_topic} failed to initialize or read frames.")
        else:
            logger_mp.info(str(self))

    def __str__(self):
        color = f"color_zmq=on (port={self._color_zmq_port})" if self._enable_color_zmq else "color_zmq=off"
        webrtc = f"webrtc=on (port={self._webrtc_port})" if self._enable_webrtc else "webrtc=off"
        return f" 📷 Camera {self._cam_topic!r:<22} v4l2, {self._img_shape[0]}x{self._img_shape[1]}@{self._fps}fps, {color}, {webrtc}"

    def _update_frame(self):
        if self.container is None:
            return
        packet = next(self._demux)
        if self._passthrough:
            # MJPG source: raw JPEG straight to ZMQ (no re-encode, like UVCCamera);
            # decode to BGR lazily only when WebRTC needs it.
            jpeg_bytes = bytes(packet)
            if not jpeg_bytes:
                return
            if self._enable_color_zmq:
                self._color_zmq_buffer.write(jpeg_bytes)
            if self._webrtc_connected.is_set():
                self._write_webrtc_jpeg(jpeg_bytes)
        else:
            # YUYV source: decode to BGR (libswscale); re-encode for ZMQ.
            frames = packet.decode()
            if not frames:
                return
            frame = frames[0]
            if self._webrtc_connected.is_set():
                self._webrtc_buffer.write(frame)
            if self._enable_color_zmq:
                self._color_zmq_buffer.write(_turbojpeg.encode(frame.to_ndarray(format="bgr24"), quality=95))

        if not self._ready.is_set():
            self._ready.set()

    def release(self):
        c = getattr(self, "container", None)
        if c is not None:
            try:
                c.close()
            except Exception:
                pass
        self.container = None
        logger_mp.info(f"[Teleimager] Released {self._cam_topic}")

    @staticmethod
    def _v4l2_device_info(video_path):
        """
        Query one node's capabilities + capture modes with `v4l2-ctl`.
        Returns None when v4l2-ctl is missing or the node can't be queried.
        """
        def _run(extra):
            try:
                r = subprocess.run(["v4l2-ctl", "-d", video_path] + extra,
                                   capture_output=True, text=True, timeout=5)
                return r.stdout or ""
            except Exception:
                return ""

        txt = _run(["--all"])
        if not txt:
            return None

        modes = []
        cur_fmt = None
        for line in _run(["--list-formats-ext"]).splitlines():
            mfmt = re.search(r"\[\d+\]:\s*'(\w+)'", line)
            msize = re.search(r"Size:\s*\w+\s+(\d+)x(\d+)", line)
            mint = re.search(r"Interval:.*\(([\d.]+)\s*fps\)", line)
            if mfmt:
                cur_fmt = mfmt.group(1)
            elif msize:
                modes.append({"format": cur_fmt, "width": int(msize.group(1)),
                              "height": int(msize.group(2)), "fps": []})
            elif mint and modes:
                modes[-1]["fps"].append(float(mint.group(1)))

        return {
            "is_capture": "Video Capture" in txt,
            "modes": modes,
        }

    @staticmethod
    def _can_grab(video_path):
        """
        Definitive test that a node actually yields images. Many /dev/video*
        nodes advertise a "Video Capture" capability but produce no frames —
        e.g. the metadata / control sibling node that a UVC camera exposes
        alongside its real node. Opened via PyAV (libav v4l2), like V4L2Camera.
        """
        try:
            container = av.open(video_path, format="v4l2")
        except Exception:
            return False
        try:
            for packet in container.demux(container.streams.video[0]):
                return len(bytes(packet)) > 0
            return False
        except Exception:
            return False
        finally:
            container.close()

    # --- Self-contained identifier harvest -------------------------------
    # V4L2 owns its own sysfs crawl and does NOT reuse the UVC scan. The
    # values it produces (physical_path / serial_number / bcd_device /
    # vid_pid) match the UVC scan's when both drivers can see the device,
    # but the logic is independent: a camera libuvc cannot open is still
    # bindable here. (Duplication with UVCCamera is intentional — each
    # camera class stays self-sufficient.)

    @staticmethod
    def _get_ppath_from_vpath(video_path):
        sysfs_path = Path("/sys/class/video4linux") / Path(video_path).name / "device"
        return str(sysfs_path.resolve())

    @staticmethod
    def _usb_attrs_from_ppath(physical_path):
        """
        Walk up from a video node's interface dir to the parent USB device
        dir and read its identifier attributes straight from sysfs. Pure
        sysfs — works even when libuvc cannot open the camera. Returns
        {"serial_number", "bcd_device", "vid_pid"} (values may be None for
        non-USB / CSI nodes). vid_pid is "xxxx:xxxx" to match the UVC scan.
        """
        def _read(path):
            try:
                with open(path, "r", encoding="utf-8", errors="ignore") as f:
                    return f.read().strip()
            except Exception:
                return None

        d = Path(physical_path) if physical_path else None
        for _ in range(10):
            if d is None or not d.is_dir():
                break
            vid = _read(d / "idVendor")
            pid = _read(d / "idProduct")
            if vid and pid:
                return {
                    "serial_number": _read(d / "serial"),
                    "bcd_device": _read(d / "bcdDevice"),
                    "vid_pid": f"{vid}:{pid}",
                    "name": _read(d / "product"),
                    "manufacturer": _read(d / "manufacturer"),
                }
            if d.parent == d:
                break
            d = d.parent
        return {"serial_number": None, "bcd_device": None, "vid_pid": None,
                "name": None, "manufacturer": None}

    @classmethod
    def _list_identifiers(cls):
        """
        Harvest every /dev/video* node's stable identifiers via V4L2's own
        sysfs crawl (decoupled from the UVC scan). Cheap: pure sysfs, no
        v4l2-ctl and no cv2. Used by both scan() (report) and from_config()
        (resolution).
        """
        base = Path("/sys/class/video4linux")
        if not base.exists():
            return []
        out = []
        for name in sorted(p.name for p in base.iterdir()):
            if not name.startswith("video"):
                continue
            vpath = f"/dev/{name}"
            ppath = cls._get_ppath_from_vpath(vpath)
            attrs = cls._usb_attrs_from_ppath(ppath)
            out.append({
                "video_path": vpath,
                "video_id": int(name.replace("video", "")),
                "physical_path": ppath,
                "serial_number": attrs["serial_number"],
                "bcd_device": attrs["bcd_device"],
                "vid_pid": attrs["vid_pid"],
                "name": attrs["name"],
                "manufacturer": attrs["manufacturer"],
            })
        return out

    @classmethod
    def _resolve_vpath(cls, ids, key, value):
        """
        Return the single capture node whose identifier `key` == `value`.
        A UVC/CSI device exposes a real capture node plus metadata/control
        siblings that share the same USB identifier, so matches are narrowed
        to nodes that expose capture formats and actually grab a frame; a
        still-ambiguous match (two distinct cameras of the same model by
        vid_pid) raises.
        """
        matches = [r["video_path"] for r in ids if r.get(key) == value]
        if not matches:
            return None
        # Drop metadata/control siblings: they share the USB id but expose no capture formats.
        matches = [v for v in matches if (cls._v4l2_device_info(v) or {}).get("modes")]
        grabbable = [v for v in matches if cls._can_grab(v)]
        pool = grabbable or matches
        if not pool:
            return None
        if len(pool) > 1:
            raise ValueError(f"Multiple V4L2 capture nodes match {key}={value}: {pool}")
        return pool[0]

    @classmethod
    def scan(cls):
        """
        Discover V4L2 capture nodes via a self-contained `v4l2-ctl` crawl.
        Unlike the UVC scan this also surfaces GMSL / MIPI-CSI nodes that carry
        no USB descriptor. Card field `video_id` maps to this class's yaml
        identifier; USB cameras can still be pinned by serial_number / bcd_device
        / vid_pid, which are resolved through the UVC scan by CameraFinder.

        A node is only reported if it (a) advertises Video Capture, (b) exposes
        at least one capture pixel format, and (c) actually grabs a frame — so
        metadata / control nodes that can't produce images are filtered out.
        """
        base = Path("/sys/class/video4linux")
        if not base.exists():
            return []
        id_map = {r["video_path"]: r for r in cls._list_identifiers()}
        cards = []
        for name in sorted(p.name for p in base.iterdir()):
            if not name.startswith("video"):
                continue
            vpath = f"/dev/{name}"
            info = cls._v4l2_device_info(vpath)
            if info is None or not info.get("is_capture"):
                continue
            if not info.get("modes"):        # metadata / control node: no capture formats
                continue
            if not cls._can_grab(vpath):      # declares capture but yields no frame
                continue
            ident = id_map.get(vpath, {})
            cards.append({
                "type": "v4l2",
                "video_path": vpath,
                "video_id": int(name.replace("video", "")),
                "physical_path": ident.get("physical_path"),
                "serial_number": ident.get("serial_number"),
                "bcd_device": ident.get("bcd_device"),
                "vid_pid": ident.get("vid_pid"),
                "name": ident.get("name"),
                "manufacturer": ident.get("manufacturer"),
                "modes": info.get("modes", []),
            })
        return cards

    @classmethod
    def from_config(cls, cam_topic, server_cfg):
        video_id = server_cfg.get("video_id", 0)
        video_path = f"/dev/video{video_id}" if video_id is not None else None
        physical_path = str(server_cfg.get("physical_path")) if server_cfg.get("physical_path") else None
        serial_number = str(server_cfg.get("serial_number")) if server_cfg.get("serial_number") else None
        _bcd = server_cfg.get("bcd_device")
        bcd_device = f"{_bcd:04d}" if type(_bcd) is int else (str(_bcd) if _bcd else None)
        vid_pid = str(server_cfg.get("vid_pid")) if server_cfg.get("vid_pid") else None

        # Self-contained resolution: V4L2 harvests its OWN sysfs identifiers (no
        # CameraFinder). A camera libuvc cannot open is still bindable by
        # physical_path / serial_number / bcd_device / vid_pid.
        ids = cls._list_identifiers()

        if physical_path is not None:
            vpath = cls._resolve_vpath(ids, "physical_path", physical_path)
            if vpath is None:
                logger_mp.error(f"[Teleimager] Cannot find V4L2Camera for {cam_topic} with physical path {physical_path}")
                return None
            else:
                return cls(cam_topic, vpath, server_cfg)

        # once you specify either `physical_path` or `serial_number`, the system will no longer fall back to searching by `video_id`.
        # ——— even if no camera matches the given path/serial.
        if serial_number is not None:
            vpath = cls._resolve_vpath(ids, "serial_number", serial_number)
            if vpath is None:
                logger_mp.error(f"[Teleimager] Cannot find V4L2Camera for {cam_topic} with serial number {serial_number}")
                return None
            return cls(cam_topic, vpath, server_cfg)

        if bcd_device is not None:
            vpath = cls._resolve_vpath(ids, "bcd_device", bcd_device)
            if vpath is None:
                logger_mp.error(f"[Teleimager] Cannot find V4L2Camera for {cam_topic} with bcd_device {bcd_device}")
                return None
            return cls(cam_topic, vpath, server_cfg)

        if vid_pid is not None:
            vpath = cls._resolve_vpath(ids, "vid_pid", vid_pid)
            if vpath is None:
                logger_mp.error(f"[Teleimager] Cannot find V4L2Camera for {cam_topic} with vid_pid {vid_pid}")
                return None
            return cls(cam_topic, vpath, server_cfg)

        if not any(r["video_path"] == video_path for r in ids):
            logger_mp.error(f"[Teleimager] Cannot find V4L2Camera for {cam_topic} with video_id {video_id}")
            return None
        return cls(cam_topic, video_path, server_cfg)

class GStreamerCamera(BaseCamera):
    def __init__(self, cam_topic, gst_pipeline, server_cfg):
        super().__init__(cam_topic, server_cfg)
        self._Gst = self.get_gstreamer_module()
        self._pipeline_str = gst_pipeline

        # single pipeline ending in an appsink; composite (e.g. binocular) inside
        # the pipeline itself with compositor if you need to merge multiple sources.
        self.pipe, self.sink = self._start_pipeline(self._pipeline_str)

        if self._pull_jpeg(self.sink, timeout_ns=5_000_000_000) is None:
            self.release()
            raise RuntimeError(f"[GStreamerCamera] Camera {self._cam_topic} failed to initialize or read frames.")
        else:
            logger_mp.info(str(self))

    def __str__(self):
        color = f"color_zmq=on (port={self._color_zmq_port})" if self._enable_color_zmq else "color_zmq=off"
        webrtc = f"webrtc=on (port={self._webrtc_port})" if self._enable_webrtc else "webrtc=off"
        return f" 📷 Camera {self._cam_topic!r:<22} gstreamer, {self._img_shape[0]}x{self._img_shape[1]}@{self._fps}fps, {color}, {webrtc}"

    @staticmethod
    def get_gstreamer_module():
        # A conda PyGObject ships glib/gio typelibs but no GStreamer ones, and the
        # repo reads GI_TYPELIB_PATH only at creation -- so extend it before the import.
        dirs = (glob.glob("/usr/lib/girepository-1.0")                  # Fedora/Arch, plain
                + glob.glob("/usr/lib/*linux-gnu*/girepository-1.0"))   # Debian/Ubuntu multiarch
        have = os.environ.get("GI_TYPELIB_PATH", "").split(":")
        add = [d for d in dirs if d not in have]
        if add:
            os.environ["GI_TYPELIB_PATH"] = ":".join([p for p in have if p] + add)
        try:
            import gi
            gi.require_version("Gst", "1.0")
            from gi.repository import Gst
            if not Gst.is_initialized():
                Gst.init(None)
            return Gst
        except Exception as e:
            if "Namespace" in str(e):
                # The distro typelib dirs were added above, so Gst is genuinely absent.
                logger_mp.error(
                    f"GStreamer typelibs missing ({e}).  Install them system-wide:\n"
                    "    sudo apt install gir1.2-gstreamer-1.0 gir1.2-gst-plugins-base-1.0"
                )
            else:
                # PyGObject must match the interpreter: conda ships its own, apt's serves the distro python.
                if os.path.exists(os.path.join(sys.prefix, "conda-meta")):
                    install = "        conda install -c conda-forge pygobject\n"
                elif any(p.endswith("/dist-packages") for p in sys.path):
                    install = "        sudo apt install python3-gi\n"
                else:
                    install = ("        pip install PyGObject\n"
                               "        (source build also needs: sudo apt install libgirepository1.0-dev libcairo2-dev)\n")
                logger_mp.error(
                    f"PyGObject/GStreamer not installed ({e}), for interpreter {sys.executable}.  Both are needed:\n"
                    "    [1/2] PyGObject — the Python binding, this interpreter only:\n"
                    f"{install}"
                    "    [2/2] GStreamer — typelibs + plugins, system-wide:\n"
                    "        sudo apt install gir1.2-gstreamer-1.0 gir1.2-gst-plugins-base-1.0 gstreamer1.0-plugins-{base,good,bad}"
                )
            sys.exit(1)

    def _start_pipeline(self, pipeline_str):
        Gst = self._Gst
        pipe = Gst.parse_launch(pipeline_str)
        # locate the appsink: prefer name=sink, otherwise the first appsink element
        sink = pipe.get_by_name("sink")
        if sink is None:
            it = pipe.iterate_sinks()
            while True:
                ok, elem = it.next()
                if ok != Gst.IteratorResult.OK:
                    break
                factory = elem.get_factory()
                if factory is not None and factory.get_name() == "appsink":
                    sink = elem
                    break
        if sink is None:
            raise RuntimeError(f"[GStreamerCamera] pipeline must contain an appsink (optionally name=sink): {pipeline_str}")

        sink.set_property("emit-signals", False)
        sink.set_property("sync", False)
        sink.set_property("max-buffers", 1)
        sink.set_property("drop", True)
        sink.set_property("caps", Gst.Caps.from_string("image/jpeg"))

        # Keep the frame rate constant in low light for v4l2src.
        applied = False
        it = pipe.iterate_elements()
        while True:
            ok, elem = it.next()
            if ok != Gst.IteratorResult.OK:
                break
            factory = elem.get_factory()
            if factory is not None and factory.get_name() == "v4l2src":
                applied = True
                try:
                    controls = elem.get_property("extra-controls") or Gst.Structure.new_empty("controls")
                    controls.set_value("exposure_dynamic_framerate", 0)
                    elem.set_property("extra-controls", controls)
                except Exception as e:
                    logger_mp.info(f"[GStreamerCamera] {self._cam_topic}: exposure_dynamic_framerate not applied ({e})")
        if not applied:
            logger_mp.debug("[GStreamerCamera] no v4l2src element; exposure_dynamic_framerate not applied")

        pipe.set_state(Gst.State.PLAYING)
        return pipe, sink

    def _pull_jpeg(self, sink, timeout_ns=1_000_000_000):
        """Pull one encoded JPEG buffer from the appsink and return its raw bytes."""
        Gst = self._Gst
        sample = sink.emit("try-pull-sample", timeout_ns)
        if sample is None:
            return None
        buf = sample.get_buffer()
        ok, mapinfo = buf.map(Gst.MapFlags.READ)
        if not ok:
            return None
        try:
            jpeg = bytes(mapinfo.data)
        finally:
            buf.unmap(mapinfo)
        return jpeg

    def _update_frame(self):
        jpeg_bytes = self._pull_jpeg(self.sink)
        if jpeg_bytes is None:
            raise RuntimeError

        # ZMQ gets the raw JPEG bytes directly — no re-encode (like UVCCamera).
        if self._enable_color_zmq:
            self._color_zmq_buffer.write(jpeg_bytes)

        # WebRTC needs raw frames, so decode lazily only when a client is connected.
        if self._webrtc_connected.is_set():
            self._write_webrtc_jpeg(jpeg_bytes)

        if not self._ready.is_set():
            self._ready.set()

    def release(self):
        p = getattr(self, "pipe", None)
        if p is not None:
            try:
                p.set_state(self._Gst.State.NULL)
            except Exception:
                pass
        self.pipe = None
        logger_mp.info(f"[Teleimager] Released {self._cam_topic}")

    @staticmethod
    def _get_devlinks_from_vpath(video_path):
        # udev symlinks that realize the same identifiers the other drivers use:
        #   physical_path -> /dev/v4l/by-path  (USB topology / physical port)
        #   serial_number -> /dev/v4l/by-id    (vendor/model/serial)
        # Both are stable across replug/reboot, unlike the raw /dev/videoN.
        out = {"physical_path": None, "serial_number": None}
        if not video_path:
            return out
        try:
            target = Path(video_path).resolve()
        except Exception:
            return out
        for key, d in (("physical_path", Path("/dev/v4l/by-path")), ("serial_number", Path("/dev/v4l/by-id"))):
            if not d.exists():
                continue
            for link in sorted(d.iterdir()):
                try:
                    if link.resolve() == target:
                        out[key] = str(link)
                        break
                except Exception:
                    continue
        return out

    @classmethod
    def scan(cls):
        try:
            r = subprocess.run(["gst-device-monitor-1.0", "Video/Source"], capture_output=True, text=True, timeout=5)
            txt = r.stdout or ""
        except Exception:
            return []
        cards = []
        name, device = None, None
        for line in txt.splitlines():
            s = line.strip()
            mname = re.match(r"name\s*:\s*(.+)", s)
            # The v4l2 provider prints device.path; a PipeWire-exposed one prints api.v4l2.path.
            mdev = re.match(r"(?:device\.path|api\.v4l2\.path)\s*=\s*(/dev/video\d+)", s)
            mlaunch = re.search(r"gst-launch-1\.0\s+(.+)", s)
            if mname:
                name = mname.group(1).strip()
            elif mdev:
                device = mdev.group(1)
            elif mlaunch:
                launch = mlaunch.group(1).strip()
                launch = re.sub(r"\s*!\s*\.\.\.\s*$", "", launch).rstrip("! ").strip()

                if "realsense" in (name or "").lower():
                    name, device = None, None
                    continue
                # Prefer a replug-stable device path over the raw /dev/videoN.
                links = cls._get_devlinks_from_vpath(device)
                stable_device = links["physical_path"] or links["serial_number"] or device
                if stable_device:
                    if "device=" in launch:
                        launch = re.sub(r"device=\S+", f"device={stable_device}", launch, count=1)
                    elif re.match(r"^v4l2src\b", launch):
                        launch = re.sub(r"^v4l2src\b", f"v4l2src device={stable_device}", launch)
                    else:
                        launch = re.sub(r"^[^!]+", f"v4l2src device={stable_device}", launch, count=1)
                cards.append({
                    "type": "gstreamer",
                    "name": name,
                    "video_path": device,
                    "device_physical_path": links["physical_path"],
                    "device_serial_number": links["serial_number"],
                    "gst_pipeline": f"{launch} ! image/jpeg ! appsink name=sink",
                })
                name, device = None, None
        return cards

    @classmethod
    def from_config(cls, cam_topic, server_cfg):
        gst_pipeline = server_cfg.get("gst_pipeline")
        if not gst_pipeline:
            logger_mp.error(f"[Teleimager] type 'gstreamer' for {cam_topic} requires a 'gst_pipeline' (must contain appsink).")
            return None
        return cls(cam_topic, gst_pipeline, server_cfg)

# ========================================================
# teleimage server
# ========================================================
class TeleImageServer:
    def __init__(self, server_config):
        _apply_webrtc_config(server_config)
        self._server_config = server_config
        self._stop_event = threading.Event()
        self._cameras: dict[str, BaseCamera] = {}

        reload_uvcvideo_module()

        self._responder = ZMQ_Responder(self._server_config)
        self._zmq_publisher_manager = ZMQ_PublisherManager.get_instance()
        self._webrtc_publisher_manager = WebRTC_PublisherManager.get_instance()
        self._publisher_threads = []  # keep references for graceful join

        try:
            # Load cameras from self._server_config["camera"]
            for cam_topic, server_cfg in self._server_config["camera"].items():
                # Breaking rename: fail loudly instead of silently ignoring old keys
                for old, new in (("type", "driver_type"), ("enable_zmq", "enable_color_zmq"),
                                 ("zmq_port", "color_zmq_port"), ("enable_depth", "enable_depth_zmq")):
                    if old in server_cfg:
                        raise ValueError(f"[Teleimager] {cam_topic}: config key '{old}' was renamed to '{new}'")

                driver_type = server_cfg.get("driver_type", "uvc").lower()
                enable_color_zmq = server_cfg.get("enable_color_zmq", False)
                enable_depth_zmq = server_cfg.get("enable_depth_zmq", False)
                if enable_depth_zmq and driver_type != "realsense":
                    raise ValueError(f"[Teleimager] {cam_topic}: enable_depth_zmq is only supported for realsense cameras")
                if not enable_color_zmq and not server_cfg.get("enable_webrtc", False) and not enable_depth_zmq:
                    continue

                if driver_type == "v4l2":
                    self._cameras[cam_topic] = V4L2Camera.from_config(cam_topic, server_cfg)
                elif driver_type == "realsense":
                    rs = RealSenseCamera.get_realsense_module()
                    logger_mp.info(f"[Teleimager] RealSense SDK {rs.__version__} ({rs.__file__})")
                    self._cameras[cam_topic] = RealSenseCamera.from_config(cam_topic, server_cfg)
                elif driver_type == "uvc":
                    self._cameras[cam_topic] = UVCCamera.from_config(cam_topic, server_cfg)
                elif driver_type == "gstreamer":
                    self._cameras[cam_topic] = GStreamerCamera.from_config(cam_topic, server_cfg)
                else:
                    logger_mp.error(f"[Teleimager] Unknown driver_type {driver_type} for {cam_topic}, skipping...")
                    continue
        except Exception:
            logger_mp.error("[Teleimager] Initialization failed", exc_info=True)
            self._clean_up()
            sys.exit(1)

        logger_mp.info("[Teleimager] has started, waiting for client connections...")

    def _update_frames(self, cam_topic: str, camera: BaseCamera):
        try:
            while not self._stop_event.is_set():
                try:
                    camera._update_frame()
                except Exception as e:
                    logger_mp.error(f"[Teleimager] Error updating frame for {cam_topic} camera: {e}")
                    self._stop_event.set()
                    break
        except Exception as e:
            logger_mp.error(f"[Teleimager] Failed to update frames for {cam_topic} camera: {e}")
            self._stop_event.set()

    def _color_zmq_pub(self, cam_topic: str, camera: BaseCamera):
        try:
            no_frame_warned = False
            while not self._stop_event.is_set():
                message = camera.get_color_zmq_message(timeout=0.5)

                if message is None:
                    if not no_frame_warned:
                        logger_mp.warning(f"[Teleimager] {cam_topic} produced no new frame for 0.5s.")
                        no_frame_warned = True
                    continue

                no_frame_warned = False
                self._zmq_publisher_manager.publish(message, camera.get_color_zmq_port())
        except Exception as e:
            logger_mp.error(f"[Teleimager] Failed to publish zmq frame from {cam_topic} camera: {e}")
            self._stop_event.set()

    def _depth_zmq_pub(self, cam_topic: str, camera: BaseCamera):
        try:
            no_frame_warned = False
            while not self._stop_event.is_set():
                message = camera.get_depth_zmq_message(timeout=0.5)

                if message is None:
                    if not no_frame_warned:
                        logger_mp.warning(f"[Teleimager] {cam_topic} produced no new depth frame for 0.5s.")
                        no_frame_warned = True
                    continue

                no_frame_warned = False
                self._zmq_publisher_manager.publish(message, camera.get_depth_zmq_port())
        except Exception as e:
            logger_mp.error(f"[Teleimager] Failed to publish depth frame from {cam_topic} camera: {e}")
            self._stop_event.set()

    def _webrtc_pub(self, cam_topic: str, camera: BaseCamera):
        try:
            webrtc_codec = camera.get_webrtc_codec()
            connected = self._webrtc_publisher_manager.connected_event(camera.get_webrtc_port(), codec_pref=webrtc_codec)
            camera.set_webrtc_connected(connected)
            no_frame_warned = False
            while not self._stop_event.is_set():
                if not connected.is_set():
                    connected.wait(0.1)
                    continue

                frame = camera.get_webrtc_frame(timeout=0.5)
                if frame is not None:
                    no_frame_warned = False
                    self._webrtc_publisher_manager.publish(frame, camera.get_webrtc_port(), codec_pref=webrtc_codec)
                elif connected.is_set() and not no_frame_warned:
                    logger_mp.warning(f"[Teleimager] {cam_topic} produced no new frame for 0.5s.")
                    no_frame_warned = True
        except Exception as e:
            logger_mp.error(f"[Teleimager] Failed to publish rtc frame from {cam_topic} camera: {e}")
            self._stop_event.set()

    def _clean_up(self):
        self._responder.stop()
        for t in self._publisher_threads:
            if t.is_alive():
                t.join(timeout=1.0)
        self._publisher_threads.clear()
        
        try:
            self._zmq_publisher_manager.close()
        except Exception:
            pass
        try:
            self._webrtc_publisher_manager.close()
        except Exception:
            pass

        for cam in self._cameras.values():
            if cam:
                try:
                    cam.release()
                except Exception as e:
                    logger_mp.error(f"[Teleimager] Error releasing camera {cam._cam_topic}: {e}")
        logger_mp.info("[Teleimager] Clean up completed. Server stopped.")

    # --------------------------------------------------------
    # public api
    # --------------------------------------------------------
    def start(self):
        for camera_topic, camera in self._cameras.items():
            if camera is None:
                logger_mp.error(f"[Teleimager] Camera {camera_topic} failed to initialize previously, cannot start.")
                self._stop_event.set()
                return
            t = threading.Thread(target=self._update_frames, args=(camera_topic, camera), daemon=True)
            t.start()
            self._publisher_threads.append(t)
        for camera_topic, camera in self._cameras.items():
            ready = camera.wait_until_ready(timeout=5.0)
            if not ready:
                logger_mp.error(f"[Teleimager] {camera_topic} ready timeout after 5s.")
                self._stop_event.set()
                return
        
        for camera_topic, camera in self._cameras.items():
            if camera.enable_webrtc():
                t = threading.Thread(target=self._webrtc_pub, args=(camera_topic, camera), daemon=True)
                t.start()
                self._publisher_threads.append(t)

            if camera.enable_color_zmq():
                t = threading.Thread(target=self._color_zmq_pub, args=(camera_topic, camera), daemon=True)
                t.start()
                self._publisher_threads.append(t)

            if camera.enable_depth_zmq():
                t = threading.Thread(target=self._depth_zmq_pub, args=(camera_topic, camera), daemon=True)
                t.start()
                self._publisher_threads.append(t)

    def wait_until_stopped(self):
        self._stop_event.wait()
        self._clean_up()

    def stop(self):
        self._stop_event.set()

# ========================================================
# utility functions
# ========================================================
def signal_handler(server, signum, frame):
    logger_mp.info(f"[Teleimager] Received signal {signum}, initiating graceful shutdown...")
    server.stop()

def set_performance_mode(cores=None):
    if PLATFORM.system != "Linux":
        return
    if cores is None:
        cores = HARDWARE_PROFILE.cpu_cores
        if cores is None:
            return
    try:
        import psutil
        # Never expand an affinity mask imposed by the launcher or container.
        allowed = os.sched_getaffinity(0) - PLATFORM.isolated_cpus
        cores = [c for c in cores if c in allowed]
        if not cores:
            logger_mp.warning("[Teleimager] No preferred CPU cores available; keeping current affinity.")
            return
        psutil.Process().cpu_affinity(cores)
        logger_mp.info(f"[Teleimager] CPU affinity: {cores}")
    except Exception as e:
        logger_mp.warning(f"[Teleimager] Cannot set CPU affinity: {e}")

def main():
    logger_mp.info(f"[Teleimager] TeleImager v{__version__}\n{PLATFORM}")

    # ANSI colors for --help, only when stdout is a real terminal (skipped when piped/redirected).
    _tty = sys.stdout.isatty()
    C = (lambda s, code: f"\033[{code}m{s}\033[0m" if _tty else s)
    head = lambda s: C(s, "1;36")   # bold cyan  — section / step titles
    cmd  = lambda s: C(s, "1;32")   # bold green — runnable commands
    flag = lambda s: C(s, "33")     # yellow     — flags / params
    dim  = lambda s: C(s, "2")      # dim        — notes / hints
    url  = lambda s: C(s, "4;34")   # underline blue — links
    # $(which ...) survives sudo's secure_path; kept out of the f-string below,
    # which cannot hold a backslash-escaped quote.
    setup_cmd = cmd('sudo "$(which teleimager-server)" --setup-service')

    guide = (
        f"{head('Getting started:')}\n"
        f"  Read the README first: {url('https://github.com/unitreerobotics/teleimager')}\n"
        "\n"
        f"  {head('Step 1')} — Discover connected cameras ('cf' = camera find):\n"
        f"      {cmd('teleimager-server')} {flag('--cf --uvc --v4l2 --gst --rs')}\n"
        f"    {dim('--cf by itself scans nothing. Add one flag per camera type you want to scan:')}\n"
        f"    {dim('  --uvc (USB UVC)  --v4l2 (V4L2)  --gst (GStreamer)  --rs (RealSense).')}\n"
        f"    {dim('Pass as many as you like; the example above scans all four backends.')}\n"
        "    The output lists each camera's video path, serial number, physical path, etc.\n"
        "\n"
        f"  {head('Step 2')} — Use the Camera Finder Report from Step 1 to fill in the config. Edit this file:\n"
        f"      {flag('~/.config/teleimager/teleimager_server.yaml')}\n"
        "    (the default, auto-created on first run; or use your own path via --config / $TELEIMAGER_CONFIG)\n"
        "\n"
        f"  {head('Step 3')} — Start the server:\n"
        f"      {cmd('teleimager-server')}\n"
        "\n"
        f"  {head('Step 4')} — Receive the streams:\n"
        f"      {flag('ZMQ')}    : {cmd('teleimager-client --host <server_ip>')}\n"
        f"      {flag('WebRTC')} : open {url('https://<server_ip>:<webrtc_port>')} in a browser\n"
        "\n"
        f"  {head('Step 5')} — Optional: run it as a service, so it comes up on every boot:\n"
        f"      {setup_cmd}"
    )
    parser = argparse.ArgumentParser(
        description="TeleImager: Unitree multi-camera image streaming service.",
        epilog=guide,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument('--setup-permissions', action='store_true', help='Grant camera access to non-root users (run once with sudo), then exit. Installs a udev rule, adds you to the video group, and allows the driver reload without a password.')
    parser.add_argument('--setup-service', action='store_true', help='Install and enable a systemd unit that starts this server on boot (run once with sudo), then exit. Serves the config already set up in ~/.config/teleimager.')
    parser.add_argument('--user', default=None, metavar='USER', help='(with --setup-permissions or --setup-service) Grant camera access / run the boot service as this account instead of $SUDO_USER. Needed from a root shell (`sudo su -`), where $SUDO_USER is unset.')
    parser.add_argument('--cf', action='store_true', help='Camera-finder mode: scan and print all connected cameras, then exit.')
    parser.add_argument('--uvc', action='store_true', help='In --cf, include the UVC (libuvc -> pyuvc) backend in the scan.')
    parser.add_argument('--v4l2', action='store_true', help='In --cf, include the V4L2 (PyAV) backend in the scan.')
    parser.add_argument('--gst', action='store_true', help='In --cf, include the GStreamer backend in the scan.')
    parser.add_argument('--rs', action='store_true', help='In --cf, include the RealSense (pyrealsense2) backend in the scan.')
    parser.add_argument('--no-affinity', action='store_false', dest='affinity', help='Do not pin the process to specific CPU cores.')
    parser.add_argument('--config', default=None, metavar='PATH', help='Path to a server yaml config (overrides $TELEIMAGER_CONFIG and the default user config dir).')
    parser.add_argument('--cert', default=None, metavar='PATH', help='Path to the TLS certificate (overrides the default ~/.config/teleimager/cert.pem).')
    parser.add_argument('--key', default=None, metavar='PATH', help='Path to the TLS private key (overrides the default ~/.config/teleimager/key.pem).')
    args = parser.parse_args()

    # One-shot host setup; touches only /etc, so it runs before anything that
    # reads the server config or pins CPU affinity.
    if args.setup_permissions:
        sys.exit(setup_permissions(args.user))
    if args.setup_service:
        sys.exit(setup_service(args.user))

    global CERT_PEM_PATH, KEY_PEM_PATH
    # --cert / --key override the defaults alongside the server yaml.
    if args.cert:
        CERT_PEM_PATH = Path(args.cert).expanduser().resolve()
    if args.key:
        KEY_PEM_PATH = Path(args.key).expanduser().resolve()

    if args.affinity:
        set_performance_mode()

    server_config = load_server_config(args.config)

    # if enable camera finder mode, just print cameras info and exit
    if args.cf:
        CameraFinder(enable_uvc=args.uvc,
                     enable_v4l2=args.v4l2,
                     enable_gstreamer=args.gst,
                     enable_realsense=args.rs)
        sys.exit(0)

    # WebRTC needs a TLS cert/key pair; verify it up front so a missing cert fails
    # fast here instead of crashing the WebRTC thread on every frame.
    if any(cfg.get("enable_webrtc", False) for cfg in (server_config.get("camera") or {}).values()):
        for label, p in (("certificate", CERT_PEM_PATH), ("private key", KEY_PEM_PATH)):
            if not p.exists():
                logger_mp.error(
                    f"[Teleimager] TLS {label} not found at {p}. WebRTC needs a cert/key pair. Either:\n"
                    f"  1) Put cert.pem / key.pem in the default config dir:\n"
                    f"       mkdir -p {CONFIG_DIR}\n"
                    f"       openssl req -x509 -newkey rsa:2048 -nodes -days 365 -keyout {CONFIG_DIR / 'key.pem'} -out {CONFIG_DIR / 'cert.pem'} -subj \"/CN=teleimager\"\n"
                    f"     (or copy existing ones: cp cert.pem key.pem {CONFIG_DIR}/)\n"
                    f"  2) Point at existing files on the CLI: teleimager-server --cert <path> --key <path>"
                )
                sys.exit(1)

    # start teleimage server
    server = TeleImageServer(server_config)
    server.start()

    # graceful shutdown handling
    signal.signal(signal.SIGINT, functools.partial(signal_handler, server))
    signal.signal(signal.SIGTERM, functools.partial(signal_handler, server))

    logger_mp.info("[Teleimager] Running... Press Ctrl+C to exit.")
    server.wait_until_stopped()

    # usbhub plugout may cause block process exit, no better solution for now
    # time.sleep(0.5)
    # os.killpg(os.getpgrp(), 9)

if __name__ == "__main__":
    main()
