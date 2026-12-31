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
#
# ------------------------------------------------------------------------------
# NOTICE: This file is modified by Unitree Robotics based on portions of 
# the "beavr-bot" project (https://github.com/ARCLab-MIT/beavr-bot),
# which is licensed under the MIT License.
# ------------------------------------------------------------------------------

import time
import contextlib
import queue
import threading
import sys
import platform
import struct
import tempfile
from typing import Any, Callable, Dict, Optional, Tuple
import zmq
import numpy as np
import yaml
import os
from pathlib import Path
from collections import deque
import logging_mp
from . import __version__
logger_mp = logging_mp.getLogger(__name__)
logger_mp.setLevel(logging_mp.INFO)

CONFIG_DIR = Path(os.environ.get("XDG_CONFIG_HOME") or (Path.home() / ".config")) / "teleimager"
CLIENT_CONFIG_PATH = str(CONFIG_DIR / "teleimager_client.yaml")

# Seconds of uninterrupted empty frames before the no-frame watchdog warns once.
STALL_SECONDS = 3.0

# Optional: zstandard for the depth stream (only imported when depth is requested)
try:
    import zstandard as zstd
except ImportError:
    zstd = None

# Shared JPEG decoder (jpeg bytes -> BGR ndarray).
try:
    from turbojpeg import TurboJPEG
    _turbojpeg = TurboJPEG()
except Exception as e:
    logger_mp.error(
        "\n"
        "  [Teleimager] Failed to initialize TurboJPEG.\n"
        "\n"
        "  Step 1: Install the Python binding:\n"
        "      pip install PyTurboJPEG\n"
        "  (Note: Do NOT install the PyPI package named 'turbojpeg' - it is a different, incompatible library.)\n"
        "\n"
        "  Step 2: Install the native C library (libjpeg-turbo 3.0+ is required).\n"
        "\n"
        "  Choose one of the following methods:\n"
        "\n"
        "  [Method 1 - Conda] (Recommended, cross-platform, handles paths automatically):\n"
        "      conda install -c conda-forge libjpeg-turbo\n"
        "\n"
        "  [Method 2 - Compile from source] (For Ubuntu/Debian to get the latest 3.x):\n"
        "      git clone https://github.com/libjpeg-turbo/libjpeg-turbo.git\n"
        "      cd libjpeg-turbo && mkdir build && cd build\n"
        "      cmake -DCMAKE_INSTALL_PREFIX=/opt/libjpeg-turbo ..\n"
        "      make -j$(nproc) && sudo make install\n"
        "      echo 'export LD_LIBRARY_PATH=/opt/libjpeg-turbo/lib64:$LD_LIBRARY_PATH' >> ~/.bashrc\n"
        "      source ~/.bashrc\n"
        "\n"
        "  [Method 3 - Homebrew] (For macOS):\n"
        "      brew install jpeg-turbo\n"
        "\n"
        f"  Original error: {e}"
    )
    sys.exit(1)

# ========================================================
# Utility tools
# ========================================================
class PlatformInfo:
    """Host information at startup, independent of PyAV and camera drivers."""
    def __init__(self):
        self.system = platform.system()
        self.machine = platform.machine()
        self.kernel = platform.release()
        self.python = platform.python_version()
        self.libc = platform.libc_ver()
        self.cpu_count = os.cpu_count()
        self.cpu = platform.processor() or self.machine
        self.distro = self.system
        if self.system == "Linux":
            with contextlib.suppress(OSError):
                self.distro = platform.freedesktop_os_release().get("PRETTY_NAME", self.system)
            with contextlib.suppress(OSError):
                with open("/proc/cpuinfo", errors="replace") as f:
                    for line in f:
                        if line.partition(":")[0].strip() == "model name":
                            self.cpu = line.partition(":")[2].strip()
                            break

        self.isolated_cpus = set()
        if self.system == "Linux":
            with contextlib.suppress(OSError, ValueError):
                isolated = Path("/sys/devices/system/cpu/isolated").read_text().strip()
                for group in filter(None, isolated.split(",")):
                    first, _, last = group.partition("-")
                    self.isolated_cpus.update(range(int(first), int(last or first) + 1))

        self.model = self._device_tree("model")
        self.compatible = tuple(filter(None, self._device_tree("compatible").lower().split("\0")))
        self.soc = next((c.split(",", 1)[1] for c in self.compatible
                         if c.startswith(("rockchip,rk", "nvidia,tegra"))), "")
        self.l4t_release = ""
        if self.system == "Linux":
            with contextlib.suppress(OSError):
                release = Path("/etc/nv_tegra_release").read_text(errors="replace")
                major = release.lstrip("# ").partition(" ")[0].strip()
                if major.startswith("R") and major[1:].isdigit():
                    revision = release.partition("REVISION:")[2].partition(",")[0].strip()
                    if revision and all(part.isdigit() for part in revision.split(".")):
                        major = f"{major}.{revision}"
                    self.l4t_release = major
        if any(c.startswith("rockchip,") for c in self.compatible):
            self.vendor = "rockchip"
        elif self.soc.startswith("tegra") or self.l4t_release:
            self.vendor = "nvidia"
        else:
            self.vendor = ""

    @staticmethod
    def _device_tree(name):
        for root in ("/proc/device-tree", "/sys/firmware/devicetree/base"):
            with contextlib.suppress(OSError):
                return (Path(root) / name).read_text(errors="replace").rstrip("\0\n")
        return ""

    @property
    def is_rk3588(self):
        return self.soc in ("rk3588", "rk3588s")

    @property
    def is_jetson(self):
        return self.vendor == "nvidia" and self.system == "Linux" and self.machine == "aarch64"

    @property
    def jetson_module(self):
        # Orin NX and Nano share both Tegra234 and the P3768 carrier board.
        if not self.is_jetson or self.soc not in ("", "tegra234"):
            return ""
        for entry in self.compatible:
            if not entry.startswith("nvidia,"):
                continue
            module = entry.partition(",")[2].rsplit("+", 1)[-1]
            if module in ("p3767-0000", "p3767-0001"):
                return "Orin NX"
            if module in ("p3767-0003", "p3767-0004", "p3767-0005"):
                return "Orin Nano"
        return next((name for name in ("Orin NX", "Orin Nano") if name.lower() in self.model.lower()), "")

    def __str__(self):
        lines = [f"{self.system} / {self.distro}" if self.distro != self.system else self.system]
        hardware = " / ".join(filter(None, (self.machine, self.vendor, self.soc)))
        if hardware:
            lines.append(f"hardware: {hardware}")
        if self.model:
            lines.append(f"board: {self.model}")
        if self.is_jetson:
            lines.append(f"Jetson module: {self.jetson_module or 'unknown'} / L4T: {self.l4t_release or 'unknown'}")
        cpu = f"{self.cpu} / {self.cpu_count} cores"
        lines.append(f"cpu: {cpu}")
        if self.isolated_cpus:
            lines.append(f"isolated: {sorted(self.isolated_cpus)}")
        lines.append(f"runtime: kernel {self.kernel}")
        libc = " ".join(filter(None, self.libc))
        lines.append(f"python: {self.python}" + (f" / {libc}" if libc else ""))
        if self.compatible:
            lines.append("compatible:")
            lines.extend(f"  {item}" for item in self.compatible)
        return "\n".join(lines)


PLATFORM = PlatformInfo()


class TripleRingBuffer:
    def __init__(self):
        self.buffer = [None, None, None]
        self.write_index = 0            # Index where the next write will occur
        self.latest_index = -1          # Index of the latest written data
        self.read_index = -1            # Index of the current read data
        self.lock = threading.Lock()
        self._cond = threading.Condition(self.lock)
        self._seq = 0                   # Incremented on every write()

    def write(self, data):
        with self._cond:
            self.buffer[self.write_index] = data
            self.latest_index = self.write_index
            self.write_index = (self.write_index + 1) % 3
            if self.write_index == self.read_index:
                self.write_index = (self.write_index + 1) % 3
            self._seq += 1
            self._cond.notify_all()

    def read(self):
        with self.lock:
            if self.latest_index == -1:
                return None  # No data has been written yet
            self.read_index = self.latest_index
        return self.buffer[self.read_index]

    def wait_new(self, last_seq, timeout=None):
        """Block until a newer frame is written; returns the sequence (unchanged on timeout)."""
        with self._cond:
            self._cond.wait_for(lambda: self._seq != last_seq, timeout)
            return self._seq

class SimpleFPSMonitor:
    def __init__(self, window_size: int):
        self._times = deque(maxlen=window_size)
        self._last_tick = None
        self._fps = 0.0

    def tick(self):
        now = time.perf_counter_ns()

        if self._last_tick is not None:
            interval_ns = now - self._last_tick
            if interval_ns < 100_000:
                return
            
            self._times.append(interval_ns)
            if len(self._times) == self._times.maxlen:
                rolling_sum = sum(self._times)
                if rolling_sum > 0:
                    self._fps = (len(self._times) * 1_000_000_000.0) / rolling_sum
            else:
                self._fps = 0.0

        self._last_tick = now
    
    def reset(self):
        self._times.clear()
        self._last_tick = None
        self._fps = 0.0

    @property
    def fps(self) -> float:
        """Return 0.0 until the sampling window is fully populated."""
        return self._fps
# ========================================================
# ZMQ publish
# ========================================================
class ZMQ_PublisherThread(threading.Thread):
    """Thread that owns a PUB socket and handles publishing via a queue."""

    def __init__(self, port: int, host: str = "0.0.0.0", context: Optional[zmq.Context] = None):
        """Initialize publisher thread.

        Args:
            port: The port number to bind to.
            host: The host address to bind to (default: all interfaces "*").
        """
        super().__init__(daemon=True)
        self._port = port
        self._host = host
        self._context = context
        self._socket = None
        self._running = True
        self._queue = queue.Queue(maxsize=1)  # Only keep the latest message to prevent memory bloat
        self._started = threading.Event()

    def send(self, data: Any) -> None:
        """Send latest data to the publisher queue, dropping stale data if needed.

        Args:
            data: The data to publish
        """
        if not isinstance(data, (bytes, bytearray, memoryview)):
            raise TypeError(f"PublisherThread expects bytes, got {type(data)}")

        dropped_old = False
        if self._queue.full():
            with contextlib.suppress(queue.Empty):
                self._queue.get_nowait()
                dropped_old = True
        self._queue.put_nowait(data)

        if dropped_old:
            logger_mp.debug(f"[Teleimager] Publisher queue full for {self._host}:{self._port}, dropped old message")

    def stop(self) -> None:
        """Stop the publisher thread gracefully."""
        self._running = False

        if self._queue.full():
            with contextlib.suppress(queue.Empty):
                self._queue.get_nowait()

        with contextlib.suppress(queue.Full):
            self._queue.put_nowait(None)

        self.join(timeout=1)
        if self.is_alive():
            logger_mp.warning("[Teleimager] Publisher thread did not stop gracefully")

    def run(self) -> None:
        """Main publisher loop with socket creation in worker thread."""
        try:
            # Create socket in the worker thread
            self._socket = self._context.socket(zmq.PUB)
            self._socket.setsockopt(zmq.CONFLATE, 1)  # Only keep latest message
            self._socket.setsockopt(zmq.SNDHWM, 1)    # Limit send-side backlog
            self._socket.setsockopt(zmq.LINGER, 0)
            self._socket.setsockopt(zmq.HEARTBEAT_IVL, 5000)
            self._socket.setsockopt(zmq.HEARTBEAT_TIMEOUT, 15000)
            self._socket.bind(f"tcp://{self._host}:{self._port}")

            # Signal that socket is ready
            self._started.set()
            while self._running:
                try:
                    # Get data from queue with timeout to allow checking _running
                    data = self._queue.get(timeout=0.1)

                    # Check for sentinel value
                    if data is None:
                        break

                    try:
                        self._socket.send(data, zmq.NOBLOCK)
                    except zmq.Again:
                        logger_mp.warning(f"[Teleimager] High water mark reached for at {self._host}:{self._port}, dropping message")
                    except zmq.ZMQError as e:
                        logger_mp.error(f"[Teleimager] Failed to publish to at {self._host}:{self._port}: {e}")
                        break

                except queue.Empty:
                    # Queue was empty, just continue
                    continue
                except Exception as e:
                    if self._running:
                        logger_mp.error(f"[Teleimager] Error in publisher loop: {e}")
                    break

        except Exception as e:
            logger_mp.error(f"[Teleimager] Failed to initialize publisher socket: {e}")
        finally:
            # Ensure socket is closed when thread exits
            if self._socket:
                try:
                    self._socket.close()
                except Exception as e:
                    logger_mp.warning(f"[Teleimager] Error closing socket in cleanup: {e}")
                self._socket = None

    def wait_for_start(self, timeout: float = 1.0) -> bool:
        """Wait until socket context is ready"""
        return self._started.wait(timeout=timeout)

class ZMQ_PublisherManager:
    """Centralized management of ZMQ publishers"""

    _instance: Optional["ZMQ_PublisherManager"] = None
    _publisher_threads: Dict[Tuple[str, int], ZMQ_PublisherThread] = {}
    _lock = threading.Lock()
    _running = True

    def __init__(self):
        self._context = zmq.Context()

    def _create_publisher_thread(self, port: int, host: str = "0.0.0.0") -> ZMQ_PublisherThread:
        try:
            publisher_thread = ZMQ_PublisherThread(port, host, self._context)
            publisher_thread.start()
            # Wait for the thread to start and socket to be ready
            if not publisher_thread.wait_for_start(timeout=5.0):  # Increase timeout to 5 seconds
                raise ConnectionError(f"Publisher thread failed to start for {host}:{port}")

            return publisher_thread
        except Exception as e:
            logger_mp.error(f"[Teleimager] Failed to create publisher thread for {host}:{port}: {e}")
            raise

    def _get_publisher_thread(self, port: int, host: str = "0.0.0.0") -> ZMQ_PublisherThread:
        key = (host, port)
        with self._lock:
            if key not in self._publisher_threads:
                self._publisher_threads[key] = self._create_publisher_thread(port, host)
            return self._publisher_threads[key]

    def _close_publisher(self, key: Tuple[str, int]) -> None:
        with self._lock:
            if key in self._publisher_threads:
                try:
                    self._publisher_threads[key].stop()
                except Exception as e:
                    logger_mp.error(f"[Teleimager] Error stopping publisher at {key[0]}:{key[1]}: {e}")
                del self._publisher_threads[key]
    
    # --------------------------------------------------------
    # public api
    # --------------------------------------------------------
    @classmethod
    def get_instance(cls) -> "ZMQ_PublisherManager":
        """Get or create the singleton instance with thread safety.
        Returns:
            The singleton ZMQPublisherManager instance
        """
        if cls._instance is None:
            with cls._lock:
                if cls._instance is None:
                    cls._instance = cls()
        return cls._instance

    def publish(self, data: Any, port: int, host: str = "0.0.0.0") -> None:
        """Publish data to queue-based communication.

        Args:
            data: The data to publish
            port: The port number
            host: The host address

        Raises:
            ConnectionError: If publishing fails
            SerializationError: If data serialization fails
        """
        if not self._running:
            raise RuntimeError("ZMQPublisherManager is closed")

        try:
            publisher_thread = self._get_publisher_thread(port, host)
            publisher_thread.send(data)
        except Exception as e:
            logger_mp.error(f"[Teleimager] Unexpected error in publish: {e}")
            raise

    def close(self) -> None:
        """Close all publishers."""
        self._running = False
        # close all publishers
        with self._lock:
            for key, publisher_thread in list(self._publisher_threads.items()):
                try:
                    publisher_thread.stop()
                except Exception as e:
                    logger_mp.error(f"[Teleimager] Error stopping publisher at {key[0]}:{key[1]}: {e}")
            self._publisher_threads.clear()

# ========================================================
# ZMQ subscribe
# ========================================================
class DepthPacket:
    """One depth frame on the wire: small header + zstd-compressed z16 payload.

    Depth is always aligned to the color frame by the SDK; frames whose
    alignment failed are never sent.
    """

    def __init__(self, depth: np.ndarray, depth_scale: float):
        self.depth = depth            # uint16 ndarray [H, W]
        self.depth_scale = depth_scale

    def encode(self) -> bytes:
        header = struct.Struct("<HHf")  # width, height, depth_scale (must match decode())
        packed = header.pack(self.depth.shape[1], self.depth.shape[0], self.depth_scale)
        return packed + zstd.compress(np.ascontiguousarray(self.depth).tobytes(), 3)

    @classmethod
    def decode(cls, packet: bytes) -> "DepthPacket":
        header = struct.Struct("<HHf")  # width, height, depth_scale (must match encode())
        width, height, scale = header.unpack_from(packet)
        depth = np.frombuffer(zstd.decompress(packet[header.size:]), np.uint16).reshape(height, width)
        return cls(depth, scale)


class TeleImage:
    _NOT_SET = object()
    __slots__ = ['jpg', '_bgr', 'fps', 'depth']

    def __init__(self, fps: float, jpg: Optional[bytes], bgr: Any = _NOT_SET,
                 depth: Optional["DepthPacket"] = None):
        self.fps = fps
        self.jpg = jpg
        self._bgr = bgr
        self.depth = depth

    @property
    def bgr(self) -> Optional[np.ndarray]:
        """ Get decoded BGR image if decoding is enabled and data is available."""
        # state 1: decoding disabled
        if self._bgr is TeleImage._NOT_SET:
            logger_mp.warning(f"[Teleimager] Accessing .bgr but decoding was DISABLED.")
            return None
        # state 2: decoding enabled but no data
        if self._bgr is None:
            logger_mp.debug(f"[Teleimager] Accessing .bgr but no image data received.")
            return None
        # state 3: decoding enabled and data available
        return self._bgr


    def __bool__(self):
        """ Truth value based on whether jpg byte data is available """
        return bool(self.jpg)

    def __iter__(self):
        """ Allow unpacking like: jpg, bgr, fps = teleimage_instance """
        yield self.fps
        yield self.jpg
        yield (None if self._bgr is TeleImage._NOT_SET else self._bgr)

    def __repr__(self):
        """ String representation for debugging """
        size = len(self.jpg) if self.jpg else 0
        has_depth = self.depth is not None
        state = "DISABLED" if self._bgr is TeleImage._NOT_SET else ("FAILED" if self._bgr is None else "OK")
        return f"TeleImage(fps={self.fps:.1f}, jpg_byte_size={size}, bgr_state={state}, depth={has_depth})"
        

class ZMQ_SubscriberThread(threading.Thread):
    """Thread that owns a SUB socket and handles receiving the latest message."""

    def __init__(self, host: str, port: int, context: Optional[zmq.Context] = None, request_bgr: bool = False, transform: Optional[Callable[[bytes], Any]] = None):
        """Initialize subscriber thread.

        Args:
            port: The port number to connect to.
            host: The server host address to connect to.
            context: Optional ZMQ context to use. If None, a new context will be created.
            request_bgr: Whether to decode JPEG payloads to BGR in the background.
            transform: Optional callable turning a raw message into the stored payload
                (e.g. DepthPacket.decode); messages raising from it are dropped.
        """
        super().__init__(daemon=True)
        self._host = host
        self._port = port
        self._context = context or zmq.Context.instance()
        self._request_bgr = request_bgr
        self._transform = transform

        self._socket = None
        self._running = True
        self._started = threading.Event()

        self._payload_buffer = TripleRingBuffer()
        self._fps_monitor = SimpleFPSMonitor(window_size=10)
        if self._request_bgr:
            self._init_bgr_decoder()
        else:
            self._bgr_buffer = None
            self._bgr_decode_queue = None
            self._decoder_thread = None

    def _init_bgr_decoder(self):
        self._bgr_buffer = TripleRingBuffer()
        self._bgr_decode_queue = queue.Queue(maxsize=1)
        self._decoder_thread = threading.Thread(target=self._decoder_loop, daemon=True)
        self._decoder_thread.start()

    def _decode_image(self, jpg_bytes):
        """Decode JPEG bytes to a BGR ndarray via libturbojpeg."""
        if jpg_bytes is None:
            return None
        try:
            return _turbojpeg.decode(jpg_bytes)
        except Exception as e:
            logger_mp.warning(f"[Teleimager] Failed to decode image: {e}")
            return None

    def ensure_bgr_enabled(self):
        """Enable BGR decoding capability on demand without creating a new subscriber."""
        if self._request_bgr:
            return
        self._init_bgr_decoder()
        self._request_bgr = True

    def _decoder_loop(self):
        while self._running:
            try:
                jpg_bytes = self._bgr_decode_queue.get(timeout=0.1)
                if jpg_bytes is None:
                    self._bgr_decode_queue.task_done()
                    continue
                img_numpy = self._decode_image(jpg_bytes)
                self._bgr_buffer.write(img_numpy)
                self._bgr_decode_queue.task_done()
            except queue.Empty:
                continue
        
    def wait_for_start(self, timeout: float = 1.0) -> bool:
        """Wait until socket context is ready"""
        return self._started.wait(timeout=timeout)

    # --------------------------------------------------------
    # public api
    # --------------------------------------------------------
    def recv(self) -> TeleImage:
        """Latest received frame as a TeleImage.

        Color subscribers fill jpg/bgr; subscribers with a transform (depth) fill depth.
        """
        current_fps = self._fps_monitor.fps
        payload = self._payload_buffer.read()
        if self._transform is not None:
            return TeleImage(fps=current_fps, jpg=None, depth=payload)
        if self._request_bgr:
            return TeleImage(fps=current_fps, jpg=payload, bgr=self._bgr_buffer.read())
        return TeleImage(fps=current_fps, jpg=payload)

    def stop(self) -> None:
        """Stop the subscriber thread gracefully."""
        self._running = False
        self.join(timeout=1.0)
        if self.is_alive():
            logger_mp.warning("[Teleimager] Subscriber thread did not stop gracefully")
        if self._decoder_thread is not None:
            with contextlib.suppress(queue.Full):
                self._bgr_decode_queue.put_nowait(None)
            self._decoder_thread.join(timeout=1.0)
            if self._decoder_thread.is_alive():
                logger_mp.warning("[Teleimager] Subscriber decoder thread did not stop gracefully")

    def run(self) -> None:
        """Main subscriber loop with socket creation in worker thread."""
        try:
            # Create socket in the worker thread
            self._socket = self._context.socket(zmq.SUB)
            self._socket.setsockopt(zmq.CONFLATE, 1)  # Only keep latest message
            self._socket.setsockopt(zmq.RCVHWM, 1)    # Limit receive-side backlog
            self._socket.setsockopt(zmq.LINGER, 0)
            self._socket.setsockopt(zmq.HEARTBEAT_IVL, 5000)
            self._socket.setsockopt(zmq.HEARTBEAT_TIMEOUT, 15000)
            self._socket.connect(f"tcp://{self._host}:{self._port}")
            self._socket.setsockopt_string(zmq.SUBSCRIBE, "")

            poller = zmq.Poller()
            poller.register(self._socket, zmq.POLLIN)

            # Signal that socket is ready
            self._started.set()

            empty_polls = 0
            stall_threshold = max(1, int(STALL_SECONDS * 1000 / 100))
            while self._running:
                events = dict(poller.poll(timeout=100))
                if self._socket in events:
                    try:
                        # receive the latest message
                        img_bytes = self._socket.recv()
                        try:
                            payload = self._transform(img_bytes) if self._transform else img_bytes
                        except Exception:
                            continue  # malformed datagram
                        # write to 3-ring-buffer
                        self._payload_buffer.write(payload)
                        # enqueue for decoding if needed
                        if self._request_bgr:
                            try:
                                if self._bgr_decode_queue.full():
                                    self._bgr_decode_queue.get_nowait()
                                self._bgr_decode_queue.put_nowait(img_bytes)
                            except queue.Full:
                                pass
                        # update fps
                        self._fps_monitor.tick()
                        empty_polls = 0

                    except Exception as e:
                        if self._running:
                            logger_mp.error(f"[Teleimager] Error in subscriber loop: {e}")
                        break
                else:
                    self._payload_buffer.write(None)
                    if self._request_bgr:
                        try:
                            if self._bgr_decode_queue.full():
                                self._bgr_decode_queue.get_nowait()
                            self._bgr_decode_queue.put_nowait(None)
                        except queue.Full:
                            pass

                    empty_polls += 1
                    if empty_polls >= stall_threshold:
                        self._fps_monitor.reset()
                    logger_mp.debug(f"[Teleimager] No message received from {self._host}:{self._port} within timeout.")
        except Exception as e:
            logger_mp.error(f"[Teleimager] Failed to initialize subscriber socket: {e}")
        finally:
            # Ensure socket is closed when thread exits
            if self._socket:
                try:
                    self._socket.close()
                except Exception as e:
                    logger_mp.warning(f"[Teleimager] Error closing socket in cleanup: {e}")
                self._socket = None

class ZMQ_SubscriberManager:
    """Centralized management of ZMQ subscribers."""

    _instance: Optional["ZMQ_SubscriberManager"] = None
    _subscriber_threads: Dict[Tuple[str, int], ZMQ_SubscriberThread] = {}
    _lock = threading.Lock()
    _ref_count = 0
    _running = True

    def __init__(self):
        self._context = zmq.Context()
        self._running = True

    def _create_subscriber_thread(self, host: str, port: int, request_bgr: bool = False, transform=None) -> ZMQ_SubscriberThread:
        try:
            subscriber_thread = ZMQ_SubscriberThread(host, port, self._context, request_bgr, transform)
            subscriber_thread.start()
            # Wait for the thread to start and socket to be ready
            if not subscriber_thread.wait_for_start(timeout=1.0):
                raise ConnectionError(f"Subscriber thread failed to start for {host}:{port}")
            return subscriber_thread
        except Exception as e:
            logger_mp.error(f"[Teleimager] Failed to create subscriber thread for {host}:{port}: {e}")
            raise 

    def _get_subscriber_thread(self, host: str, port: int, request_bgr: bool = False, transform=None) -> ZMQ_SubscriberThread:
        key = (host, port)
        with self._lock:
            if key not in self._subscriber_threads:
                self._subscriber_threads[key] = self._create_subscriber_thread(host, port, request_bgr, transform)
            elif request_bgr:
                self._subscriber_threads[key].ensure_bgr_enabled()
            return self._subscriber_threads[key]
        
    # --------------------------------------------------------
    # public api
    # --------------------------------------------------------
    @classmethod
    def get_instance(cls) -> "ZMQ_SubscriberManager":
        """Get or create the singleton instance with thread safety."""
        with cls._lock:
            if cls._instance is None:
                cls._instance = cls()
            cls._ref_count += 1
            return cls._instance

    def subscribe(self, host: str, port: int, request_bgr: bool = False, transform=None) -> TeleImage:
        """Receive the latest frame from the specified subscriber.
        Args:
            host: The server address
            port: The port number
            request_bgr: Optional flag to request BGR decoding from the subscriber.
            transform: Optional message decoder applied when this subscriber is created (e.g. DepthPacket.decode)

        Returns:
            The latest frame as a TeleImage object.
        """
        if not self._running:
            raise RuntimeError("SubscriberManager is closed.")

        subscriber_thread = self._get_subscriber_thread(host, port, request_bgr=request_bgr, transform=transform)
        return subscriber_thread.recv()

    def close(self) -> None:
        """Close all subscribers."""
        with self._lock:
            if self._ref_count > 1:
                self._ref_count -= 1
                return

            self._ref_count = 0
            self._running = False
            for key, subscriber in self._subscriber_threads.items():
                try:
                    subscriber.stop()
                except Exception as e:
                    logger_mp.error(f"[Teleimager] Error stopping subscriber at {key[0]}:{key[1]}: {e}")
            self._subscriber_threads.clear()
            type(self)._instance = None
        try:
            self._context.term()
        except Exception as e:
            logger_mp.warning(f"[Teleimager] Error closing SubscriberManager context: {e}")

# ========================================================
# ZMQ response
# ========================================================
class ZMQ_Responder:
    """ ZMQ REP socket to respond with camera configuration upon request."""
    def __init__(self, server_config, host: str = "0.0.0.0", port: int = 60000):
        """
        Args:
            server_config: The full server config to send in response to requests.
            host: Host/IP to bind.
            port: TCP port to bind.
            poll_timeout: Timeout in milliseconds for poll() to check for requests.
        """
        self._server_config = server_config
        self._host = host
        self._port = port
        self._context = zmq.Context()
        self._socket = self._context.socket(zmq.REP)
        self._socket.bind(f"tcp://{self._host}:{self._port}")
        self._running = True

        self._thread = threading.Thread(target=self._run, daemon=True)
        self._thread.start()
        logger_mp.info(f"[Teleimager] Camera Config Responder initialized at {self._host}:{self._port}")

    def _run(self):
        poller = zmq.Poller()
        poller.register(self._socket, zmq.POLLIN)
        while self._running:
            try:
                socks = dict(poller.poll(timeout=200))
                if self._socket in socks and socks[self._socket] == zmq.POLLIN:
                    _ = self._socket.recv()  # receive request
                    self._socket.send_json(self._server_config)
            except zmq.ZMQError as e:
                if not self._running:
                    break  # normal exit when stopping
                logger_mp.error(f"[Teleimager] ZMQError in Responder: {e}")
            except Exception as e:
                logger_mp.error(f"[Teleimager] Unexpected error in Responder: {e}")
    # --------------------------------------------------------
    # public api
    # --------------------------------------------------------
    def get_port(self):
        return self._port

    def stop(self):
        """Stop the Responder thread and close ZMQ resources."""
        self._running = False
        self._thread.join(timeout=1)
        if self._thread.is_alive():
            logger_mp.warning("[Teleimager] Responder thread did not stop gracefully")
        try:
            self._socket.close()
            self._context.term()
        except Exception as e:
            logger_mp.warning(f"[Teleimager] Error closing Responder socket: {e}")

# ========================================================
# ZMQ request
# ========================================================
class ZMQ_Requester:
    """ ZMQ REQ socket to request camera configuration from server. If server is unreachable,
        fall back to the locally cached teleimager_client.yaml from the last successful fetch."""
    def __init__(self, host: str, port: int):
        """
        Args:
            host: IP or hostname of the server.
            port: TCP port of the server.
        """
        self._host = host
        self._port = port
        self._context = zmq.Context()
        self._socket = self._context.socket(zmq.REQ)
        self._socket.setsockopt(zmq.LINGER, 0)  # do not wait on close
        self._socket.connect(f"tcp://{self._host}:{self._port}")

        self._poller = zmq.Poller()
        self._poller.register(self._socket, zmq.POLLIN)

    @staticmethod
    def _save_local_config(camera_config):
        """Replace the last good cache only after writing the complete response."""
        CONFIG_DIR.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(dir=CONFIG_DIR) as staging:
            path = Path(staging) / "teleimager_client.yaml"
            with path.open("w") as f:
                yaml.safe_dump(camera_config, f, sort_keys=False, allow_unicode=True)
            path.replace(CLIENT_CONFIG_PATH)

    @staticmethod
    def _load_local_config():
        """Load the camera table from the local cache of the last scanned server config."""
        camera_config = None
        if Path(CLIENT_CONFIG_PATH).exists():
            try:
                with open(CLIENT_CONFIG_PATH, "r") as f:
                    camera_config = yaml.safe_load(f)
                logger_mp.debug(f"[Teleimager] Loaded camera config from local {CLIENT_CONFIG_PATH}")
            except Exception as e:
                logger_mp.warning(f"[Teleimager] Failed to load local teleimager_client.yaml: {e}")
        else:
            logger_mp.error("[Teleimager] No local camera config cache found. Run 'teleimager-client' once to fetch it from the server.")

        if camera_config is None:
            raise RuntimeError("Failed to get camera configuration.")

        return camera_config["camera"]

    # --------------------------------------------------------
    # public api
    # --------------------------------------------------------
    def request(self) -> Tuple[Optional[Dict[str, Any]], bool]:
        """Fetch the camera config. Returns (config, from_server): from_server is
        True only when the config came fresh off the network; on timeout/error it
        falls back to the local cache with from_server=False."""
        try:
            self._socket.send(b"GET_DATA")
            socks = dict(self._poller.poll(timeout=1000))

            if self._socket in socks and socks[self._socket] == zmq.POLLIN:
                camera_config = self._socket.recv_json()
                if camera_config is not None:
                    logger_mp.info(f"[Teleimager] Received camera config from server {self._host}:{self._port}")
                    cameras = camera_config["camera"]
                    if not isinstance(cameras, dict) or not all(isinstance(c, dict) for c in cameras.values()):
                        raise ValueError("Invalid camera table")

                    # A failed cache update must not discard a live response.
                    try:
                        self._save_local_config(camera_config)
                        logger_mp.info(f"[Teleimager] Saved camera config to local {CLIENT_CONFIG_PATH}")
                    except (OSError, UnicodeError, yaml.YAMLError) as e:
                        logger_mp.warning(f"[Teleimager] Failed to cache camera config: {e}")
                    return cameras, True
            else:
                logger_mp.warning(f"[Teleimager] Request to {self._host}:{self._port} timed out or no response.")
        except Exception as e:
            logger_mp.error(f"[Teleimager] Unexpected error in Requester: {e}")

        # Network failed: best-effort fall back to the last cached config.
        try:
            return self._load_local_config(), False
        except Exception:
            return None, False

    def close(self):
        """Close the requester socket and terminate context."""
        try:
            self._socket.close()
            self._context.term()
        except Exception as e:
            logger_mp.warning(f"[Teleimager] Error closing Requester socket: {e}")

# ========================================================
# teleimage client
# ========================================================
class TeleImageClient:
    """Subscribe to a single camera stream identified by its topic.

    Per-topic singleton: constructing a client for a topic that already has a
    live client returns that existing instance (and logs a warning) instead of
    creating a second one.
    """
    _instances: Dict[str, "TeleImageClient"] = {}
    _instances_lock = threading.Lock()

    def __new__(cls, topic, server_host, color_port, request_bgr: bool = False, depth_port: Optional[int] = None):
        if color_port is None:
            raise ValueError(f"[Teleimager] Camera '{topic}' requires color_zmq_port (check enable_color_zmq in the server config)")
        if depth_port is not None and zstd is None:
            raise RuntimeError("[Teleimager] depth streaming requires zstandard: pip install 'teleimager[depth]'")
        with cls._instances_lock:
            existing = cls._instances.get(topic)
            if existing is not None:
                logger_mp.warning(f"[Teleimager] Camera '{topic}' already has a client; returning the existing instance.")
                return existing
            instance = super().__new__(cls)
            cls._instances[topic] = instance
            return instance

    def __init__(self, camera_topic, server_host, color_port, request_bgr: bool = False, depth_port: Optional[int] = None):
        """
        Args:
            camera_topic:     Camera name, used only as a label (window title / logs / singleton key)
            server_host:      IP address of teleimager host server
            color_port:       Server port publishing this camera's color stream (see the roster printed by scan())
            request_bgr:      Whether to request BGR decoding for subscribers
            depth_port:       Optional server port publishing this camera's depth stream
        """
        if getattr(self, "_initialized", False):
            return  # singleton reuse: already set up, do not re-subscribe
        self._initialized = True
        self._camera_topic = camera_topic
        self._server_host = server_host
        self._color_port = color_port
        self._request_bgr = request_bgr
        self._closed = False
        self._subscriber_manager = ZMQ_SubscriberManager.get_instance()
        self._subscriber_manager.subscribe(self._server_host, self._color_port, request_bgr=self._request_bgr)
        self._depth_port = depth_port
        if depth_port is not None:
            self._subscriber_manager.subscribe(self._server_host, depth_port, transform=DepthPacket.decode)
        # No-frame watchdog state (edge-triggered warning; see get_frame).
        self._last_frame_ts = time.perf_counter()
        self._stalled = False
        logger_mp.info(f" 📷 Camera {self._camera_topic!r:<22} init ok (host={self._server_host}, color_port={self._color_port}, "
                       f"depth_port={self._depth_port}, request_bgr={self._request_bgr})")

    # --------------------------------------------------------
    # public api
    # --------------------------------------------------------
    @classmethod
    def scan(cls, server_host, request_port=60000):
        requester = ZMQ_Requester(server_host, request_port)
        try:
            camera_config, from_server = requester.request()
        finally:
            requester.close()
        if camera_config is None:
            raise RuntimeError("Failed to get camera configuration.")
        else:
            if from_server:
                logger_mp.info(f"[Teleimager] Cameras currently available on teleimager-server @ {server_host}:")
            else:
                logger_mp.warning(f"[Teleimager] teleimager-server @ {server_host} unreachable — showing last cached cameras (may be stale):")

            # Print the roster as an aligned table so columns line up and scan vertically.
            def _shape(s):
                return f"{s[0]}x{s[1]}" if isinstance(s, (list, tuple)) and len(s) == 2 else str(s)
            topic_w = max((len(t) for t in camera_config), default=0)
            type_w = max((len(str(cfg.get('driver_type'))) for cfg in camera_config.values()), default=0)
            shape_w = max((len(_shape(cfg.get('image_shape'))) for cfg in camera_config.values()), default=0)
            for topic, cfg in camera_config.items():
                color_on = 'on' if cfg.get('enable_color_zmq') else 'off'
                depth_on = 'on' if cfg.get('enable_depth_zmq') else 'off'
                webrtc_on = 'on' if cfg.get('enable_webrtc') else 'off'
                logger_mp.info(
                    f" 📷 {topic:<{topic_w}}  {str(cfg.get('driver_type')):<{type_w}}  {_shape(cfg.get('image_shape')):>{shape_w}}  "
                    f"color_zmq={color_on:<3}(port={cfg.get('color_zmq_port')})  "
                    f"depth_zmq={depth_on:<3}(port={cfg.get('depth_zmq_port')})  "
                    f"webrtc={webrtc_on:<3}(port={cfg.get('webrtc_port')})"
                )
            # Show how to stream every zmq-enabled camera, instantiating each explicitly.
            topics = [t for t, cfg in camera_config.items() if cfg.get('enable_color_zmq')]
            if topics:
                lines = ["import cv2, time", "from teleimager.client import TeleImageClient", ""]
                for t in topics:
                    cfg = camera_config[t]
                    color_port = cfg.get('color_zmq_port')
                    depth_port = cfg.get('depth_zmq_port')
                    extra = f", depth_port={depth_port}" if depth_port is not None else ""
                    lines.append(f'{t} = TeleImageClient("{t}", server_host="{server_host}", color_port={color_port}{extra}, request_bgr=True)')
                lines.append("try:")
                lines.append("    while True:")
                for t in topics:
                    lines.append(f"        frame = {t}.get_frame()")
                    lines.append("        if frame.bgr is not None:")
                    lines.append(f'            cv2.imshow("{t}", frame.bgr)')
                lines.append("        if cv2.waitKey(1) & 0xFF == ord('q'):")
                lines.append("            break")
                lines.append("        time.sleep(0.002)")
                lines.append("finally:")
                for t in topics:
                    lines.append(f"    {t}.close()")
                lines.append("    cv2.destroyAllWindows()")
                logger_mp.info("[Teleimager] Copy-paste example to stream these cameras:\n```python\n" + "\n".join(lines) + "\n```")
        return camera_config, from_server

    def get_frame(self):
        frame = self._subscriber_manager.subscribe(self._server_host, self._color_port, request_bgr=self._request_bgr)
        # No-frame watchdog: edge-triggered, so a steady outage logs exactly once
        # (and recovery once). Pure comparisons — no blocking, no network, no scan.
        now = time.perf_counter()
        if frame.jpg is not None:
            self._last_frame_ts = now
            if self._stalled:
                self._stalled = False
                logger_mp.info(f" 📷 Camera {self._camera_topic!r:<22} frames resumed.")
        elif not self._stalled and now - self._last_frame_ts > STALL_SECONDS:
            self._stalled = True
            logger_mp.warning(f" 📷 Camera {self._camera_topic!r:<22} no frames for {STALL_SECONDS:g}s "
                              f"@ {self._server_host}:{self._color_port} — is the server running and this port correct?")
        if self._depth_port is not None:
            frame.depth = self._subscriber_manager.subscribe(self._server_host, self._depth_port, transform=DepthPacket.decode).depth
        return frame

    def close(self):
        if self._closed:
            return
        self._closed = True
        self._subscriber_manager.close()
        with type(self)._instances_lock:
            type(self)._instances.pop(self._camera_topic, None)
        logger_mp.info(f" 📷 Camera {self._camera_topic!r:<22} closed.")


# ========================================================
# TeleImageClient
# ========================================================

def main():
    logger_mp.info(f"[Teleimager] TeleImager v{__version__}\n{PLATFORM}")

    # command line args
    import argparse
    parser = argparse.ArgumentParser()
    parser.add_argument('--host', type=str, default='192.168.123.164', help='IP address of image server')
    args = parser.parse_args()

    try:
        import cv2
    except ImportError:
        logger_mp.error(
            "[Teleimager] The teleimager-client viewer needs opencv. Install it with:\n"
            "    pip install \"teleimager[viewer]\""
        )
        return

    # Request the server config once (network-first, cached to local on success).
    camera_config, from_server = TeleImageClient.scan(server_host=args.host)
    if not from_server:
        logger_mp.error(f"[Teleimager] teleimager-server @ {args.host}:{60000} is unreachable. Check the server and retry.")
        return
    logger_mp.debug(f"[Teleimager] Camera config loaded: {camera_config}")

    clients = {}
    for topic, cfg in camera_config.items():
        if not cfg.get('enable_color_zmq'):
            continue
        clients[topic] = TeleImageClient(topic,
                                         server_host=args.host,
                                         color_port=cfg.get('color_zmq_port'),
                                         request_bgr=True,
                                         depth_port=cfg.get('depth_zmq_port'))
    if not clients:
        logger_mp.warning("[Teleimager] No ZMQ-enabled cameras to stream.")
        return

    running = True
    try:
        while running:
            for topic, client in clients.items():
                frame = client.get_frame()
                if frame.bgr is not None:
                    cv2.putText(frame.bgr, f"fps: {frame.fps:.1f}", (10, 30), cv2.FONT_HERSHEY_SIMPLEX, 1, (0, 255, 0), 2)
                    cv2.imshow(topic, frame.bgr)
                if frame.depth is not None:
                    meters = frame.depth.depth.astype(np.float32) * frame.depth.depth_scale
                    # 0-5 m maps to the full colormap
                    vis = cv2.applyColorMap(np.clip(meters * (255.0 / 5.0), 0, 255).astype(np.uint8), cv2.COLORMAP_JET)
                    vis[frame.depth.depth == 0] = 0  # invalid pixels
                    cv2.putText(vis, f"fps: {frame.fps:.1f}", (10, 30), cv2.FONT_HERSHEY_SIMPLEX, 1, (0, 255, 0), 2)
                    cv2.imshow(f"{topic}_depth", vis)

            if cv2.waitKey(1) & 0xFF == ord('q'):
                running = False
            # Small delay to prevent excessive CPU usage
            time.sleep(0.002)
    finally:
        for client in clients.values():
            client.close()
        cv2.destroyAllWindows()


if __name__ == "__main__":
    main()
