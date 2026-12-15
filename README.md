<div align="center">
  <img src="teleimager_logo.png" alt="Teleimager Logo" width="100%">
  <a href="https://www.unitree.com/" target="_blank">
    <img src="src/teleimager/unitree_logo.svg" alt="Unitree LOGO" width="15%">
  </a>
  <p align="center">
    <a> English </a> | <a href="README_zh-CN.md">中文</a>
  </p>
  <p align="center">
    <a href="https://github.com/unitreerobotics/xr_teleoperate/wiki" target="_blank"> <img src="https://img.shields.io/badge/GitHub-Wiki-181717?logo=github" alt="Unitree LOGO"></a> <a href="https://discord.gg/ZwcVwxv5rq" target="_blank"><img src="https://img.shields.io/badge/-Discord-5865F2?style=flat&logo=Discord&logoColor=white" alt="Unitree LOGO"> <a href="https://deepwiki.com/unitreerobotics/teleimager"><img src="https://img.shields.io/badge/Ask-DeepWiki-4B8BBE" alt="Ask DeepWiki"></a> </a>
  </p>
</div>

[**TeleImager**](https://github.com/unitreerobotics/teleimager) is Unitree's image service: a **server** captures video from multiple cameras (UVC, V4L2, GStreamer, RealSense, etc.) and publishes it over the network via **ZeroMQ** or **WebRTC**, while a **client** subscribes and decodes those streams. It powers the teleoperation video pipeline of [xr_teleoperate](https://github.com/unitreerobotics/xr_teleoperate).

## ✨ Features

- 📸 Multiple UVC / V4L2 / GStreamer / Intel RealSense cameras
- 📢 Publish frames over **ZeroMQ PUB-SUB** (high quality, LAN) and **WebRTC** (low latency, browser)
- 🌊 Publish RealSense depth aligned to color over ZeroMQ (zstd-compressed z16)
- 💬 Serve image-config commands over **ZeroMQ REQ-REP**
- 🆔 Five camera identifiers: physical path, serial number, bcd_device, vid_pid, video path
- ⚙️ Configurable resolution and frame rate
- 🚀 Efficient frame handoff via a triple ring buffer

---

## 1. 📦 Installation

TeleImager has **two roles** — install only what you need:

| Role | What it does | Where it runs |
|------|--------------|---------------|
| **Client** | Subscribes and decodes streams (teleoperation, data recording, your own CV code) | Workstation / robot host |
| **Server** | Captures from cameras and publishes over ZMQ/WebRTC | The robot/device the cameras are plugged into |

### 1.0 System prerequisite (both roles)

Both roles do JPEG encode/decode through **PyTurboJPEG**, a ctypes binding that loads the system library **libjpeg-turbo (3.0+ required)** at import. pip cannot install this native library — do it once per machine. Pick one:

**Method 1 — Conda (recommended, cross-platform)**

```bash
conda install -c conda-forge libjpeg-turbo
```

**Method 2 — Homebrew (macOS)**

```bash
brew install jpeg-turbo
```

<details>
<summary><b>Method 3 — Build from source (Ubuntu/Debian)</b></summary>

```bash
git clone https://github.com/libjpeg-turbo/libjpeg-turbo.git
cd libjpeg-turbo && mkdir build && cd build
cmake -DCMAKE_INSTALL_PREFIX=/opt/libjpeg-turbo ..
make -j$(nproc) && sudo make install
echo 'export LD_LIBRARY_PATH=/opt/libjpeg-turbo/lib64:$LD_LIBRARY_PATH' >> ~/.bashrc
source ~/.bashrc
```

</details>

> ⚠️ Do **not** install the PyPI package named `turbojpeg` — it is a different, incompatible library. This project uses `PyTurboJPEG` (already pulled in by `pip install teleimager`).
> Ubuntu's `sudo apt install libturbojpeg` is often older than 3.0, so it's not recommended. If the library is missing, TeleImager raises a detailed install hint equivalent to the above on first import.

### 1.1 Environment (conda)

```bash
# Install Miniconda (skip if already installed). Use the aarch64 installer on Jetson/ARM.
mkdir -p ~/miniconda3
wget https://repo.anaconda.com/miniconda/Miniconda3-latest-Linux-x86_64.sh -O ~/miniconda3/miniconda.sh
bash ~/miniconda3/miniconda.sh -b -u -p ~/miniconda3 && rm ~/miniconda3/miniconda.sh
source ~/miniconda3/bin/activate && conda init --all

# Create and activate the project environment
conda create -n teleimager python=3.10 -y
conda activate teleimager
```

### 1.2 Client install

| You need | Command |
|----------|---------|
| **Headless** — subscribe ZMQ → BGR `ndarray` (feed your own code) | `pip install teleimager` |
| **+ Viewer** — on-screen OpenCV windows | `pip install "teleimager[viewer]"` |

> The viewer pulls in `opencv-python`.

### 1.3 Server install

Pick the driver(s) for your cameras, run one install command, then add certificates at the end if you use WebRTC.

#### 1.3.1 Choose your backend (camera driver)

A *backend* is the capture driver TeleImager uses to talk to a camera. They're lazily loaded, so unused ones cost nothing; start from the base (V4L2 + WebRTC) and stack on what you have:

| Backend (camera driver) | pip extra | Notes |
|---------|-----------|-------|
| Base (V4L2) | `[server]` | Needs `v4l2-ctl`: `sudo apt install -y v4l-utils` |
| + UVC | `[uvc]` | Needs USB access — run `sudo "$(which teleimager-server)" --setup-permissions` once; the wheel already bundles `libturbojpeg` and `libusb`, no apt needed |
| + RealSense | `[realsense]` | Add `[depth]` (zstandard) to publish depth |
| + Everything (except GStreamer) | `[all]` | Equivalent to UVC + RealSense + depth |
| + GStreamer | no pip package | PyGObject + system plugins — see the note under this table |

> `driver_type: gstreamer` is the one backend with no pip extra: PyGObject must match your interpreter, GStreamer comes from the system.
>
> ```bash
> conda install -c conda-forge pygobject   # the env from 1.1 — apt's python3-gi serves the system python instead
> sudo apt install gir1.2-gstreamer-1.0 gir1.2-gst-plugins-base-1.0 gstreamer1.0-plugins-base gstreamer1.0-plugins-good
> ```
>
> Add `gstreamer1.0-libav` if your pipeline decodes H.264/H.265 (`avdec_h264`), and `gstreamer1.0-plugins-bad` for hardware decoders; `v4l2src` and MJPG-over-RTP need only base + good. Confirm with `python -c "import gi; gi.require_version('Gst','1.0'); from gi.repository import Gst; print(Gst.version_string())"`.
>
> **What it is for.** An ordinary USB camera is best served by V4L2 or UVC — start there. GStreamer is the way in for cameras those two cannot reach: GMSL2 / MIPI modules on embedded boards (`nvarguscamerasrc` and friends), and network cameras (`udpsrc`, RTSP). That is why this backend takes a whole `gst-launch` pipeline string instead of a device path.
>
> TeleImager pulls JPEG out of the appsink — the ZMQ publisher forwards those encoded bytes untouched, and only WebRTC decodes them — so the pipeline must end in JPEG: `... ! image/jpeg ! appsink name=sink`. A source that already emits JPEG (MJPG from `v4l2src`, a JPEG RTP stream) needs nothing more; a raw one needs `videoconvert ! jpegenc` (or a hardware encoder such as `nvjpegenc`) in front of the appsink.

#### 1.3.2 Install

Pick your backend (swap the `[server]` below for the matching extra), then choose one of two ways to install:

```bash
# Option 1 — from source (recommended)
git clone https://github.com/unitreerobotics/teleimager.git
cd teleimager
pip install -e ".[server]"        # e.g. ".[uvc]", ".[all]"

# Option 2 — from PyPI
pip install "teleimager[server]"  # e.g. "teleimager[uvc]", "teleimager[all]"
```

#### 1.3.3 Grant camera access (UVC only)

V4L2 works out of the box: `/dev/video*` gets a logind ACL. USB video class does not — its node stays root-owned, so `libusb_open()` on `/dev/bus/usb/...` fails with EACCES. Run once (it writes a udev rule and a sudoers entry, and adds you to `video`):

```bash
sudo "$(which teleimager-server)" --setup-permissions   # $(which ...) survives sudo's secure_path
```

Skip it and the server says so when it starts, printing the same command. Afterwards a desktop session can use UVC cameras at once; an SSH session needs a reconnect to get the `video` group.

#### 1.3.3 Configure TLS certificates (WebRTC only)

See the [CA guide](https://github.com/unitreerobotics/xr_teleoperate/wiki/CA) for details. Or generate a self-signed pair quickly with openssl:

```bash
# Generate a self-signed cert valid for 365 days (cert.pem / key.pem)
openssl req -x509 -newkey rsa:2048 -nodes -days 365 -keyout key.pem -out cert.pem -subj "/CN=teleimager"
```

Then let TeleImager find it, one of two ways:

```bash
# Option A — default config dir (recommended, same dir as the server yaml)
mkdir -p ~/.config/teleimager/
cp cert.pem key.pem ~/.config/teleimager/

# Option B — point at any path on the CLI
teleimager-server --cert /path/to/cert.pem --key /path/to/key.pem
```

---

## 2. 🚀 Running the Server

### 2.1 Discover connected cameras

Scan with the backend flags matching the cameras you have (`--uvc`, `--v4l2`, `--gst`, `--rs` — combine freely):

```bash
teleimager-server --cf --uvc --v4l2        # add --rs for RealSense, --gst for GStreamer
```

Example output:

```text
[Teleimager] 🎯 Camera Finder Report
├─ UVCCamera (3 found)   [driver_type: uvc]
│  ├─ 📷 USB HDR Camera (Generic)
│  │  ├─ physical_path : /sys/devices/pci0000:00/0000:00:14.0/usb1/1-3/1-3.1/1-3.1:1.0
│  │  ├─ serial_number : 200901010001
│  │  ├─ bcdDevice     : 0200           (USB device release number)
│  │  ├─ vid : pid     : 1e45:2050      (VendorID : ProductID)
│  │  ├─ video_id      : 0              (/dev/video0)
│  │  └─ modes (MJPG)  [width x height @ fps]:
│  │     ├─ 320x240 @ [30, 60]
│  │
│  │     └─ 1920x1080 @ [30, 60]
│  ├─ 📷 Abham Image (HHWei Technology Co., Ltd.)
│  │  ├─ physical_path : /sys/devices/pci0000:00/0000:00:14.0/usb1/1-1/1-1:1.0
│  │  ├─ serial_number : HHW001
│  │  ├─ bcdDevice     : 0200           (USB device release number)
│  │  ├─ vid : pid     : 1c45:6200      (VendorID : ProductID)
│  │  ├─ video_id      : 10             (/dev/video10)
│  │  └─ modes (MJPG)  [width x height @ fps]:
│  │     ├─ 640x480 @ [5, 10, 15, 20, 25, 30]
│  │     ...
│  │     └─ 2688x1520 @ [5, 10, 15, 20, 25, 30]
│  └─ 📷 Cherry Dual Camera (DECXIN)
│     ├─ physical_path : /sys/devices/pci0000:00/0000:00:14.0/usb1/1-3/1-3.2/1-3.2:1.0
│     ├─ serial_number : 01.00.00
│     ├─ bcdDevice     : 0217           (USB device release number)
│     ├─ vid : pid     : 1bcf:2d4f      (VendorID : ProductID)
│     ├─ video_id      : 2              (/dev/video2)
│     └─ modes (MJPG)  [width x height @ fps]:
│        ├─ 320x232 @ [10, 15, 20, 25, 30, 60, 120]
│        ├─ 640x240 @ [10, 15, 20, 25, 30, 60, 120]
│        ├─ 800x592 @ [10, 15, 20, 25, 30, 60, 120]
│        ├─ 800x600 @ [10, 15, 20, 25, 30, 60, 120]
│        ├─ 1280x480 @ [10, 15, 20, 25, 30, 60, 120]
|        ...
│        └─ 3200x1296 @ [10, 15, 20, 25, 30, 60]
└─ V4L2Camera (4 found)   [driver_type: v4l2]
   ├─ 📷 USB HDR Camera (Generic)
   │  ├─ physical_path : /sys/devices/pci0000:00/0000:00:14.0/usb1/1-3/1-3.1/1-3.1:1.0
   │  ├─ serial_number : 200901010001
   │  ├─ bcdDevice     : 0200           (USB device release number)
   │  ├─ vid : pid     : 1e45:2050      (VendorID : ProductID)
   │  ├─ video_id      : 0              (/dev/video0)
   │  └─ modes  [width x height @ fps]:
   │     ├─ MJPG   1920x1080 @ [60.0, 30.0]
   ...
   │     └─ YUYV   640x480 @ [30.0]
   ├─ 📷 Abham Image (HHWei Technology Co., Ltd.)
   │  ├─ physical_path : /sys/devices/pci0000:00/0000:00:14.0/usb1/1-1/1-1:1.0
   │  ├─ serial_number : HHW001
   │  ├─ bcdDevice     : 0200           (USB device release number)
   │  ├─ vid : pid     : 1c45:6200      (VendorID : ProductID)
   │  ├─ video_id      : 10             (/dev/video10)
   │  └─ modes  [width x height @ fps]:
   │     ├─ MJPG   2688x1520 @ [30.0, 25.0, 20.0, 15.0, 10.0, 5.0]
   ...
   │     └─ YUYV   640x480 @ [30.0]
   ├─ 📷 Cherry Dual Camera (DECXIN)
   │  ├─ physical_path : /sys/devices/pci0000:00/0000:00:14.0/usb1/1-3/1-3.2/1-3.2:1.0
   │  ├─ serial_number : 01.00.00
   │  ├─ bcdDevice     : 0217           (USB device release number)
   │  ├─ vid : pid     : 1bcf:2d4f      (VendorID : ProductID)
   │  ├─ video_id      : 2              (/dev/video2)
   │  └─ modes  [width x height @ fps]:
   │     ├─ MJPG   3200x1296 @ [60.0, 30.0, 25.0, 20.0, 15.0, 10.0]
   ...
   │     ├─ YUYV   640x240 @ [60.0, 30.0, 25.0, 20.0, 15.0, 10.0]
   │     └─ YUYV   320x232 @ [120.0, 60.0, 30.0, 25.0, 20.0, 15.0, 10.0]
   └─ 📷 Intel(R) RealSense(TM) Depth Camera 435i (Intel(R) RealSense(TM) Depth Camera 435i)
      ├─ physical_path : /sys/devices/pci0000:00/0000:00:14.0/usb1/1-11/1-11.2/1-11.2:1.3
      ├─ serial_number : (none)
      ├─ bcdDevice     : 50d0           (USB device release number)
      ├─ vid : pid     : 8086:0b3a      (VendorID : ProductID)
      ├─ video_id      : 8              (/dev/video8)
      └─ modes  [width x height @ fps]:
         ├─ YUYV   424x240 @ [60.0, 30.0, 15.0, 6.0]
         ├─ YUYV   640x480 @ [30.0, 15.0, 6.0]
         ├─ YUYV   1280x720 @ [15.0, 10.0, 6.0]
         └─ YUYV   1920x1080 @ [8.0]
```

### 2.2 Start the server

Create a server YAML matching the Camera Finder Report from section 2.1; output settings and field comments are in [streaming_config.yaml](streaming_config.yaml). For a mono RealSense head without wrists, save this example next to that file and replace the device serial:

```yaml
streaming: streaming_config.yaml
camera:
  head_mono_camera:
    driver_type: realsense
    image_shape: [480, 640]
    binocular: false
    fps: 30
    serial_number: "YOUR_SERIAL_NUMBER"
    enable_depth_zmq: false
```

Each camera selects its capture driver with `driver_type` (`uvc`, `v4l2`, `realsense`, `gstreamer`, `rtp` or `isaacsim`; default `uvc`) and its outputs with these keys; a camera opens only when one of its outputs, or the App stream, needs it:

| Key | Meaning |
| --- | --- |
| `enable_color_zmq` / `color_zmq_port` | Publish the color stream as JPEG over ZMQ on this port |
| `enable_depth_zmq` / `depth_zmq_port` | RealSense only: capture depth aligned to color and publish it on this port; needs `teleimager[depth]` |
| `enable_webrtc` / `webrtc_port` / `webrtc_codec` | Serve the color stream over WebRTC (`h264` or `vp8`) |

An enabled output without its port is an error. With a streaming file, `zmq.ports`, `zmq.depth_ports` and `webrtc.ports` supply the ports and enable the listed topics, while `enable_depth_zmq` stays in the capture mapping. The pre-2.1 keys `type`, `enable_zmq`, `zmq_port` and `enable_depth` are rejected with an error naming the new key. Every output publishes a frame when the camera delivers one; there is no fixed-rate timer, so a camera that stops sends nothing instead of repeating its last frame.

A depth message is a 12-byte header (little-endian `uint32` color frame number, `uint16` width, `uint16` height, `float32` depth scale in meters per unit) followed by the zstd-compressed row-major `uint16` depth image. Depth and color share `fps`; if RealSense rejects the pair ("cannot stream together"), lower `fps` — the error suggests 45 fps or lower.

Select the server YAML explicitly:

```bash
teleimager-server --config /path/to/server.yaml
```

Alternatively, use `TELEIMAGER_CONFIG=/path/to/server.yaml teleimager-server`. `--config` takes precedence over the environment variable. Startup fails with a clear error when neither is supplied; no server configuration is generated or read implicitly. Camera discovery (`--cf`) and permission setup (`--setup-permissions`) do not require a server configuration. The server logs its version (`TeleImager v2.1.0+robotree.5 on Linux x86_64`) at start.

Useful flags: `--streaming-config <path>` selects streaming settings; `--no-affinity` skips CPU-core pinning; `--isaacsim` reads frames from shared memory. TLS certificates still default to `~/.config/teleimager/cert.pem` and `key.pem`, and the client retains its last successful configuration cache.

### 2.3 Auto-start on boot

Once everything is verified, you can install it as a systemd service so it starts with the machine:

```bash
sudo "$(which teleimager-server)" --setup-service --config /path/to/server.yaml
```

It writes `teleimager.service` to `/etc/systemd/system`, pins it to the interpreter that ran the command and to your account (via `$SUDO_USER`), and enables it right away. The unit starts the server with `--config` set to the absolute path of that file, plus `--streaming-config`, `--cert` and `--key` when you pass them; `--config` is required. Edit the server YAML, then `sudo systemctl restart teleimager.service`. From a root shell (`sudo su -`), add `--user <name>` since `$SUDO_USER` is unset there.

Manage it with `systemctl status / restart / stop / disable teleimager.service`, and follow its log output with `journalctl -u teleimager.service -f`.

---

## 3. 📺 Running the Client

### 3.1 Over ZMQ

With the server running, start the client on another terminal (or machine), pointing at the server's IP:

```bash
teleimager-client --host 192.168.123.164        # default: 192.168.123.164
```

Each camera stream opens in its own OpenCV window (requires `teleimager[viewer]`).

For headless subscription, follow the `# public api` of `TeleImageClient` in [`client.py`](src/teleimager/client.py) and subscribe from your own code. Pass `depth_port` to also receive depth:

```python
from teleimager.client import TeleImageClient

head = TeleImageClient("head_mono_camera", server_host="192.168.123.164",
                       color_port=55560, depth_port=56001, request_bgr=True)
frame = head.get_frame()
if frame.depth is not None:
    meters = frame.depth.depth * frame.depth.depth_scale  # uint16 [H, W] aligned to color
    color_frame_no = frame.depth.frame_no
```

`frame.depth` is a `DepthPacket` (also importable from `teleimager.client`) or `None`; its `compressed` attribute holds the received zstd payload, so the depth can be stored without compressing it again. The viewer shows depth in a second window, colored over 0–5 m.

### 3.2 Over WebRTC

Open the server's WebRTC page in a browser and click the **start** button in the center of the page:

```text
https://<host_ip>:<webrtc_port>        # e.g. https://192.168.123.164:60001
```

---

## 4. 🧠 Design Principles

### 4.1 Why five camera identifiers?

With several cameras connected at once, the system needs a reliable way to tell them apart. TeleImager supports five identifiers, resolved in priority order:

`physical_path > serial_number > bcd_device > vid_pid > video_id`

Each has trade-offs, and manufacturers use these fields inconsistently — a field's "standard meaning" in the USB spec often differs from the value the vendor's firmware actually writes. The table below reflects real-world behavior.

| Identifier | What it is | 🎯 Strength | ⚠️ Weakness |
|------------|-----------|------------|-------------|
| **physical_path** | Kernel-assigned USB topology path — which physical port it's plugged into | Stable while the port is unchanged; independent of firmware; ideal for fixed rigs (head + wrists) | Must update config if moved to another port |
| **serial_number** | String in the USB descriptor, meant to be unique per unit | Portable across ports; the canonical per-unit device ID | Cheap cameras may share it, leave it empty, or malform it |
| **bcd_device** | BCD firmware-revision number; some vendors vary it per unit | Hardcoded in firmware, survives reboots and port changes; can act as a serial number when the vendor intends it | Often identical across all units of a model |
| **vid_pid** | 16-bit vendor:product IDs | Very stable; distinguishes models at a glance | Same-model units usually share one vid_pid |
| **video_id** → `/dev/videoX` | Kernel-enumerated V4L2 node number | Simplest: just fill in the number `X` | Changes with plug order / reboot / enumeration — unreliable with more than one camera |

> The granularity of `bcd_device` and `vid_pid` is entirely up to the vendor. Always run `teleimager-server --cf` to see the actual values before choosing a field.

### 4.2 Why two transport methods?

The server serves two purposes with different latency/bandwidth needs:

- **ZeroMQ PUB–SUB** — transport over LAN. High-quality frames, low overhead, high throughput, low latency without sacrificing quality. Best for **recording training data**.
- **WebRTC** — **real-time preview**, VR teleoperation, UI debugging. Low latency with adaptive bitrate, H.264 (default) / VP8, compatible with browsers and VR devices.

### 4.3 Triple ring buffer benefits

- **No tearing** — read and write never touch the same slot, so the reader never reads a half-written frame.
- **Always fresh** — unlike a FIFO queue, stale frames are overwritten, so the reader always gets the newest frame. Critical for real-time use.

---

## 5. 🧐 FAQ

1. **Serial number / other fields show `unknown` in `--cf` output?**
Some cameras need elevated permissions to expose full hardware metadata. Try:

```bash
sudo $(which teleimager-server) --cf --uvc
```

**Server reports `No module named 'psutil'` on start?**
`psutil` (used for optional CPU-affinity tuning) ships with `teleimager[server]`. If a partial install left it missing, add it with `pip install psutil`, or reinstall via `pip install -e ".[server]"`. Missing it now only logs a warning and skips the optimization instead of crashing.

---

## 6. 🙏 Acknowledgement

Some code references: https://github.com/ARCLab-MIT/beavr-bot

## RoboTree integration

Version `2.1.0+robotree.7`, based on public TeleImager 2.1.0, source commit `19fdf9329a82c13860da0a7dbfe3ce749f940456`. Not taken from it: dual-RGB RealSense cameras (`sensors_config_mode`, binocular RealSense, the `all_config_modes` finder report), the removal of IsaacSim, and the automatic creation of a default server configuration.

- `camera.<topic>.driver_type: rtp` receives one RTP/JPEG or RTP/H264 stream per instance. `rtp_port` selects its UDP port and `source_host` filters sender IPs. Eyes publish and recover independently, without pairing or concatenation; expired frames stop publishing.
- Top-level `app_stream` (the `tcp` block of the streaming file) provides RoboTree App H264/TCP streaming. Every camera of the robot is a source the App offers: each eye of a stereo head is a source of its own, `head_left` and `head_right`, and a mono head is the `head` source. A window view shows its camera alone; the immersive view shows both eyes side by side. Control defaults to port `13579`; image connections use the address and port requested by the App; see App stream protocol below.
- The App stream reads its own BGR and display buffers; BGR decoding follows the active request, so only the cameras it shows decode and none decode without a request. WebRTC has a separate buffer of video frames, filled only while a browser is connected. A window keeps the last frame of a camera that stalls and shows a placeholder until its first frame; the immersive view replaces a missing or stale eye with a placeholder. `teleimager.client.TeleImageClient` matches the public client.
- A camera that fails to open, gives no first frame within 5 s, or fails while running stops alone with one error in the log; the other cameras keep publishing and the server keeps running, unlike the public server, which stops on a camera error. ZMQ (color and depth) and WebRTC publish each frame when it arrives, so a stopped camera sends nothing and clients see no frame rather than a frozen one; each output logs one warning per stall. `GET_DATA` still returns the whole configuration.
- RealSense depth: a capture with `enable_depth_zmq: true` publishes depth aligned to color on the topic's `zmq.depth_ports` entry; a captured depth topic without one is a configuration error, and `zmq.enabled: false` turns color and depth off. `DepthPacket.decode()` keeps the received zstd payload as `compressed` (`None` for packets built locally), so a recorder can store it without compressing again.
- Camera discovery no longer streams from a device, so a camera that sends nothing in its default mode cannot block startup. UVC discovery (`driver_type: uvc` and `--cf --uvc`) reads each node's capture formats with `VIDIOC_ENUM_FMT` and counts a node as a colour camera when it lists a format such as MJPG, YUYV, NV12 or H264; infrared, depth and metadata nodes are skipped. V4L2 discovery keeps nodes whose `v4l2-ctl` output advertises capture and lists formats, without reading a packet. `UVCCamera._list_mjpeg_modes()` lists a node's MJPEG sizes and whole frame rates the same way (`VIDIOC_ENUM_FRAMESIZES`, `VIDIOC_ENUM_FRAMEINTERVALS`). `teleimager.camera_finder.find_usb_cameras()` returns this computer's USB cameras as `UsbCamera` records without streaming: one UVC camera per USB interface in USB-port order, with `driver_type`, `name`, `serial_number`, `physical_path`, `video_path` and the `mjpeg_modes` this backend can open, then the RealSense cameras the SDK lists, with their model name, when `pyrealsense2` is installed. `read_brightness()` measures a UVC camera's frame brightness through its video node. RoboTree's hardware wizard uses both.
- The UVC driver is reloaded at start (and before `--cf` scans) only when a UVC camera has no driver bound, which is what a process that ended without closing libuvc leaves behind; the public server reloads it every time. Without root or `sudo`, as in a container, the reload is skipped with a hint to bind the camera on the host, and a missing driver is reported only when `/lib/modules/<kernel>` is visible and holds no `uvcvideo` module.
- A head camera whose settings set `rectify_immersive: true` and carry a `calibration` (the unit's `views` and `T_right_from_left`, written by RoboTree from the robot's calibration file; see `teleimager.rectification`) shows the immersive view rectified: undistorted, both eyes turned onto the common baseline so their rows match, each eye a pinhole view `eye_fov` degrees across with its principal point at the center. The head role picks the eye: `head_left` the left view, `head_right` the right, a binocular `head_stereo` both halves, `head_mono` the mono view. Remap tables are built once for each frame size and display size and replace the fit to the eye size; ZMQ, WebRTC and recordings stay as captured. Leave `rectify_immersive` out for a source that already delivers rectified eyes; such a camera with a calibration logs `rectify_immersive is off`, and a rectifying camera without a calibration logs `has no calibration`; both show the image as before.

`app_stream.head_topics` maps the `head_mono`, `head_stereo`, `head_left`, and `head_right` roles to topic names. The roles select one head source: a mono head, a side-by-side stereo head split only when its capture sets `binocular: true`, or independent eyes. A stereo head is offered as the `head_left` and `head_right` sources, each eye alone: the halves of a binocular frame or the independent eye topics. A mono head is the `head` source and shows its one eye twice in the immersive view. Every other camera of the server configuration is offered as its own source named by its topic, so a new sensor needs no entry here. Every declared topic has a distinct ZMQ and WebRTC port; depth ports are distinct from all color ports. All combinations share `streaming_config.yaml`.

Shared output settings are documented in [streaming_config.yaml](streaming_config.yaml). Each RoboTree experiment stores its inputs in inline `robot.drivers.teleimager.camera_streams[].camera_config` mappings without publishing settings. The experiment explicitly selects `streaming_config.yaml` through `streaming_config`. This shared file declares peer `zmq`, `tcp`, and `webrtc` blocks with enable flags, codecs, and output settings; `zmq.ports` sets `enable_color_zmq` and `color_zmq_port`, `zmq.depth_ports` sets `depth_zmq_port`. Runtime uses only ZMQ for validation and identity; Docker applies all outputs. Use `--streaming-config` or the temporary override `TELEIMAGER_STREAMING_CONFIG`. Camera mappings explicitly declare inputs in `camera_config`; directory and stream names do not imply capture parameters. TCP frame size, FPS, bitrate, and encoder options come from the streaming file; the App supplies a receiving endpoint. `width` and `height` are the window size used until the requested camera reports its own shape; the geometry then comes from the `RTSI` message. `python -B docker/onboard/service.py print-config` exports effective static settings without opening devices.

### App stream protocol

Control packets on TCP `13579` carry a 4-byte big-endian packet length, then a little-endian length-prefixed command and payload. Video messages on the App's port carry a 4-byte big-endian length and a payload.

| Command | Version | Payload | Server action |
| --- | --- | --- | --- |
| `OPEN_STREAM` | 4 | JSON: `version: 4`, `request_id`, `stream_name`, `render_mode` (`immersive` or `window`), `source` (`head_left` or `head_right` for one eye of a stereo head, `head` for a mono head, or a camera topic; empty asks for the first camera), `host`, `port`, `decoders` (`{codec: {max_width, max_height}}`) | Chooses the coded frame for the request and opens a new video connection that starts with an `RTSI` message |
| `REQUEST_KEYFRAME` | 4 | JSON: `request_id` | Forces an IDR frame for the matching request, at most every 0.5 s |
| `CLOSE_CAMERA` | 4 | Empty | Stops the stream |

A window view with an empty source, or with a source the server does not offer (the App learns the camera list from the first stream, and a camera can drop out across a restart), shows the first camera of the list; the `RTSI` message names the camera it shows. The server ignores the immersive view of a robot without a head source, and any request while no camera is open, logging a warning and leaving the current stream as it is.

- **Window view:** the requested camera alone, scaled down to the decoder limits with its aspect ratio kept, never enlarged, both sides rounded down to 16-pixel blocks; the `bitrate` budget. Until the camera reports its own shape, `width` × `height` from the streaming file is used. A window view names no eye regions, so the App asks for the immersive view to get both eyes.
- **Immersive view:** `stereo` layout with `head_left` and `head_right` side by side. Each eye is the smallest of the decoded head eye, `eye_shape`, and half the decoder's `max_width` by its `max_height`, rounded down to multiples of 16; the budget is `max_bitrate`. An H2 PC1 source of 2064×1552 gives 1280×960 per eye and a 2560×960 frame. Immersive frames come from the cameras' display buffers: RTP cameras fit or rectify each decoded frame to the eye size in their own thread, independent of `image_shape`; other backends supply their BGR output at `image_shape`, rectified when calibrated. ZMQ, WebRTC, and recordings keep `image_shape`.
- **`RTSI` message:** the first message of every video connection, `RTSI` followed by UTF-8 JSON with `version`, `request_id`, `codec`, `width`, `height`, `fps`, `bitrate`, `layout` (`single` or `stereo`), `source`, `cameras` (the sources the App offers, in display order), and `rects` (`{role: [x, y, width, height]}`, top-left origin); a window view lists its source as the one role. Length-prefixed H264 packets follow.
- **Pacing:** the immersive view and a mono `head` window are composed when every head camera has a newer capture, or 10 ms after the first one did; without new captures a frame still goes out every 0.5 s, with placeholders for eyes silent for 2 s. Any other source, one eye of a stereo head included, is sent at the stream frame rate and keeps its last frame while it stalls.
- **Rate control:** a frame is skipped before encoding while the previous one is unsent or the socket is not writable. Sustained skips multiply the target by 0.75 at most every 2 s; after 4 s without skips the target rises by 1.1× every 2 s, within [`min_bitrate`, budget]. A connection is reopened only after 5 s without send progress. `TCP_NOTSENT_LOWAT` keeps about one frame unsent in the kernel.
- **Encoder:** libx264 with `preset`, `tune`, and `threads`. With `intra_refresh: true` there are no periodic IDR frames and `gop_length` is the refresh period. `maxrate` is the budget and the VBV buffer is the budget × `vbv_seconds`.
- **Statistics:** every 5 s the server logs `[App Stream] target=…Mbps sent=…Mbps unsent=…B encoded=… skipped=… encode_p95=…ms`; requests log `Requested immersive stream #N: stereo 2560x960@30fps up to 20.0 Mbps to <host>:<port>.` and connections `H264 stream connected to <host>:<port> (stereo 2560x960).`

These fields of the `tcp` block are optional and validated when present:

| Field | Default | Meaning |
| --- | --- | --- |
| `eye_shape` | `[960, 1280]` | Upper limit of one immersive eye, `[height, width]`, multiples of 16 |
| `eye_fov` | `110` | Horizontal field of view in degrees of a rectified immersive eye (`rectify_immersive: true` with a calibration), in (0, 180); one value for every robot keeps one angular scale |
| `max_bitrate` | `20000000` | Immersive budget in bit/s |
| `min_bitrate` | `4000000` | Floor of bitrate adaptation; must not exceed `max_bitrate` |
| `vbv_seconds` | `0.04` | Rate-control buffer in seconds, in (0, 2] |
| `intra_refresh` | `true` | Intra refresh instead of periodic IDR frames |
| `codecs` | `[h264]` | Encoders offered to the App in preference order; only `h264` |

`streaming_config.yaml` now sets `preset: superfast` (was `ultrafast`), `threads: 4` (was 1), and `gop_length: 60` (was 30); `bitrate` is the window-view budget. `teleimager-server` pins itself to CPU cores 0–2 unless started with `--no-affinity`.

The custom RTP/App paths require OpenCV (the existing `[viewer]` extra). RTP/JPEG also requires `gst-launch-1.0` and the `rtpjitterbuffer`, `rtpjpegdepay`, and `jpegparse` plugins; it does not use the generic GStreamer backend's Python GI binding.

### Source layout

`server.py` provides `TeleImageServer` and the server CLI; `client.py` provides `TeleImageClient` and the client CLI. `TeleImage`, `DepthPacket` and `TripleRingBuffer` live in `teleimager.frame`; `teleimager.client` also exports `TeleImage` and `DepthPacket`, as the public client does. Import transport classes from their modules under `teleimager.transport`; the server module does not re-export them. Existing console commands remain available.

Named camera `profiles`, the `read_config(profile=...)` argument, and per-camera `{config, profile}` selections are not supported. Use a complete native camera mapping or a plain relative YAML reference. RoboTree keeps its capture mapping inline in `camera_config` and exports native server settings. Client caching, protocol recovery, and supported camera backends remain available.

| Module | Responsibility |
| --- | --- |
| `camera/camera.py` and backend modules | Shared capture lifecycle and one implementation per camera backend |
| `camera_finder.py` | Camera discovery: `find_usb_cameras()` as data, `--cf` reports |
| `transport/zmq_publisher.py` | ZMQ publication threads and their manager |
| `transport/zmq_subscriber.py` | ZMQ subscription, FPS monitoring, JPEG decoding and depth packets |
| `transport/zmq_request.py` | Configuration requests, responses and client cache |
| `transport/webrtc.py` | WebRTC publication, encoder settings and browser page |
| `transport/tcp_stream.py` | Robotree App TCP control, protocol version four geometry, H264 streaming and bitrate control |
| `frame.py` | Shared frame data, depth packets and latest-frame buffers |
| `host.py` | Driver reload, permissions, boot service and CPU affinity |

The server imports shared communication directly rather than importing the client module. WebRTC encoder customization is applied when a server is constructed, rather than during module import. The browser logo is loaded as a package resource. App streaming uses `teleimager.transport.tcp_stream.TcpStreamServer`; the previous module path and class name are no longer provided.
