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
"""Handle App camera control and send length-prefixed H264."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, replace
from fractions import Fraction
import json
import select
import socket
import struct
import threading
import time

import cv2
import logging_mp
import numpy as np

from ..frame import fit_frame


logger_mp = logging_mp.getLogger(__name__)
logger_mp.setLevel(logging_mp.INFO)

CLOSE_CAMERA = "CLOSE_CAMERA"
DEFAULT_STREAM_NAME = "robotree"
DEFAULT_FPS = 30
DEFAULT_BITRATE = 5_000_000
# Frame size used while a camera's own shape is unknown, and the configured
# upper limit of one immersive eye.
DEFAULT_FRAME_SHAPE = (960, 1280)
DEFAULT_MAX_BITRATE = 20_000_000
DEFAULT_MIN_BITRATE = 4_000_000
DEFAULT_VBV_SECONDS = 0.04
DEFAULT_PRESET = "superfast"
DEFAULT_THREADS = 4
SUPPORTED_CODECS = ("h264",)
RENDER_MODES = ("immersive", "window")

# Protocol version three: the App sends OPEN_STREAM with JSON naming the camera
# to show, and every video connection starts with a stream-info message that
# lists the cameras the App can switch between.
HEAD_SOURCE = "head"
LAYOUT_SINGLE = "single"
LAYOUT_STEREO = "stereo"
OPEN_STREAM = "OPEN_STREAM"
REQUEST_KEYFRAME = "REQUEST_KEYFRAME"
STREAM_INFO_MAGIC = b"RTSI"
STREAM_PROTOCOL_VERSION = 3

_MAX_COMMAND_BYTES = 64
_MAX_PAYLOAD_BYTES = 64 * 1024
_MAX_CONTROL_PACKET_BYTES = 4 + _MAX_COMMAND_BYTES + 4 + _MAX_PAYLOAD_BYTES
# Linux TCP_NOTSENT_LOWAT; the socket module does not export the constant.
_TCP_NOTSENT_LOWAT = getattr(socket, "TCP_NOTSENT_LOWAT", 25)
_KEYFRAME_MIN_INTERVAL = 0.5  # seconds between honored keyframe requests
_STALL_TIMEOUT = 5.0  # seconds without send progress before reconnecting
_STATS_INTERVAL = 5.0  # seconds between stream statistics log lines
_ALIGNMENT = 16  # H264 macroblock size; avoids decoder padding rows


@dataclass(frozen=True)
class StreamSettings:
    """Store the encoder and layout settings of the App stream.

    Attributes:
        fps: Nominal frame rate.
        window_shape: (height, width) used while a camera's shape is unknown.
        window_bitrate: Window budget in bits per second.
        eye_shape: (height, width) upper limit of one immersive eye.
        stereo_bitrate: Immersive budget in bits per second.
        min_bitrate: Floor of bitrate adaptation.
        codecs: Server codecs in preference order.
    """

    fps: int
    window_shape: tuple[int, int]
    window_bitrate: int
    eye_shape: tuple[int, int]
    stereo_bitrate: int
    min_bitrate: int
    codecs: tuple[str, ...]


def read_stream_settings(video_config: dict | None) -> StreamSettings:
    """Return the App stream settings of a ``tcp`` streaming section.

    Missing fields take their default, so a request never depends on an
    optional streaming file.
    """
    video = video_config or {}
    eye_shape = video.get("eye_shape", DEFAULT_FRAME_SHAPE)
    return StreamSettings(
        fps=int(video.get("fps", DEFAULT_FPS)),
        window_shape=(
            int(video.get("height", DEFAULT_FRAME_SHAPE[0])),
            int(video.get("width", DEFAULT_FRAME_SHAPE[1])),
        ),
        window_bitrate=int(video.get("bitrate", DEFAULT_BITRATE)),
        eye_shape=(int(eye_shape[0]), int(eye_shape[1])),
        stereo_bitrate=int(video.get("max_bitrate", DEFAULT_MAX_BITRATE)),
        min_bitrate=int(video.get("min_bitrate", DEFAULT_MIN_BITRATE)),
        codecs=tuple(video.get("codecs", SUPPORTED_CODECS)),
    )


@dataclass(frozen=True)
class StreamRequest:
    """Store one App stream request in protocol-independent form.

    Attributes:
        request_id: App request counter.
        camera: Requested stream name.
        host: Video destination host; empty selects the control peer.
        port: Video destination TCP port on the App.
        render_mode: ``immersive`` or ``window``.
        source: Camera to show in window mode; empty, or a camera the server
            does not offer, shows its first camera. The immersive view
            ignores it.
        decoders: (codec, max_width, max_height) the App can decode.
    """

    request_id: int
    camera: str
    host: str
    port: int
    render_mode: str
    source: str
    decoders: tuple[tuple[str, int, int], ...]


@dataclass(frozen=True)
class StreamGeometry:
    """Describe the encoded frame and the cameras the App can switch to.

    Attributes:
        codec: Encoder codec name, currently ``h264``.
        width: Encoded width in pixels.
        height: Encoded height in pixels.
        fps: Nominal frame rate.
        layout: ``single`` (one camera fills the frame) or ``stereo`` (both
            eyes side by side).
        source: Camera the frame shows.
        rects: (role, (x, y, width, height)) of each region, top-left origin:
            the two eyes for the head, in both layouts, else the source
            itself.
        cameras: Camera sources the App can request, in display order.
        bitrate: Bitrate budget in bits per second.
    """

    codec: str
    width: int
    height: int
    fps: int
    layout: str
    source: str
    rects: tuple[tuple[str, tuple[int, int, int, int]], ...]
    cameras: tuple[str, ...]
    bitrate: int

    def rect(self, role: str) -> tuple[int, int, int, int] | None:
        """Return the pixel rectangle of role, or None if the role is absent."""
        for name, rect in self.rects:
            if name == role:
                return rect
        return None

    def stream_info(self, request_id: int) -> bytes:
        """Return the RTSI message that starts a video connection."""
        info = {
            "version": STREAM_PROTOCOL_VERSION,
            "request_id": request_id,
            "codec": self.codec,
            "width": self.width,
            "height": self.height,
            "fps": self.fps,
            "bitrate": self.bitrate,
            "layout": self.layout,
            "source": self.source,
            "cameras": list(self.cameras),
            "rects": {role: list(rect) for role, rect in self.rects},
        }
        return STREAM_INFO_MAGIC + json.dumps(info, separators=(",", ":")).encode(
            "utf-8"
        )


def parse_stream_request(payload: bytes) -> StreamRequest:
    """Parse an OPEN_STREAM JSON payload.

    Raises:
        ValueError: The payload is not valid JSON or a field is invalid.
    """
    try:
        data = json.loads(payload.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ValueError(f"OPEN_STREAM payload is not JSON: {exc}") from exc
    if not isinstance(data, dict):
        raise ValueError("OPEN_STREAM payload must be a JSON object.")
    if data.get("version") != STREAM_PROTOCOL_VERSION:
        raise ValueError(f"Unsupported OPEN_STREAM version: {data.get('version')!r}.")
    request_id = data.get("request_id")
    if type(request_id) is not int or request_id < 0:
        raise ValueError("OPEN_STREAM request_id must be a non-negative integer.")
    camera = data.get("stream_name")
    if not isinstance(camera, str) or not camera:
        raise ValueError("OPEN_STREAM stream_name must be a non-empty string.")
    render_mode = data.get("render_mode")
    if render_mode not in RENDER_MODES:
        raise ValueError(f"OPEN_STREAM render_mode must be one of {RENDER_MODES!r}.")
    source = data.get("source", "")
    if not isinstance(source, str):
        raise ValueError("OPEN_STREAM source must be a string.")
    host = data.get("host", "")
    if not isinstance(host, str):
        raise ValueError("OPEN_STREAM host must be a string.")
    port = data.get("port")
    if type(port) is not int or not 0 < port <= 65535:
        raise ValueError(f"Invalid OPEN_STREAM port: {port!r}.")
    decoders = data.get("decoders")
    if not isinstance(decoders, dict) or not decoders:
        raise ValueError("OPEN_STREAM decoders must map codecs to size limits.")
    parsed = []
    for codec, limits in decoders.items():
        if not isinstance(codec, str) or not isinstance(limits, dict):
            raise ValueError("OPEN_STREAM decoders must map codec names to objects.")
        max_width, max_height = limits.get("max_width"), limits.get("max_height")
        if (
            type(max_width) is not int
            or type(max_height) is not int
            or max_width < _ALIGNMENT
            or max_height < _ALIGNMENT
        ):
            raise ValueError(
                f"OPEN_STREAM decoder {codec!r} needs max_width and max_height "
                f"of at least {_ALIGNMENT}."
            )
        parsed.append((codec, max_width, max_height))
    return StreamRequest(
        request_id=request_id,
        camera=camera,
        host=host,
        port=port,
        render_mode=render_mode,
        source=source,
        decoders=tuple(parsed),
    )


def select_stream_geometry(
    request: StreamRequest,
    *,
    cameras: tuple[str, ...],
    source_shape: Callable[[str], tuple[int, int] | None],
    eye_source_shape: Callable[[], tuple[int, int] | None],
    settings: StreamSettings,
) -> StreamGeometry | None:
    """Choose the encoded frame for a request; return None if no codec matches.

    The immersive view places both eyes side by side; each eye is the smallest
    of the head eye, the configured eye limit and half the App decoder width,
    rounded down to whole 16-pixel blocks. The window view fills the frame with
    the requested camera, scaled down to the App decoder limits with its
    aspect ratio kept; a head that is wider than one eye names its two halves
    as the eyes, and a mono head names the whole frame as both, so the App can
    enter the immersive view from it. Both carry the camera list, so the App
    can offer a switch between them.

    Args:
        request: Parsed App request.
        cameras: Camera sources the App can show, in display order.
        source_shape: (height, width) of the frame a source shows, or None.
        eye_source_shape: (height, width) of one decoded head eye, or None.
        settings: Encoder and layout settings.
    """
    limits = {codec: (width, height) for codec, width, height in request.decoders}
    codec = next((name for name in settings.codecs if name in limits), None)
    if codec is None:
        return None
    max_width, max_height = limits[codec]
    if request.render_mode == "immersive":
        eye_height, eye_width = _eye_shape(
            eye_source_shape(), settings.eye_shape, max_width // 2, max_height
        )
        rects = (
            ("head_left", (0, 0, eye_width, eye_height)),
            ("head_right", (eye_width, 0, eye_width, eye_height)),
        )
        layout, source = LAYOUT_STEREO, HEAD_SOURCE
        width, height, bitrate = 2 * eye_width, eye_height, settings.stereo_bitrate
    else:
        shape = source_shape(request.source)
        if shape is None or not shape[0] or not shape[1]:
            shape = settings.window_shape
        height, width = _fit_shape(shape, max_width, max_height)
        if request.source != HEAD_SOURCE:
            rects = ((request.source, (0, 0, width, height)),)
        elif (eye := eye_source_shape()) is not None and shape[1] > eye[1]:
            half = width // 2
            rects = (
                ("head_left", (0, 0, half, height)),
                ("head_right", (half, 0, half, height)),
            )
        else:
            rects = (
                ("head_left", (0, 0, width, height)),
                ("head_right", (0, 0, width, height)),
            )
        layout, source, bitrate = LAYOUT_SINGLE, request.source, settings.window_bitrate
    return StreamGeometry(
        codec=codec,
        width=width,
        height=height,
        fps=settings.fps,
        layout=layout,
        source=source,
        rects=rects,
        cameras=cameras,
        bitrate=bitrate,
    )


def _eye_shape(
    source_shape: tuple[int, int] | None,
    eye_shape: tuple[int, int],
    max_width: int,
    max_height: int,
) -> tuple[int, int]:
    """Return the (height, width) of one immersive eye, in 16-pixel blocks."""
    height, width = eye_shape
    if source_shape is not None:
        height = min(height, source_shape[0])
        width = min(width, source_shape[1])
    width = min(width, max_width)
    height = min(height, max_height)
    return (
        max(_ALIGNMENT, height - height % _ALIGNMENT),
        max(_ALIGNMENT, width - width % _ALIGNMENT),
    )


def _fit_shape(
    shape: tuple[int, int],
    max_width: int,
    max_height: int,
) -> tuple[int, int]:
    """Return the (height, width) of one camera scaled into the decoder limits.

    The aspect ratio is kept, a frame smaller than the limits is not enlarged,
    and both sides are rounded down to whole 16-pixel blocks.
    """
    height, width = shape
    scale = min(max_width / width, max_height / height, 1.0)
    width = max(_ALIGNMENT, int(width * scale) // _ALIGNMENT * _ALIGNMENT)
    height = max(_ALIGNMENT, int(height * scale) // _ALIGNMENT * _ALIGNMENT)
    return height, width


def compose_stream_frame(
    frames_by_role: dict,
    geometry: StreamGeometry,
) -> np.ndarray:
    """Place each role's BGR frame into its rectangle of the encoded frame.

    Frames that already match their rectangle are copied without resampling;
    others are fitted. Missing roles get a labeled placeholder.
    """
    output = np.zeros((geometry.height, geometry.width, 3), dtype=np.uint8)
    for role, (x, y, width, height) in geometry.rects:
        frame = frames_by_role.get(role)
        if frame is None:
            _draw_placeholder(output, x, y, width, height)
            continue
        if not isinstance(frame, np.ndarray) or frame.ndim != 3 or frame.shape[2] != 3:
            raise ValueError("camera frame must be a BGR array.")
        output[y : y + height, x : x + width] = fit_frame(frame, width, height)
    return output


def _draw_placeholder(
    output: np.ndarray,
    x: int,
    y: int,
    width: int,
    height: int,
) -> None:
    """Write the "nocarema" label centered in one black tile."""
    font_scale = min(width / 400, height / 200)
    thickness = max(1, round(font_scale * 2))
    (text_width, text_height), _ = cv2.getTextSize(
        "nocarema", cv2.FONT_HERSHEY_SIMPLEX, font_scale, thickness
    )
    cv2.putText(
        output,
        "nocarema",
        (x + (width - text_width) // 2, y + (height + text_height) // 2),
        cv2.FONT_HERSHEY_SIMPLEX,
        font_scale,
        (255, 255, 255),
        thickness,
        cv2.LINE_AA,
    )


class BitrateController:
    """Adapt the target bitrate to the link from send-backlog observations.

    Congestion (a frame skipped because the previous one is still unsent)
    lowers the target by ``decrease_factor`` at most every
    ``decrease_interval`` seconds. After ``recover_delay`` seconds without
    congestion the target rises by ``increase_factor`` at most every
    ``increase_interval`` seconds. The target stays within [minimum, maximum].
    """

    def __init__(
        self,
        *,
        maximum: int,
        minimum: int,
        now: float,
        decrease_factor: float = 0.75,
        increase_factor: float = 1.1,
        decrease_interval: float = 2.0,
        increase_interval: float = 2.0,
        recover_delay: float = 4.0,
    ) -> None:
        if not 0 < minimum <= maximum:
            raise ValueError("Bitrate limits must satisfy 0 < minimum <= maximum.")
        self.maximum = int(maximum)
        self.minimum = int(minimum)
        self.target = int(maximum)
        self.decrease_factor = decrease_factor
        self.increase_factor = increase_factor
        self.decrease_interval = decrease_interval
        self.increase_interval = increase_interval
        self.recover_delay = recover_delay
        self._last_change = now
        self._last_congestion = float("-inf")

    def update(self, *, congested: bool, now: float) -> int:
        """Record one observation and return the possibly changed target."""
        if congested:
            self._last_congestion = now
            if (
                now - self._last_change >= self.decrease_interval
                and self.target > self.minimum
            ):
                self.target = max(self.minimum, int(self.target * self.decrease_factor))
                self._last_change = now
        elif (
            now - self._last_congestion >= self.recover_delay
            and now - self._last_change >= self.increase_interval
            and self.target < self.maximum
        ):
            self.target = min(self.maximum, int(self.target * self.increase_factor))
            self._last_change = now
        return self.target


class TcpStreamServer:
    """Serve App control requests and stream H264 over a separate TCP connection.

    The control thread only records requests. Each OPEN_STREAM names a camera
    source and a render mode; the server answers with a window geometry for
    that camera or, for the immersive view, both head eyes side by side. Every
    video connection starts with an RTSI message that announces the encoded
    frame and lists the cameras the App can switch between.

    One stream thread, the caller of pump() and send_frame(), owns the encoder
    and the non-blocking video socket; it never holds the lock while it
    connects, encodes or sends. A frame is skipped before encoding while the
    previous one is still unsent, and sustained skips lower the bitrate
    through BitrateController instead of tearing the connection down. A
    connection that makes no progress for five seconds is reopened.
    """

    def __init__(
        self,
        *,
        control_host: str = "0.0.0.0",
        control_port: int = 13579,
        stream_name: str = DEFAULT_STREAM_NAME,
        video_config: dict | None = None,
        cameras: tuple[str, ...] = (),
        source_shape: Callable[[str], tuple[int, int] | None] | None = None,
        eye_source_shape: Callable[[], tuple[int, int] | None] | None = None,
    ) -> None:
        """Prepare control and encoder state without opening sockets.

        Args:
            control_host: Local address for the App control listener.
            control_port: Local control port.
            stream_name: Camera name accepted in App requests.
            video_config: Optional App stream settings (the ``tcp`` section).
            cameras: Camera sources the App can show, in display order;
                ``head`` stands for the head view of both eyes.
            source_shape: Callable returning the (height, width) of the frame a
                camera source shows, or None while unknown.
            eye_source_shape: Callable returning the (height, width) of one
                decoded head eye, or None while unknown.
        """
        self.control_host = control_host
        self.control_port = int(control_port)
        self.stream_name = stream_name
        self.video_config = dict(video_config) if video_config is not None else None
        self.settings = read_stream_settings(self.video_config)
        self.cameras = tuple(cameras)
        self._source_shape = source_shape or (lambda source: None)
        self._eye_source_shape = eye_source_shape or (lambda: None)
        self._lock = threading.RLock()
        self._stop_event = threading.Event()
        self._listener: socket.socket | None = None
        self._control_client: socket.socket | None = None
        self._control_thread: threading.Thread | None = None
        # Control state, guarded by the lock.
        self._request: StreamRequest | None = None
        self._geometry: StreamGeometry | None = None
        self._generation = 0
        self._keyframe_requested = False
        self._last_keyframe_request = float("-inf")
        # Stream state, owned by the stream thread.
        self._stream_socket: socket.socket | None = None
        self._codec = None
        self._pending = bytearray()
        self._active_generation: int | None = None
        self._next_connect_time = 0.0
        self._controller: BitrateController | None = None
        self._stream_started_at = 0.0
        self._last_pts = -1
        self._last_progress = 0.0
        self._frames_encoded = 0
        self._stats_started_at = 0.0
        self._stats_bytes = 0
        self._stats_encoded = 0
        self._stats_skipped = 0
        self._stats_encode_ms: list = []

    @property
    def stream_requested(self) -> bool:
        """Return whether an active App request selects a video destination."""
        with self._lock:
            return self._request is not None

    @property
    def stream_active(self) -> bool:
        """Return whether H264 is connected to the App's requested destination."""
        with self._lock:
            return self._request is not None and self._stream_socket is not None

    def snapshot(self) -> tuple[int, StreamRequest | None, StreamGeometry | None]:
        """Return the request generation, the active request and its geometry."""
        with self._lock:
            return self._generation, self._request, self._geometry

    def start(self) -> None:
        """Start the control listener unless it is already running."""
        if self._control_thread is not None and self._control_thread.is_alive():
            return
        self._stop_event.clear()
        self._control_thread = threading.Thread(
            target=self._serve_control,
            name="teleimager-app-stream-control",
            daemon=True,
        )
        self._control_thread.start()

    def stop(self) -> None:
        """Close sockets, clear the request, and wait briefly for the workers."""
        self._stop_event.set()
        with self._lock:
            listener = self._listener
            self._listener = None
            control_client = self._control_client
            self._control_client = None
            self._set_request_locked(None, None)
        self._reset_stream()
        for sock in (control_client, listener):
            if sock is not None:
                try:
                    sock.close()
                except OSError:
                    pass
        if self._control_thread is not None:
            self._control_thread.join(timeout=1.0)
        self._control_thread = None

    def pump(self) -> bool:
        """Advance the stream without a new frame: follow requests, connect, flush.

        Call from the stream thread whenever it is idle.

        Returns:
            True if the stream is connected and has no unsent bytes.
        """
        now = time.monotonic()
        state = self._step(now)
        self._log_stats(now)
        return (
            state is not None and self._stream_socket is not None and not self._pending
        )

    def send_frame(self, bgr_frame: np.ndarray, generation: int | None = None) -> bool:
        """Encode one BGR frame and queue length-prefixed H264 packets.

        The frame is skipped before encoding while the previous frame is still
        unsent or the socket is not writable; skips feed the bitrate controller.
        Encoding or connection failures keep the request and reconnect after
        one second.

        Args:
            bgr_frame: Frame composed for the active geometry.
            generation: Request generation the frame was composed for; a
                frame for an older request is dropped.

        Returns:
            True if the frame was encoded, False if it was skipped or failed.
        """
        now = time.monotonic()
        state = self._step(now)
        if state is None:
            return False
        current_generation, request, geometry, force_keyframe = state
        if generation is not None and generation != current_generation:
            return False
        if self._stream_socket is None:
            return False
        congested = bool(self._pending) or not self._writable()
        target = self._controller.update(congested=congested, now=now)
        if congested:
            self._stats_skipped += 1
            self._log_stats(now)
            return False
        try:
            if self._codec is None:
                self._codec = self._open_codec(geometry, target)
            elif self._codec.bit_rate != target:
                self._codec.bit_rate = target
            frame = self._video_frame(bgr_frame, geometry)
            frame.pts = self._next_pts(now)
            if force_keyframe or self._frames_encoded == 0:
                frame.pict_type = _intra_picture_type()
            started = time.perf_counter()
            packets = self._codec.encode(frame)
            self._stats_encode_ms.append((time.perf_counter() - started) * 1000.0)
            for packet in packets:
                payload = bytes(packet)
                if payload:
                    self._pending += len(payload).to_bytes(4, "big") + payload
            self._frames_encoded += 1
            self._stats_encoded += 1
            if force_keyframe:
                with self._lock:
                    if self._generation == current_generation:
                        self._keyframe_requested = False
            self._flush(now)
        except Exception as exc:
            logger_mp.warning("[App Stream] H264 stream interrupted: %s", exc)
            self._reset_stream()
            self._next_connect_time = now + 1.0
            return False
        self._log_stats(now)
        return True

    def _serve_control(self) -> None:
        """Accept and handle one control connection at a time until shutdown."""
        listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            listener.bind((self.control_host, self.control_port))
        except OSError as exc:
            listener.close()
            logger_mp.error(
                "[App Stream] Cannot listen on %s:%d: %s",
                self.control_host,
                self.control_port,
                exc,
            )
            return
        listener.listen(1)
        listener.settimeout(0.5)
        with self._lock:
            self._listener = listener
        logger_mp.info(
            "[App Stream] Listening for Robotree App on %s:%d.",
            self.control_host,
            self.control_port,
        )

        try:
            while not self._stop_event.is_set():
                try:
                    client, address = listener.accept()
                except TimeoutError:
                    continue
                except OSError:
                    break
                client.settimeout(0.5)
                with self._lock:
                    old_client = self._control_client
                    self._control_client = client
                if old_client is not None:
                    try:
                        old_client.close()
                    except OSError:
                        pass
                logger_mp.info(
                    "[App Stream] Robotree App connected from %s.", address[0]
                )
                self._handle_control_client(client, address[0])
        finally:
            with self._lock:
                if self._listener is listener:
                    self._listener = None
            try:
                listener.close()
            except OSError:
                pass

    def _handle_control_client(self, client: socket.socket, peer_host: str) -> None:
        """Process stream messages for one App connection.

        An empty destination host uses the control peer's IP. Disconnecting the
        active control client also clears its video request.
        """
        try:
            while not self._stop_event.is_set():
                message = _receive_control_message(client, self._stop_event)
                if message is None:
                    break
                command, payload = message
                if command == OPEN_STREAM:
                    self._accept_stream_request(
                        parse_stream_request(payload), peer_host
                    )
                elif command == REQUEST_KEYFRAME:
                    self._accept_keyframe_request(payload)
                elif command == CLOSE_CAMERA:
                    with self._lock:
                        self._set_request_locked(None, None)
                    logger_mp.info("[App Stream] Robotree App stopped the stream.")
                else:
                    logger_mp.warning(
                        "[App Stream] Ignoring unsupported command %r.",
                        command,
                    )
        except (ConnectionError, OSError, ValueError) as exc:
            if not self._stop_event.is_set():
                logger_mp.warning("[App Stream] Control connection closed: %s", exc)
        finally:
            with self._lock:
                active = self._control_client is client
                if active:
                    self._control_client = None
                    self._set_request_locked(None, None)
            try:
                client.close()
            except OSError:
                pass

    def _accept_stream_request(self, request: StreamRequest, peer_host: str) -> None:
        """Record a request with the geometry chosen for it."""
        if request.camera != self.stream_name:
            logger_mp.warning(
                "[App Stream] Ignoring unsupported stream %r.", request.camera
            )
            return
        if not request.host:
            request = replace(request, host=peer_host)
        if request.render_mode == "immersive" and HEAD_SOURCE not in self.cameras:
            logger_mp.warning(
                "[App Stream] This robot has no head camera; "
                "ignoring the immersive view."
            )
            return
        if request.render_mode == "window" and request.source not in self.cameras:
            # The App learns the camera list from the first stream, and a camera
            # can drop out across a restart, so either shows the first camera.
            if not self.cameras:
                logger_mp.warning(
                    "[App Stream] No camera is open; ignoring the request."
                )
                return
            if request.source:
                logger_mp.warning(
                    "[App Stream] Unknown camera source %r; showing %r of %s.",
                    request.source,
                    self.cameras[0],
                    list(self.cameras),
                )
            request = replace(request, source=self.cameras[0])
        geometry = select_stream_geometry(
            request,
            cameras=self.cameras,
            source_shape=self._source_shape,
            eye_source_shape=self._eye_source_shape,
            settings=self.settings,
        )
        if geometry is None:
            logger_mp.warning(
                "[App Stream] No common codec: App decodes %s, server encodes %s.",
                [codec for codec, _, _ in request.decoders],
                list(self.settings.codecs),
            )
            return
        with self._lock:
            self._set_request_locked(request, geometry)
        logger_mp.info(
            "[App Stream] Requested %s view #%d: %s %s %dx%d@%dfps "
            "up to %.1f Mbps to %s:%d.",
            request.render_mode,
            request.request_id,
            request.source,
            geometry.layout,
            geometry.width,
            geometry.height,
            geometry.fps,
            geometry.bitrate / 1e6,
            request.host,
            request.port,
        )

    def _accept_keyframe_request(self, payload: bytes) -> None:
        """Flag a keyframe for the matching request, rate-limited."""
        try:
            request_id = json.loads(payload.decode("utf-8")).get("request_id")
        except (UnicodeDecodeError, json.JSONDecodeError, AttributeError):
            raise ValueError(
                "REQUEST_KEYFRAME payload must be a JSON object."
            ) from None
        now = time.monotonic()
        with self._lock:
            request = self._request
            if request is None or request.request_id != request_id:
                return
            if now - self._last_keyframe_request < _KEYFRAME_MIN_INTERVAL:
                return
            self._last_keyframe_request = now
            self._keyframe_requested = True

    def _set_request_locked(
        self,
        request: StreamRequest | None,
        geometry: StreamGeometry | None,
    ) -> None:
        """Replace the request and start a new generation; lock required."""
        self._request = request
        self._geometry = geometry if request is not None else None
        self._generation += 1
        self._keyframe_requested = False

    def _step(self, now: float):
        """Follow the active request, connect if needed and flush pending bytes.

        Returns:
            (generation, request, geometry, keyframe flag), or None without a
            request.
        """
        with self._lock:
            generation = self._generation
            request = self._request
            geometry = self._geometry
            force_keyframe = self._keyframe_requested
        if generation != self._active_generation:
            self._reset_stream()
            self._active_generation = generation
        if request is None or geometry is None:
            return None
        if self._stream_socket is None and now >= self._next_connect_time:
            try:
                self._connect(request, geometry, now)
            except OSError as exc:
                self._next_connect_time = now + 1.0
                logger_mp.warning(
                    "[App Stream] Cannot connect to %s:%d: %s",
                    request.host,
                    request.port,
                    exc,
                )
        if self._stream_socket is not None:
            try:
                self._flush(now)
            except (ConnectionError, OSError) as exc:
                logger_mp.warning("[App Stream] H264 stream interrupted: %s", exc)
                self._reset_stream()
                self._next_connect_time = now + 1.0
        return generation, request, geometry, force_keyframe

    def _connect(
        self,
        request: StreamRequest,
        geometry: StreamGeometry,
        now: float,
    ) -> None:
        """Connect the video socket and queue the RTSI message."""
        sock = socket.create_connection((request.host, request.port), timeout=1.0)
        try:
            sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
            # Keep at most about one frame unsent in the kernel; leave the send
            # buffer to autotuning so throughput is not capped by its size.
            frame_bytes = max(16 * 1024, geometry.bitrate // 8 // max(1, geometry.fps))
            try:
                sock.setsockopt(socket.IPPROTO_TCP, _TCP_NOTSENT_LOWAT, frame_bytes)
            except OSError:
                pass
            sock.setblocking(False)
        except OSError:
            sock.close()
            raise
        self._stream_socket = sock
        self._pending = bytearray()
        info = geometry.stream_info(request.request_id)
        self._pending += len(info).to_bytes(4, "big") + info
        self._controller = BitrateController(
            maximum=geometry.bitrate,
            minimum=min(self.settings.min_bitrate, geometry.bitrate),
            now=now,
        )
        self._stream_started_at = now
        self._last_progress = now
        self._stats_started_at = now
        logger_mp.info(
            "[App Stream] H264 stream connected to %s:%d (%s %s %dx%d).",
            request.host,
            request.port,
            geometry.source,
            geometry.layout,
            geometry.width,
            geometry.height,
        )

    def _flush(self, now: float) -> None:
        """Send queued bytes until the socket would block.

        Raises:
            ConnectionError: No byte was sent for longer than the stall timeout.
            OSError: The connection failed.
        """
        sock = self._stream_socket
        while self._pending:
            try:
                sent = sock.send(self._pending)
            except BlockingIOError:
                break
            if sent <= 0:
                break
            del self._pending[:sent]
            self._stats_bytes += sent
            self._last_progress = now
        if not self._pending:
            self._last_progress = now
        elif now - self._last_progress > _STALL_TIMEOUT:
            raise ConnectionError(f"no send progress for {_STALL_TIMEOUT:.0f} s")

    def _writable(self) -> bool:
        """Return whether the kernel accepts more data without blocking."""
        try:
            _, writable, _ = select.select([], [self._stream_socket], [], 0)
        except (OSError, ValueError):
            return False
        return bool(writable)

    def _next_pts(self, now: float) -> int:
        """Return a strictly increasing millisecond timestamp for the encoder."""
        pts = max(self._last_pts + 1, int((now - self._stream_started_at) * 1000))
        self._last_pts = pts
        return pts

    def _open_codec(self, geometry: StreamGeometry, bitrate: int):
        """Create the libx264 encoder for geometry with rate control.

        maxrate is the geometry's budget and the VBV buffer holds about one
        frame, so no frame bursts above the link budget; with intra refresh
        there are no periodic IDR frames. Options the encoder does not use
        raise instead of being ignored.

        Raises:
            ValueError: An encoder option was not consumed.
        """
        import av

        video = self.video_config or {}
        gop_length = int(video.get("gop_length", 2 * geometry.fps))
        vbv_seconds = float(video.get("vbv_seconds", DEFAULT_VBV_SECONDS))
        codec = av.CodecContext.create("libx264", "w")
        codec.width = geometry.width
        codec.height = geometry.height
        codec.pix_fmt = video.get("pixel_format", "yuv420p")
        codec.time_base = Fraction(1, 1000)
        codec.framerate = Fraction(geometry.fps, 1)
        codec.bit_rate = int(bitrate)
        options = {
            "preset": video.get("preset", DEFAULT_PRESET),
            "tune": video.get("tune", "zerolatency"),
            "threads": str(video.get("threads", DEFAULT_THREADS)),
            "g": str(gop_length),
            "keyint_min": str(gop_length),
            "sc_threshold": "0",
            "forced-idr": "1",
            "maxrate": str(geometry.bitrate),
            "bufsize": str(max(1, int(geometry.bitrate * vbv_seconds))),
        }
        if video.get("intra_refresh", True):
            options["intra-refresh"] = "1"
        codec.options = options
        codec.open()
        unused = dict(codec.options)
        if unused:
            raise ValueError(f"libx264 ignored encoder options: {sorted(unused)!r}.")
        return codec

    @staticmethod
    def _video_frame(bgr_frame: np.ndarray, geometry: StreamGeometry):
        """Validate BGR input and convert it to YUV420P at the geometry size."""
        import av

        if not isinstance(bgr_frame, np.ndarray):
            raise TypeError("Camera stream frame must be a numpy array.")
        if bgr_frame.ndim != 3 or bgr_frame.shape[2] != 3:
            raise ValueError("Camera stream frame must have shape (height, width, 3).")
        frame = av.VideoFrame.from_ndarray(
            np.ascontiguousarray(bgr_frame),
            format="bgr24",
        )
        return frame.reformat(
            width=geometry.width, height=geometry.height, format="yuv420p"
        )

    def _reset_stream(self) -> None:
        """Close the video socket and encoder and drop unsent bytes."""
        sock = self._stream_socket
        self._stream_socket = None
        self._codec = None
        self._pending = bytearray()
        self._controller = None
        self._frames_encoded = 0
        self._last_pts = -1
        self._next_connect_time = 0.0
        if sock is not None:
            try:
                sock.close()
            except OSError:
                pass

    def _log_stats(self, now: float) -> None:
        """Log bitrate, unsent bytes, skips and encode time every few seconds."""
        if (
            self._stream_socket is None
            or now - self._stats_started_at < _STATS_INTERVAL
        ):
            return
        elapsed = now - self._stats_started_at
        encode_ms = sorted(self._stats_encode_ms)
        p95 = encode_ms[int(0.95 * (len(encode_ms) - 1))] if encode_ms else 0.0
        logger_mp.info(
            "[App Stream] target=%.1fMbps sent=%.1fMbps unsent=%dB "
            "encoded=%d skipped=%d encode_p95=%.1fms",
            (self._controller.target if self._controller else 0) / 1e6,
            self._stats_bytes * 8 / elapsed / 1e6,
            len(self._pending),
            self._stats_encoded,
            self._stats_skipped,
            p95,
        )
        self._stats_started_at = now
        self._stats_bytes = 0
        self._stats_encoded = 0
        self._stats_skipped = 0
        self._stats_encode_ms = []


def _intra_picture_type():
    """Return PyAV's intra picture type used to force an IDR frame."""
    import av

    return av.video.frame.PictureType.I


def _receive_control_message(
    sock: socket.socket,
    stop_event: threading.Event,
) -> tuple[str, bytes] | None:
    """Read one framed App command, or return None if reception ends.

    The outer packet length is big-endian; inner command and payload lengths
    are little-endian. Invalid lengths and truncated packet bodies raise.
    """
    packet_size_bytes = _receive_exact(sock, 4, stop_event)
    if packet_size_bytes is None:
        return None
    packet_size = struct.unpack(">i", packet_size_bytes)[0]
    if not 8 <= packet_size <= _MAX_CONTROL_PACKET_BYTES:
        raise ValueError(f"Invalid control packet length: {packet_size}.")
    packet = _receive_exact(sock, packet_size, stop_event)
    if packet is None:
        raise ConnectionError("Control packet was truncated.")

    command_size = struct.unpack_from("<i", packet)[0]
    if not 0 <= command_size <= _MAX_COMMAND_BYTES:
        raise ValueError(f"Invalid control command length: {command_size}.")
    command_end = 4 + command_size
    payload_size_end = command_end + 4
    if payload_size_end > len(packet):
        raise ConnectionError("Control command was truncated.")
    command_bytes = packet[4:command_end]

    payload_size = struct.unpack_from("<i", packet, command_end)[0]
    if not 0 <= payload_size <= _MAX_PAYLOAD_BYTES:
        raise ValueError(f"Invalid control payload length: {payload_size}.")
    payload = packet[payload_size_end:]
    if len(payload) != payload_size:
        raise ConnectionError("Control payload was truncated.")
    return command_bytes.decode("utf-8"), payload


def _receive_exact(
    sock: socket.socket,
    size: int,
    stop_event: threading.Event,
) -> bytes | None:
    """Read exactly size bytes across timeouts, or return None on EOF or shutdown."""
    data = bytearray()
    while len(data) < size and not stop_event.is_set():
        try:
            chunk = sock.recv(size - len(data))
        except TimeoutError:
            continue
        if not chunk:
            return None
        data.extend(chunk)
    if len(data) != size:
        return None
    return bytes(data)
