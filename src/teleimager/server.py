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

"""Capture camera frames and publish ZMQ, WebRTC, and App TCP streams."""

from pathlib import Path
import argparse
import functools
import os
import platform
import signal
import sys
import threading
import time

import logging_mp
import numpy as np

from . import __version__
from .camera.camera import BaseCamera
from .camera_finder import CameraFinder
from .camera.gstreamer import GStreamerCamera
from .camera.isaacsim import IsaacSimCamera
from .camera.realsense import RealSenseCamera
from .camera.rtp import RtpCamera
from .camera.uvc import UVCCamera
from .camera.v4l2 import V4L2Camera
from .config import read_server_config
from .host import (
    reload_uvcvideo_module,
    set_performance_mode,
    setup_permissions,
    setup_service,
)
from .rectification import DEFAULT_EYE_FOV, Rectifier
from .transport import webrtc
from .transport.tcp_stream import (
    DEFAULT_STREAM_NAME,
    HEAD_SOURCE,
    LAYOUT_STEREO,
    TcpStreamServer,
)
from .transport.webrtc import WebRTC_PublisherManager
from .transport.zmq_publisher import ZMQ_PublisherManager
from .transport.zmq_request import ZMQ_Responder

logger_mp = logging_mp.getLogger(__name__)
logger_mp.setLevel(logging_mp.INFO)


CONFIG_DIR = webrtc.CONFIG_DIR
CERT_PEM_PATH = webrtc.CERT_PEM_PATH
KEY_PEM_PATH = webrtc.KEY_PEM_PATH
# Publishers wait this long for a new frame before warning once about a stall.
PUBLISH_TIMEOUT = 0.5  # s
# Longest wait for the first decoded frame of the cameras a new App view
# starts decoding; a capture at 15 fps or faster arrives well within it.
FIRST_DECODE_TIMEOUT = 0.2  # s
# Camera keys renamed in TeleImager 2.1.0, as (old, new).
RENAMED_CAMERA_KEYS = (
    ("type", "driver_type"),
    ("enable_zmq", "enable_color_zmq"),
    ("zmq_port", "color_zmq_port"),
    ("enable_depth", "enable_depth_zmq"),
)
# Head roles of the App stream and the calibration views each one shows; a
# binocular head_stereo frame shows both eyes.
HEAD_ROLES = ("head_stereo", "head_mono", "head_left", "head_right")
HEAD_ROLE_EYES = {
    "head_left": ("left",),
    "head_right": ("right",),
    "head_mono": ("mono",),
}
DEFAULT_HEAD_TOPICS = {
    "head_stereo": "head_stereo_camera",
    "head_mono": "head_mono_camera",
    "head_left": "head_left_mono_camera",
    "head_right": "head_right_mono_camera",
}


def read_head_topics(app_stream_config, cameras):
    """Return the head role-to-topic mapping of the App stream.

    A robot has one head source: a side-by-side stereo topic, a mono topic, or
    a pair of independent eye topics. The role names the eye a topic shows for
    the immersive view.

    Raises:
        TypeError: head_topics is not a mapping.
        ValueError: A role is unknown, a topic is empty or repeated, or more
            than one head source is configured.
    """
    roles = app_stream_config.get("head_topics", DEFAULT_HEAD_TOPICS)
    if not isinstance(roles, dict) or not roles:
        raise TypeError("head_topics must contain a head-role mapping.")
    if set(roles) - set(HEAD_ROLES):
        raise ValueError("head_topics contains an unknown head role.")
    if any(not isinstance(topic, str) or not topic for topic in roles.values()):
        raise ValueError("head_topics must map roles to non-empty topic names.")
    if len(set(roles.values())) != len(roles):
        raise ValueError("head_topics must use a distinct topic for each role.")
    single_heads = sum(
        roles.get(role) in cameras for role in ("head_mono", "head_stereo")
    )
    independent_eyes = any(
        roles.get(role) in cameras for role in ("head_left", "head_right")
    )
    if single_heads > 1 or (single_heads and independent_eyes):
        raise ValueError(
            "head_topics must select one head source: mono, stereo, or independent eyes."
        )
    return {role: roles[role] for role in HEAD_ROLES if role in roles}


def load_server_config(cli_path=None, *, streaming_config=None):
    """Load the explicit path or TELEIMAGER_CONFIG server selection.

    Raises:
        ValueError: Neither a path nor the environment variable is supplied.
        SystemExit: Reading or resolving the selected configuration fails.
    """
    reference = cli_path or os.environ.get("TELEIMAGER_CONFIG")
    if not reference:
        raise ValueError(
            "Select a server configuration with --config or TELEIMAGER_CONFIG."
        )
    path = Path(reference).expanduser().resolve()
    try:
        config = read_server_config(path, streaming_config=streaming_config)
        logger_mp.info(f"[Teleimager] Loaded server config from {path}")
        return config
    except Exception as e:
        logger_mp.error(
            f"[Teleimager] Failed to load configuration file at {path}: {e}"
        )
        sys.exit(1)


class TeleImageServer:
    """Own camera capture workers and the configured streaming outputs.

    Construction opens active camera backends and the configuration responder.
    start() launches capture and output workers; stop() requests shutdown, and
    wait_until_stopped() waits for that request and performs cleanup. The App
    offers every camera of the robot, each eye of a stereo head as a camera of
    its own, and the immersive view shows both eyes. A head camera whose
    settings set ``rectify_immersive: true`` and carry a ``calibration`` (see
    ``teleimager.rectification``) shows the immersive view rectified, eye_fov
    degrees across; the others show it as captured.
    """

    def __init__(self, server_config, enable_isaacsim=False):
        """Initialize cameras, output managers, and optional App streaming.

        Args:
            server_config: Resolved native camera and streaming settings.
            enable_isaacsim: Use shared-memory cameras for every active topic.

        Raises:
            TypeError: A head camera's rectify_immersive is not a boolean.
            ValueError: A camera uses a renamed key, enables depth without
                driver_type realsense, or rectifies with a calibration that
                does not fit its head role.
        """
        for cam_topic, server_cfg in server_config["camera"].items():
            # Renamed keys fail loudly instead of being ignored.
            for old, new in RENAMED_CAMERA_KEYS:
                if old in server_cfg:
                    raise ValueError(
                        f"[Teleimager] {cam_topic}: config key '{old}' was renamed to '{new}'"
                    )
            if (
                server_cfg.get("enable_depth_zmq", False)
                and server_cfg.get("driver_type", "uvc").lower() != "realsense"
            ):
                raise ValueError(
                    f"[Teleimager] {cam_topic}: enable_depth_zmq is only supported for realsense cameras"
                )

        webrtc.CERT_PEM_PATH = CERT_PEM_PATH
        webrtc.KEY_PEM_PATH = KEY_PEM_PATH
        webrtc._apply_webrtc_config(server_config)
        self._server_config = server_config
        self._enable_isaacsim = enable_isaacsim
        self._stop_event = threading.Event()
        self._cameras: dict[str, BaseCamera] = {}

        self._app_stream_config = (server_config or {}).get("app_stream", {})
        self._app_stream = None
        self._app_stream_topics = ()
        self._head_topics_by_role = {}
        self._camera_frame_times = {}
        cameras = server_config["camera"]
        if self._app_stream_config.get("enabled", False):
            self._head_topics_by_role = read_head_topics(
                self._app_stream_config, cameras
            )
            # The App offers every camera of the robot, so every one opens.
            self._app_stream_topics = tuple(cameras)
        self._rectifiers = self._build_rectifiers()

        if not self._enable_isaacsim and any(
            cfg.get("driver_type", "uvc").lower() in ("uvc", "v4l2", "realsense")
            for cfg in self._server_config["camera"].values()
        ):
            reload_uvcvideo_module()

        self._responder = ZMQ_Responder(self._server_config)
        self._zmq_publisher_manager = ZMQ_PublisherManager.get_instance()
        self._webrtc_publisher_manager = WebRTC_PublisherManager.get_instance()
        self._publisher_threads = []  # Retain workers for bounded cleanup joins.

        try:
            # Open only cameras needed by an enabled output.
            for cam_topic, server_cfg in self._server_config["camera"].items():
                if (
                    not server_cfg.get("enable_color_zmq", False)
                    and not server_cfg.get("enable_depth_zmq", False)
                    and not server_cfg.get("enable_webrtc", False)
                    and cam_topic not in self._app_stream_topics
                ):
                    continue

                driver_type = server_cfg.get("driver_type", "uvc").lower()
                if self._enable_isaacsim and driver_type != "isaacsim":
                    driver_type = "isaacsim"

                try:
                    if driver_type == "v4l2":
                        self._cameras[cam_topic] = V4L2Camera.from_config(
                            cam_topic, server_cfg
                        )
                    elif driver_type == "realsense":
                        rs = RealSenseCamera.get_realsense_module()
                        logger_mp.info(
                            f"[Teleimager] RealSense SDK {rs.__version__} ({rs.__file__})"
                        )
                        self._cameras[cam_topic] = RealSenseCamera.from_config(
                            cam_topic, server_cfg
                        )
                    elif driver_type == "uvc":
                        self._cameras[cam_topic] = UVCCamera.from_config(
                            cam_topic, server_cfg
                        )
                    elif driver_type == "gstreamer":
                        self._cameras[cam_topic] = GStreamerCamera.from_config(
                            cam_topic, server_cfg
                        )
                    elif driver_type == "rtp":
                        self._cameras[cam_topic] = RtpCamera.from_config(
                            cam_topic, server_cfg
                        )
                    elif driver_type == "isaacsim":
                        self._cameras[cam_topic] = IsaacSimCamera.from_config(
                            cam_topic, server_cfg
                        )
                    else:
                        logger_mp.error(
                            f"[Teleimager] Unknown driver_type {driver_type} for {cam_topic}, skipping..."
                        )
                        continue
                except Exception as exc:
                    # One camera out of order does not stop the others: it stays
                    # out, every output skips it, and the health check names it.
                    self._cameras[cam_topic] = None
                    logger_mp.error(
                        f"[Image Server] {cam_topic} unavailable: {exc}; the other cameras keep running."
                    )

            for camera_topic in self._app_stream_topics:
                if self._cameras.get(camera_topic) is None:
                    logger_mp.warning(
                        "[App Stream] %s unavailable; the App leaves it out.",
                        camera_topic,
                    )
            for camera_topic, rectifier in self._rectifiers.items():
                if self._cameras.get(camera_topic) is not None:
                    self._cameras[camera_topic].set_rectifier(rectifier)
            if self._app_stream_config.get("enabled", False):
                sources = self._app_stream_sources()
                logger_mp.info("[App Stream] Cameras: %s.", list(sources))
                self._app_stream = TcpStreamServer(
                    control_host=self._app_stream_config.get("control_host", "0.0.0.0"),
                    control_port=self._app_stream_config.get("control_port", 13579),
                    video_config=self._app_stream_config,
                    stream_name=self._app_stream_config.get(
                        "stream_name", DEFAULT_STREAM_NAME
                    ),
                    cameras=sources,
                    source_shape=self._source_shape,
                    eye_source_shape=self._eye_source_shape,
                )
        except Exception:
            logger_mp.error("[Teleimager] Initialization failed", exc_info=True)
            self._clean_up()
            raise

        logger_mp.info("[Teleimager] has started, waiting for client connections...")

    def _update_frames(self, cam_topic: str, camera: BaseCamera):
        """Refresh one camera's buffers until capture stops or fails.

        Pace shared-memory sources explicitly; hardware backends block on capture.
        RTP timeouts retry, while an unavailable camera leaves the other streams
        running with a placeholder in the App view.
        """
        try:
            interval = (
                1.0 / camera.get_fps() if camera._capture_requires_pacing else 0.0
            )
            next_frame_time = time.monotonic()
            while not self._stop_event.is_set():
                try:
                    camera._update_frame()
                    self._camera_frame_times[cam_topic] = time.monotonic()
                except Exception as e:
                    logger_mp.error(
                        f"[Image Server] Error updating frame for {cam_topic} camera: {e}"
                    )
                    self._camera_frame_times.pop(cam_topic, None)
                    if isinstance(camera, RtpCamera) and isinstance(e, TimeoutError):
                        continue
                    # This camera stops here; the others keep serving.
                    logger_mp.error(
                        f"[Image Server] {cam_topic} stopped; the other cameras keep running."
                    )
                    break
                if not interval:
                    continue
                next_frame_time += interval
                sleep_time = next_frame_time - time.monotonic()
                if sleep_time > 0:
                    self._stop_event.wait(sleep_time)
                else:
                    next_frame_time = time.monotonic()
        except Exception as e:
            logger_mp.error(
                f"[Image Server] Failed to update frames for {cam_topic} camera: {e}"
            )
            logger_mp.error(
                f"[Image Server] {cam_topic} stopped; the other cameras keep running."
            )

    def _color_zmq_pub(self, cam_topic: str, camera: BaseCamera):
        """Publish each new color JPEG frame over ZMQ as it arrives, until shutdown.

        A stopped camera writes no new frame, so nothing stale is sent; a stall
        is logged once until frames return. A failure ends this output only.
        """
        try:
            no_frame_warned = False
            while not self._stop_event.is_set():
                jpeg_bytes = camera.get_color_jpeg_bytes(timeout=PUBLISH_TIMEOUT)
                if jpeg_bytes is None:
                    # Shutdown stops capture first; that is not a stall.
                    if not no_frame_warned and not self._stop_event.is_set():
                        logger_mp.warning(
                            f"[Image Server] {cam_topic} produced no new frame for {PUBLISH_TIMEOUT}s."
                        )
                        no_frame_warned = True
                    continue
                no_frame_warned = False
                self._zmq_publisher_manager.publish(
                    jpeg_bytes, camera.get_color_zmq_port()
                )
        except Exception as e:
            logger_mp.error(
                f"[Image Server] Failed to publish zmq frame from {cam_topic} camera: {e}"
            )

    def _depth_zmq_pub(self, cam_topic: str, camera: BaseCamera):
        """Publish each new depth packet over ZMQ as it arrives, until shutdown.

        A stall is logged once until depth returns. A failure ends this output only.
        """
        try:
            no_frame_warned = False
            while not self._stop_event.is_set():
                depth_bytes = camera.get_depth_zmq_message(timeout=PUBLISH_TIMEOUT)
                if depth_bytes is None:
                    if not no_frame_warned and not self._stop_event.is_set():
                        logger_mp.warning(
                            f"[Image Server] {cam_topic} produced no new depth frame for {PUBLISH_TIMEOUT}s."
                        )
                        no_frame_warned = True
                    continue
                no_frame_warned = False
                self._zmq_publisher_manager.publish(
                    depth_bytes, camera.get_depth_zmq_port()
                )
        except Exception as e:
            logger_mp.error(
                f"[Image Server] Failed to publish depth frame from {cam_topic} camera: {e}"
            )

    def _webrtc_pub(self, cam_topic: str, camera: BaseCamera):
        """Submit each new WebRTC video frame as it arrives while a client is connected.

        The camera converts frames for WebRTC only while the publisher's
        connected event is set. A stall is logged once until frames return.
        A failure ends this output only.
        """
        try:
            webrtc_codec = camera.get_webrtc_codec()
            connected = self._webrtc_publisher_manager.connected_event(
                camera.get_webrtc_port(), codec_pref=webrtc_codec
            )
            camera.set_webrtc_connected(connected)
            no_frame_warned = False
            while not self._stop_event.is_set():
                if not connected.is_set():
                    connected.wait(0.1)
                    continue
                frame = camera.get_color_webrtc_frame(timeout=PUBLISH_TIMEOUT)
                if frame is not None:
                    no_frame_warned = False
                    self._webrtc_publisher_manager.publish(
                        frame, camera.get_webrtc_port(), codec_pref=webrtc_codec
                    )
                elif (
                    connected.is_set()
                    and not no_frame_warned
                    and not self._stop_event.is_set()
                ):
                    logger_mp.warning(
                        f"[Image Server] {cam_topic} produced no new frame for {PUBLISH_TIMEOUT}s."
                    )
                    no_frame_warned = True
        except Exception as e:
            logger_mp.error(
                f"[Image Server] Failed to publish rtc frame from {cam_topic} camera: {e}"
            )

    def _app_stream_pub(self):
        """Compose and send App frames for the active request.

        The immersive view, and the window view of a mono head, is composed
        only when every live head camera (one with a capture in the last 0.5 s)
        has a newer capture, so both eyes always show the same instant. Pairing
        a new eye with the other's previous capture shows the eyes different
        moments, which distorts depth in motion and is harder on the viewer
        than a repeated frame; such a partial frame goes out only when an eye
        has lagged for 2.5 frame periods, and without new captures a
        placeholder goes out twice a second. Any other camera, one eye of a
        stereo head included, is sent at the stream frame rate and keeps its
        last frame while it stalls. Immersive frames use the head cameras'
        display buffers, window frames their BGR buffers. BGR decoding follows
        the request: only the cameras it shows decode, none while no request
        is active.
        """
        from .transport.tcp_stream import compose_stream_frame

        stream = self._app_stream
        active_generation = None
        decode_topics = set()
        last_head_times = {}
        first_new_at = None
        last_frame = None
        last_sent_at = float("-inf")
        next_timer_frame = 0.0
        paired = partial = 0
        next_pair_log = time.monotonic() + 5.0

        while not self._stop_event.is_set():
            generation, request, geometry = stream.snapshot()
            if request is None or geometry is None:
                if active_generation is not None:
                    self._set_display_shapes(None)
                    self._set_app_stream_decode(decode_topics, set())
                    decode_topics = set()
                    active_generation = None
                self._stop_event.wait(0.05)
                continue
            if generation != active_generation:
                active_generation = generation
                self._set_display_shapes(geometry)
                wanted_topics = self._app_stream_decode_topics(geometry)
                self._set_app_stream_decode(decode_topics, wanted_topics)
                decode_topics = wanted_topics
                last_head_times = {}
                first_new_at = None
                last_frame = None
                next_timer_frame = 0.0
            stream.pump()

            now = time.monotonic()
            if now >= next_pair_log:
                if paired or partial:
                    logger_mp.info(
                        "[App Stream] head frames paired=%d partial=%d in 5s",
                        paired,
                        partial,
                    )
                paired = partial = 0
                next_pair_log = now + 5.0
            if geometry.source == HEAD_SOURCE:
                head_topics = self._head_topics()
                times = {
                    topic: self._camera_frame_times.get(topic) for topic in head_topics
                }
                live = [
                    topic
                    for topic, captured_at in times.items()
                    if captured_at is not None and now - captured_at < 0.5
                ]
                newer = [
                    topic
                    for topic in live
                    if times[topic] > last_head_times.get(topic, float("-inf"))
                ]
                if not newer and now - last_sent_at < 0.5:
                    self._stop_event.wait(0.002)
                    continue
                if newer and len(newer) < len(live):
                    if first_new_at is None:
                        first_new_at = now
                    if now - first_new_at < 2.5 / geometry.fps:
                        self._stop_event.wait(0.002)
                        continue
                if newer:
                    if len(newer) == len(live):
                        paired += 1
                    else:
                        partial += 1
                first_new_at = None
                for topic in newer:
                    last_head_times[topic] = times[topic]
            else:
                if now < next_timer_frame:
                    self._stop_event.wait(0.002)
                    continue
                next_timer_frame = now + 1.0 / geometry.fps

            try:
                if geometry.layout == LAYOUT_STEREO:
                    output = compose_stream_frame(self._head_eye_frames(), geometry)
                else:
                    frame = self._source_frame(geometry.source)
                    if frame is not None:
                        last_frame = frame
                    output = last_frame
                    if output is None:
                        self._stop_event.wait(0.01)
                        continue
                stream.send_frame(output, generation=generation)
                last_sent_at = now
            except Exception as exc:
                logger_mp.warning("[App Stream] Failed to publish frame: %s", exc)
                self._stop_event.wait(0.1)

    def _app_stream_decode_topics(self, geometry):
        """Return the topics an App view decodes BGR for.

        A window decodes the camera it shows, a stereo view every head topic.
        """
        if geometry.layout == LAYOUT_STEREO:
            return set(self._head_topics())
        topic, _ = self._head_sources().get(geometry.source, (geometry.source, None))
        return {topic}

    def _set_app_stream_decode(self, current_topics, wanted_topics):
        """Decode BGR for the wanted topics, stop it for the others, and wait for the new ones' first frames.

        Only the difference is touched, so a camera keeps decoding from one
        view to the next. A camera that starts decoding has no frame until
        its next capture; waiting for it keeps a new view from opening on a
        placeholder.
        """
        for topic in current_topics - wanted_topics:
            camera = self._cameras.get(topic)
            if camera is not None:
                camera.disable_bgr_output()
        started = []
        for topic in wanted_topics - current_topics:
            camera = self._cameras.get(topic)
            if camera is not None:
                camera.enable_bgr_output()
                started.append(camera)
        deadline = time.monotonic() + FIRST_DECODE_TIMEOUT
        for camera in started:
            camera.wait_bgr_frame(timeout=max(0.0, deadline - time.monotonic()))

    def _build_rectifiers(self):
        """Return the ``Rectifier`` of each head topic that rectifies, logging why the others do not.

        A head topic rectifies when its settings set rectify_immersive: true,
        which a source that already delivers rectified eyes leaves out, and
        carry a calibration.
        """
        fov = self._app_stream_config.get("eye_fov", DEFAULT_EYE_FOV)
        cameras = self._server_config["camera"]
        rectifiers = {}
        for role, topic in self._head_topics_by_role.items():
            if topic not in cameras:
                continue
            rectify = cameras[topic].get("rectify_immersive", False)
            if type(rectify) is not bool:
                raise TypeError(
                    f"[Teleimager] {topic}: rectify_immersive must be a boolean, got {rectify!r}."
                )
            calibration = cameras[topic].get("calibration")
            if not rectify:
                if calibration is not None:
                    logger_mp.info(
                        "[App Stream] %s: rectify_immersive is off; the immersive view shows it as captured.",
                        topic,
                    )
                continue
            if calibration is None:
                logger_mp.info(
                    "[App Stream] %s has no calibration; the immersive view shows it unrectified.",
                    topic,
                )
                continue
            eyes = HEAD_ROLE_EYES.get(
                role,
                ("left", "right")
                if cameras[topic].get("binocular", False)
                else ("mono",),
            )
            rectifiers[topic] = Rectifier.from_calibration(
                calibration, eyes=eyes, fov=fov, label=topic
            )
            logger_mp.info(
                "[App Stream] %s: immersive view rectified from its calibration (%s, %g degrees across).",
                topic,
                " and ".join(eyes),
                fov,
            )
        return rectifiers

    def _app_stream_sources(self):
        """Return the camera sources the App can show, in display order.

        Every camera of the robot is one source, except the head: each eye of
        a stereo head is a source of its own, and the head's sources are
        listed where its first topic is.
        """
        head_sources = self._head_sources()
        head_topics = {topic for topic, _ in head_sources.values()}
        sources = []
        for topic in self._server_config["camera"]:
            if self._cameras.get(topic) is None:
                continue
            if topic not in head_topics:
                sources.append(topic)
                continue
            for source in head_sources:
                if source not in sources:
                    sources.append(source)
        return tuple(sources)

    def _head_sources(self):
        """Return each opened head source as (topic, half of its frame or None).

        A binocular stereo topic is ``head_left`` and ``head_right``, its
        ``"left"`` and ``"right"`` halves; an independent eye topic is the
        source of its eye, and a mono head is ``head``, each as its whole frame.
        """
        cameras = self._server_config["camera"]
        sources = {}
        for role, topic in self._head_topics_by_role.items():
            if self._cameras.get(topic) is None:
                continue
            if role in ("head_left", "head_right"):
                sources[role] = (topic, None)
            elif role == "head_stereo" and cameras[topic].get("binocular", False):
                sources["head_left"] = (topic, "left")
                sources["head_right"] = (topic, "right")
            else:
                sources[HEAD_SOURCE] = (topic, None)
        return sources

    def _head_topics(self):
        """Return the opened camera topics that feed head roles."""
        return tuple(
            topic
            for topic in self._head_topics_by_role.values()
            if self._cameras.get(topic) is not None
        )

    def _source_shape(self, source):
        """Return the (height, width) of the frame one camera source shows."""
        # Any source but the head's is a topic shown whole.
        topic, half = self._head_sources().get(source, (source, None))
        camera = self._cameras.get(topic)
        shape = camera.get_source_shape() if camera is not None else None
        if shape is None or half is None:
            return shape
        return (shape[0], shape[1] // 2)

    def _source_frame(self, source):
        """Return the BGR frame one camera source shows, or None."""
        topic, half = self._head_sources().get(source, (source, None))
        camera = self._cameras.get(topic)
        frame = camera.get_bgr_frame() if camera is not None else None
        if frame is None or half is None:
            return frame
        left, right = np.hsplit(frame, 2)
        return left if half == "left" else right

    def _eye_source_shape(self):
        """Return the (height, width) of one head eye as captured, or None."""
        roles = self._head_topics_by_role
        for role in ("head_left", "head_right", "head_stereo", "head_mono"):
            camera = self._cameras.get(roles.get(role))
            if camera is None:
                continue
            shape = camera.get_source_shape()
            if shape is None:
                continue
            if role == "head_stereo" and self._server_config["camera"][roles[role]].get(
                "binocular", False
            ):
                return (shape[0], shape[1] // 2)
            return shape
        return None

    def _set_display_shapes(self, geometry):
        """Select display shapes for head cameras of an immersive view, else stop them."""
        # A window view of one eye names its rect head_left or head_right too,
        # but shows the eye as captured; only the immersive view sizes the eyes.
        stereo = geometry is not None and geometry.layout == LAYOUT_STEREO
        eye = geometry.rect("head_left") if stereo else None
        for role, topic in self._head_topics_by_role.items():
            camera = self._cameras.get(topic)
            if camera is None:
                continue
            shape = None
            if eye is not None:
                _, _, eye_width, eye_height = eye
                binocular = self._server_config["camera"][topic].get("binocular", False)
                shape = (
                    eye_height,
                    2 * eye_width if role == "head_stereo" and binocular else eye_width,
                )
            camera.set_display_shape(shape)

    def _head_eye_frames(self):
        """Return fresh rectified eye frames by head role, or None when stale."""
        now = time.monotonic()
        cameras = self._server_config["camera"]
        frames_by_role = {}
        for role in HEAD_ROLES:
            topic = self._head_topics_by_role.get(role)
            camera = self._cameras.get(topic)
            frame = None
            if (
                camera is not None
                and now - self._camera_frame_times.get(topic, float("-inf")) < 2.0
            ):
                frame = camera.get_display_frame()
            frames_by_role[role] = frame
        for role in ("head_mono", "head_stereo"):
            head_topic = self._head_topics_by_role.get(role)
            if head_topic not in cameras:
                continue
            head = frames_by_role.get(role)
            if head is not None and cameras[head_topic].get("binocular", False):
                frames_by_role["head_left"], frames_by_role["head_right"] = np.hsplit(
                    head, 2
                )
            else:
                frames_by_role["head_left"] = frames_by_role["head_right"] = head
        return frames_by_role

    def _clean_up(self):
        """Stop outputs, join workers briefly, and release camera resources."""
        if self._app_stream is not None:
            self._app_stream.stop()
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
                    logger_mp.error(
                        f"[Image Server] Error releasing camera {cam._cam_topic}: {e}"
                    )
        logger_mp.info("[Image Server] Clean up completed. Server stopped.")

    # Public API.
    def start(self):
        """Launch capture workers, check readiness, and start enabled outputs.

        RTP sources and App-stream cameras do not block startup waiting for
        readiness. Other readiness failures request shutdown and clean up.
        """
        for camera_topic, camera in self._cameras.items():
            if camera is None:
                continue
            t = threading.Thread(
                target=self._update_frames, args=(camera_topic, camera), daemon=True
            )
            t.start()
            self._publisher_threads.append(t)
        if self._enable_isaacsim:
            time.sleep(2.0)  # Allow the simulator to populate shared memory.

        for camera_topic, camera in self._cameras.items():
            if camera is None or isinstance(camera, RtpCamera):
                continue
            # Allow a longer readiness window when forcing simulator backends.
            if self._enable_isaacsim:
                timeout = 15.0
            else:
                timeout = 5.0
            ready = camera.wait_until_ready(timeout=timeout)
            if not ready:
                # A camera that never gives a first frame stays out like one
                # that failed to open; the others keep serving.
                logger_mp.error(
                    f"[Image Server] {camera_topic} ready timeout after {timeout}s; the other cameras keep running."
                )
                continue
            logger_mp.info(f"[Image Server] {camera_topic} is ready.")

        if self._app_stream is not None:
            self._app_stream.start()
            t = threading.Thread(target=self._app_stream_pub, daemon=True)
            t.start()
            self._publisher_threads.append(t)

        for camera_topic, camera in self._cameras.items():
            if camera is None:
                continue
            if camera.enable_webrtc():
                t = threading.Thread(
                    target=self._webrtc_pub, args=(camera_topic, camera), daemon=True
                )
                t.start()
                self._publisher_threads.append(t)

            if camera.enable_color_zmq():
                t = threading.Thread(
                    target=self._color_zmq_pub, args=(camera_topic, camera), daemon=True
                )
                t.start()
                self._publisher_threads.append(t)

            if camera.enable_depth_zmq():
                t = threading.Thread(
                    target=self._depth_zmq_pub, args=(camera_topic, camera), daemon=True
                )
                t.start()
                self._publisher_threads.append(t)

    def wait_until_stopped(self):
        """Wait for a shutdown request, then release server resources."""
        self._stop_event.wait()
        self._clean_up()

    def stop(self):
        """Request shutdown without waiting for workers or performing cleanup."""
        self._stop_event.set()


def signal_handler(server, signum, frame):
    """Request server shutdown when a registered process signal arrives."""
    logger_mp.info(
        f"[Teleimager] Received signal {signum}, initiating graceful shutdown..."
    )
    server.stop()


def run_isaacsim_server(config_path=None, *, streaming_config=None):
    """Load settings and return a started server using shared-memory cameras."""
    server_config = load_server_config(config_path, streaming_config=streaming_config)
    server = TeleImageServer(server_config, enable_isaacsim=True)
    server.start()
    return server


def main():
    """Run camera discovery, host setup, or streaming from command-line options."""
    logger_mp.info(
        f"[Teleimager] TeleImager v{__version__} on {platform.system()} {platform.machine()}"
    )

    # ANSI colors for --help, only when stdout is a real terminal (skipped when piped/redirected).
    _tty = sys.stdout.isatty()
    C = lambda s, code: f"\033[{code}m{s}\033[0m" if _tty else s
    head = lambda s: C(s, "1;36")  # bold cyan  — section / step titles
    cmd = lambda s: C(s, "1;32")  # bold green — runnable commands
    flag = lambda s: C(s, "33")  # yellow     — flags / params
    dim = lambda s: C(s, "2")  # dim        — notes / hints
    url = lambda s: C(s, "4;34")  # underline blue — links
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
        f"  {head('Step 2')} — Create a server YAML from the Camera Finder Report.\n"
        "    Select it explicitly with --config <path> or $TELEIMAGER_CONFIG.\n"
        "\n"
        f"  {head('Step 3')} — Start the server:\n"
        f"      {cmd('teleimager-server')} {flag('--config <server.yaml>')}\n"
        "\n"
        f"  {head('Step 4')} — Receive the streams:\n"
        f"      {flag('ZMQ')}    : {cmd('teleimager-client --host <server_ip>')}\n"
        f"      {flag('WebRTC')} : open {url('https://<server_ip>:<webrtc_port>')} in a browser\n"
        "\n"
        f"  {head('Step 5')} — Optional: run it as a service, so it comes up on every boot:\n"
        f"      {setup_cmd} {flag('--config <server.yaml>')}"
    )
    parser = argparse.ArgumentParser(
        description="TeleImager: Unitree multi-camera image streaming service.",
        epilog=guide,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument(
        "--setup-permissions",
        action="store_true",
        help="Grant camera access to non-root users (run once with sudo), then exit. Installs a udev rule, adds you to the video group, and allows the driver reload without a password.",
    )
    parser.add_argument(
        "--setup-service",
        action="store_true",
        help="Install and enable a systemd unit that starts this server on boot (run once with sudo), then exit. Needs --config; the unit passes it, and --streaming-config / --cert / --key when given, as absolute paths.",
    )
    parser.add_argument(
        "--user",
        default=None,
        metavar="USER",
        help="(with --setup-permissions or --setup-service) Grant camera access / run the boot service as this account instead of $SUDO_USER. Needed from a root shell (`sudo su -`), where $SUDO_USER is unset.",
    )
    parser.add_argument(
        "--cf",
        action="store_true",
        help="Camera-finder mode: scan and print all connected cameras, then exit.",
    )
    parser.add_argument(
        "--uvc",
        action="store_true",
        help="In --cf, include the UVC (libuvc -> pyuvc) backend in the scan.",
    )
    parser.add_argument(
        "--v4l2",
        action="store_true",
        help="In --cf, include the V4L2 (PyAV) backend in the scan.",
    )
    parser.add_argument(
        "--gst",
        action="store_true",
        help="In --cf, include the GStreamer backend in the scan.",
    )
    parser.add_argument(
        "--rs",
        action="store_true",
        help="In --cf, include the RealSense (pyrealsense2) backend in the scan.",
    )
    parser.add_argument(
        "--isaacsim",
        action="store_true",
        help="Run the server in IsaacSim mode (frames from shared memory instead of physical cameras).",
    )
    parser.add_argument(
        "--no-affinity",
        action="store_false",
        dest="affinity",
        help="Do not pin the process to specific CPU cores.",
    )
    parser.add_argument(
        "--config",
        default=None,
        metavar="PATH",
        help="Path to a server YAML (overrides $TELEIMAGER_CONFIG); one of these is required.",
    )
    parser.add_argument(
        "--streaming-config",
        default=os.environ.get("TELEIMAGER_STREAMING_CONFIG"),
        metavar="PATH",
        help="Unified ZMQ, TCP and WebRTC output settings.",
    )
    parser.add_argument(
        "--cert",
        default=None,
        metavar="PATH",
        help="Path to the TLS certificate (overrides the default ~/.config/teleimager/cert.pem).",
    )
    parser.add_argument(
        "--key",
        default=None,
        metavar="PATH",
        help="Path to the TLS private key (overrides the default ~/.config/teleimager/key.pem).",
    )
    args = parser.parse_args()

    # Host setup runs independently of CPU affinity and opens no camera.
    if args.setup_permissions:
        sys.exit(setup_permissions(args.user))
    if args.setup_service:
        if not args.config:
            parser.error(
                "--setup-service needs --config <server.yaml>, the file the service will serve"
            )
        sys.exit(
            setup_service(
                args.config,
                args.user,
                streaming_config=args.streaming_config,
                cert=args.cert,
                key=args.key,
            )
        )

    if not args.cf and not args.config and not os.environ.get("TELEIMAGER_CONFIG"):
        parser.error("select a server configuration with --config or TELEIMAGER_CONFIG")

    global CERT_PEM_PATH, KEY_PEM_PATH
    # Explicit TLS paths override the user configuration directory defaults.
    if args.cert:
        CERT_PEM_PATH = Path(args.cert).expanduser().resolve()
    if args.key:
        KEY_PEM_PATH = Path(args.key).expanduser().resolve()

    if args.affinity:
        set_performance_mode(cores=[0, 1, 2])

    if args.cf:
        CameraFinder(
            enable_uvc=args.uvc,
            enable_v4l2=args.v4l2,
            enable_gstreamer=args.gst,
            enable_realsense=args.rs,
        )
        sys.exit(0)

    server_config = load_server_config(
        args.config, streaming_config=args.streaming_config
    )

    # WebRTC needs a TLS cert/key pair; verify it up front so a missing cert fails
    # fast here instead of crashing the WebRTC thread on every frame.
    if any(
        cfg.get("enable_webrtc", False)
        for cfg in (server_config.get("camera") or {}).values()
    ):
        for label, p in (("certificate", CERT_PEM_PATH), ("private key", KEY_PEM_PATH)):
            if not p.exists():
                logger_mp.error(
                    f"[Teleimager] TLS {label} not found at {p}. WebRTC needs a cert/key pair. Either:\n"
                    f"  1) Put cert.pem / key.pem in the default config dir:\n"
                    f"       mkdir -p {CONFIG_DIR}\n"
                    f'       openssl req -x509 -newkey rsa:2048 -nodes -days 365 -keyout {CONFIG_DIR / "key.pem"} -out {CONFIG_DIR / "cert.pem"} -subj "/CN=teleimager"\n'
                    f"     (or copy existing ones: cp cert.pem key.pem {CONFIG_DIR}/)\n"
                    f"  2) Point at existing files on the CLI: teleimager-server --cert <path> --key <path>"
                )
                sys.exit(1)

    server = TeleImageServer(server_config, enable_isaacsim=args.isaacsim)
    server.start()

    # Signal handlers request shutdown; wait_until_stopped performs cleanup.
    signal.signal(signal.SIGINT, functools.partial(signal_handler, server))
    signal.signal(signal.SIGTERM, functools.partial(signal_handler, server))

    logger_mp.info("[Teleimager] Running... Press Ctrl+C to exit.")
    server.wait_until_stopped()


if __name__ == "__main__":
    main()
