<div align="center">
  <img src="teleimager_logo.png" alt="Teleimager Logo" width="100%">
  <a href="https://www.unitree.com/" target="_blank">
    <img src="src/teleimager/unitree_logo.svg" alt="Unitree LOGO" width="15%">
  </a>
  <p align="center">
    <a href="README.md"> English</a> | <a>中文</a>
  </p>
  <p align="center">
    <a href="https://github.com/unitreerobotics/xr_teleoperate/wiki" target="_blank"> <img src="https://img.shields.io/badge/GitHub-Wiki-181717?logo=github" alt="Unitree LOGO"></a> <a href="https://discord.gg/ZwcVwxv5rq" target="_blank"><img src="https://img.shields.io/badge/-Discord-5865F2?style=flat&logo=Discord&logoColor=white" alt="Unitree LOGO"> <a href="https://deepwiki.com/unitreerobotics/teleimager"><img src="https://img.shields.io/badge/Ask-DeepWiki-4B8BBE" alt="Ask DeepWiki"></a> </a>
  </p>
</div>

[**TeleImager**](https://github.com/unitreerobotics/teleimager) 是宇树（Unitree）的图像服务：**服务端**从多路摄像头（UVC、V4L2、GStreamer、RealSense等）采集视频，并通过 **ZeroMQ** 或 **WebRTC** 发布到网络；**客户端**订阅并解码这些视频流。它为 [xr_teleoperate](https://github.com/unitreerobotics/xr_teleoperate) 提供遥操作视频链路。

## ✨ 特性

- 📸 支持多路 UVC / V4L2 / GStreamer / Intel RealSense 摄像头
- 📢 通过 **ZeroMQ PUB-SUB**（局域网高质量）与 **WebRTC**（低延迟、浏览器）发布视频帧
- 💬 通过 **ZeroMQ REQ-REP** 响应图像配置指令
- 🆔 五种摄像头识别方式：物理路径、序列号、bcd_device、vid_pid、video 路径
- ⚙️ 可配置分辨率与帧率
- 🚀 使用三重环形缓冲区实现高效帧传递
- 🔁 服务端重启或链路断开后自动重连（ZMTP 心跳）

---

## 1. 📦 安装

TeleImager 分为**两种角色**，按需安装即可：

| 角色 | 作用 | 运行位置 |
|------|------|---------|
| **客户端（Client）** | 订阅并解码视频流（遥操作、数据录制、自定义 CV 代码） | 工作站 / 机器人主机 |
| **服务端（Server）** | 从摄像头采集并通过 ZMQ/WebRTC 发布 | 摄像头所连接的机器人设备 |

### 1.0 系统前置依赖（两种角色都需要）

两种角色都通过 **PyTurboJPEG** 做 JPEG 编解码。它是一个 ctypes 绑定，在 import 时加载系统库 **libjpeg-turbo（要求 3.0+）**。这个原生库 pip 无法安装，每台机器安装一次即可。三选一：

**方法 1 —— Conda（推荐，跨平台）**

```bash
conda install -c conda-forge libjpeg-turbo
```

**方法 2 —— Homebrew（macOS）**

```bash
brew install jpeg-turbo
```

<details>
<summary><b>方法 3 —— 从源码编译（Ubuntu/Debian）</b></summary>

```bash
git clone https://github.com/libjpeg-turbo/libjpeg-turbo.git
cd libjpeg-turbo && mkdir build && cd build
cmake -DCMAKE_INSTALL_PREFIX=/opt/libjpeg-turbo ..
make -j$(nproc) && sudo make install
echo 'export LD_LIBRARY_PATH=/opt/libjpeg-turbo/lib64:$LD_LIBRARY_PATH' >> ~/.bashrc
source ~/.bashrc
```

</details>

> ⚠️ **不要**用 PyPI 上那个名为 `turbojpeg` 的包——它是另一个不兼容的库；本项目用的是 `PyTurboJPEG`（已随 `pip install teleimager` 装好）。
> Ubuntu 的 `sudo apt install libturbojpeg` 版本常低于 3.0，因此不推荐。若该库缺失，TeleImager 会在首次 import 时抛出与上面等价的详细安装提示。

### 1.1 环境准备（conda）

```bash
# 安装 Miniconda（已装可跳过）。Jetson/ARM 请用 aarch64 安装包。
mkdir -p ~/miniconda3
wget https://repo.anaconda.com/miniconda/Miniconda3-latest-Linux-x86_64.sh -O ~/miniconda3/miniconda.sh
bash ~/miniconda3/miniconda.sh -b -u -p ~/miniconda3 && rm ~/miniconda3/miniconda.sh
source ~/miniconda3/bin/activate && conda init --all

# 创建并激活项目环境
# 需要 Python 3.11 或 3.12。从 3.10 升级时请新建环境。
conda create -n teleimager python=3.11 -y
conda activate teleimager
```

### 1.2 客户端安装

| 需求 | 命令 |
|------|------|
| **无界面（headless）** —— 订阅 ZMQ → BGR `ndarray`（喂给你自己的代码） | `pip install teleimager` |
| **+ 可视化窗口** —— OpenCV 开窗显示 | `pip install "teleimager[viewer]"` |
| **+ 深度** —— 解码 z16 深度流（zstd） | `pip install "teleimager[depth]"` |

> 可视化会拉入 `opencv-python`

### 1.3 服务端安装

先按需选后端，再执行下面的安装命令（用 WebRTC 的话最后配一次证书）。

#### 1.3.1 选择后端（摄像头驱动）

「后端」就是 TeleImager 采集某类摄像头所用的驱动，按需叠加：

| 后端（摄像头驱动） | pip 选项 | 说明 |
|------|---------|------|
| 基座（V4L2） | `[server]` | 需要 `v4l2-ctl`：`sudo apt install -y v4l-utils` |
| + UVC | `[uvc]` | 需 USB 权限——安装后执行一次 `sudo "$(which teleimager-server)" --setup-permissions`；wheel 已自带 `libturbojpeg`、`libusb`，无需 apt |
| + RealSense | `[realsense]` | 也支持双彩色机型的 2C/3C 模式——见 2.2 |
| + RealSense 深度 | `[depth]` | 增加 `zstandard`；仅在开启 `enable_depth_zmq` 时需要 |
| + 全部（不含 GStreamer） | `[all]` | 等价于 viewer + server + UVC + RealSense + depth |
| + GStreamer | 无 pip 包 | PyGObject + 系统插件——见表格下方的引用块 |

> **Jetson / ARM64**：优先安装 `[server]` 或 `[uvc]`。若 PyPI 没有匹配的 `pyrealsense2` wheel，`[realsense]` 和 `[all]` 会安装失败。使用 RealSense 时，请为当前 Python 环境单独构建匹配设备固件的 librealsense Python 绑定。WebRTC 使用官方 cryptography wheel 时无需升级系统 OpenSSL。

> `driver_type: gstreamer` 是唯一没有 pip extra 的后端：PyGObject 必须跟解释器走，GStreamer 本体来自系统。
>
> ```bash
> conda install -c conda-forge pygobject   # 即 1.1 建的 env；apt 的 python3-gi 只服务系统 python
> sudo apt install gir1.2-gstreamer-1.0 gir1.2-gst-plugins-base-1.0 gstreamer1.0-plugins-base gstreamer1.0-plugins-good
> ```
>
> pipeline 要解 H.264/H.265 再加 `gstreamer1.0-libav`（`avdec_h264`），要硬件解码加 `gstreamer1.0-plugins-bad`；`v4l2src` 和 MJPG-over-RTP 只要 base + good。用 `python -c "import gi; gi.require_version('Gst','1.0'); from gi.repository import Gst; print(Gst.version_string())"` 确认。
>
> **它用来做什么。** 普通 USB 相机用 V4L2 或 UVC 就够了，优先走那两条路。GStreamer 的价值在于接入前两者够不着的相机：嵌入式板上的 GMSL2 / MIPI 模组（如 `nvarguscamerasrc`），以及网络相机（`udpsrc`、RTSP）。这也是该后端接收的是一整条 `gst-launch` pipeline 字符串、而不是设备路径的原因。
>
> TeleImager 从 appsink 取出的是 JPEG——ZMQ 发布端原样转发这些编码字节，只有 WebRTC 才需要解码——所以 pipeline 末端必须输出 JPEG：`... ! image/jpeg ! appsink name=sink`。本身已输出 JPEG 的源（`v4l2src` 的 MJPG、JPEG 的 RTP 流）无需额外处理；输出裸数据的源则要在 appsink 前加 `videoconvert ! jpegenc`（或硬件编码器，如 `nvjpegenc`）。

#### 1.3.2 安装

选好后端（把下面的 `[server]` 换成对应选项），二选一执行安装：

```bash
# 方式一：从源码（推荐）
git clone https://github.com/unitreerobotics/teleimager.git
cd teleimager
pip install -e ".[server]"        # 如 ".[uvc]"、".[all]"

# 方式二：从 PyPI
pip install "teleimager[server]"  # 如 "teleimager[uvc]"、"teleimager[all]"
```

#### 1.3.3 硬件加速（可选）

WebRTC 的 H.264 输出会在启动时自动探测可用的硬件编码器，硬件不可用或失败时自动回退到 libx264：

| 平台 | 优先编码器 |
|---|---|
| Rockchip RK3588 | `h264_rkmpp` → `h264_v4l2m2m` |
| 带 NVENC 的 Jetson | `h264_jetson` → `h264_nvmpi` → `h264_nvv4l2enc` → `h264_nvenc` → `h264_v4l2m2m` |
| Jetson Orin Nano | `h264_v4l2m2m`（可用时）→ `libx264`（无 NVENC） |
| x86 NVIDIA | `h264_nvenc` |
| 回退 | `libx264` |

硬件支持取决于当前 PyAV/FFmpeg 构建和平台内核驱动。已提供包含 FFmpeg 8.1.4、Rockchip MPP、libx264 和 libvpx 的 RK3588 预编译 wheel，可从 [hardware-acceleration-v3 release](https://github.com/unitreerobotics/teleimager/releases/tag/hardware-acceleration-v3) 下载：

```bash
pip install "teleimager[server]" \
  "https://github.com/unitreerobotics/teleimager/releases/download/hardware-acceleration-v3/av-18.1.1+rkmpp.3-cp311-abi3-manylinux_2_31_aarch64.whl"
```

在 RK3588 上，仅当 WebRTC 需要视频帧时，本版服务端才使用 v3 的 `mjpeg_rkmpp_ti` 硬解基线 JPEG（4:2:2 / 4:2:0）。MPP 直接输出 NV12，无需 RGA。硬解不可用或失败时，仅该相机回退到 TurboJPEG，不影响 H.264 编码和 ZMQ JPEG 直通。v2 仍支持动态码率和强制 IDR，但 JPEG 由 CPU 解码。

RK3588 wheel 需要 Rockchip MPP 内核接口（`/dev/mpp_service` 和 `/dev/dma_heap/*`）。非 root 用户需执行一次 `--setup-permissions`。该 wheel 支持 H.264/HEVC 硬编码，VP8 使用软件 `libvpx`。

**Jetson Orin NX**（实测 JetPack 5.1.1 / L4T R35.3.1）：独立的预编译 wheel 提供 `h264_jetson` 和 `mjpeg_jetson`。两款 wheel 均面向 Linux aarch64（glibc ≥ 2.31）和 CPython 3.11+。

```bash
pip install "teleimager[uvc]" \
  "https://github.com/unitreerobotics/teleimager/releases/download/hardware-acceleration-jetson-v2/av-18.1.1+jetson.v2.jp5-cp311-abi3-manylinux_2_31_aarch64.whl"
```

它要求系统已安装 JetPack 5 的 NVIDIA GStreamer 插件和多媒体运行库；这些库不会打进 wheel。v2 wheel 内置 ABI7 libffi，运行库路径均为相对路径。服务端会在可用时选择 Jetson 封装，否则按相机 / sender 独立回退到 TurboJPEG / libx264。

目前仅验证 Orin NX / L4T R35.3.1；JetPack 6/7 和其他模组尚未验证。若 `import av` 本身失败，则尚未进入编码器回退逻辑。

#### 1.3.4 授予相机访问权限（UVC / 硬件编码权限）

V4L2 开箱即用（`/dev/video*` 带 logind 给的 ACL）；USB video class 不行——节点保持 root 所有，`libusb_open()` 打开 `/dev/bus/usb/...` 会 EACCES。执行一次即可（它写一条 udev 规则、一条 sudoers 条目，并把你加入 `video` 组）：

```bash
sudo "$(which teleimager-server)" --setup-permissions   # $(which ...) 才能在 sudo 的 secure_path 下找到
```

跳过的话，服务端启动时会提示你并给出同一条命令。执行完之后 SSH 需重连，桌面终端需重新登录。该命令同时为 `video` 组授予 `/dev/mpp_service` 和 `/dev/dma_heap/*` 的访问权限，用于 RK3588 硬件编码；root 无需这些规则。

#### 1.3.5 配置 TLS 证书（仅 WebRTC）

详情参见 [CA 说明](https://github.com/unitreerobotics/xr_teleoperate/wiki/CA)。也可用 openssl 快速生成一份自签名证书：

```bash
# 生成一份有效期 365 天的自签名证书（cert.pem / key.pem）
openssl req -x509 -newkey rsa:2048 -nodes -days 365 -keyout key.pem -out cert.pem -subj "/CN=teleimager"
```

生成后，用以下任一方式让 TeleImager 找到它：

```bash
# 方式 A —— 默认配置目录（推荐，与服务端 yaml 同一目录）
mkdir -p ~/.config/teleimager/
cp cert.pem key.pem ~/.config/teleimager/

# 方式 B —— 在命令行指定任意路径
teleimager-server --cert /路径/cert.pem --key /路径/key.pem
```

---

## 2. 🚀 运行服务端

### 2.1 查找已连接的摄像头

按你拥有的摄像头加上对应后端标志扫描（`--uvc`、`--v4l2`、`--gst`、`--rs`，可自由组合）：

```bash
teleimager-server --cf --uvc --v4l2        # RealSense 加 --rs，GStreamer 加 --gst
```

输出示例：

```text
[Teleimager] 🎯 Camera Finder Report
├─ UVCCamera (3 found)   [type: uvc]
│  ├─ 📷 USB HDR Camera (Generic)
│  │  ├─ physical_path : /sys/devices/pci0000:00/0000:00:14.0/usb1/1-3/1-3.1/1-3.1:1.0
│  │  ├─ serial_number : 200901010001
│  │  ├─ bcdDevice     : 0200           (USB device release number)
│  │  ├─ vid : pid     : 1e45:2050      (VendorID : ProductID)
│  │  ├─ video_id      : 0              (/dev/video0)
│  │  └─ modes (MJPG)  [width x height @ fps]:
│  │     ├─ 320x240 @ [30, 60]
│  │     ...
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
└─ V4L2Camera (4 found)   [type: v4l2]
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

> 报告里的 `type:` 就是配置中 `driver_type:` 的取值。

### 2.2 启动服务端

首次启动时，服务器会在 `~/.config/teleimager/teleimager_server.yaml` 生成默认配置。

> ⚠️ **从 2.0.x 升级：** 2.1.0 起配置 schema 有破坏性变更。`type`、`enable_zmq`、`zmq_port`、`enable_depth` 会在启动时报错并提示新键名，请改用 `driver_type`、`enable_color_zmq`、`color_zmq_port`、`enable_depth_zmq`。

根据 2.1 节的相机搜索报告结果编辑该文件，关键键如下：

```yaml
camera:
  head_camera:
    driver_type: uvc            # uvc / v4l2 / gstreamer / realsense
    image_shape: [480, 640]     # [高, 宽]
    binocular: false            # true = 双彩色，左右目并排在同一帧
    fps: 30
    enable_color_zmq: true
    color_zmq_port: 55555
  left_wrist_camera:
    driver_type: realsense
    image_shape: [480, 640]
    fps: 30
    enable_color_zmq: true
    color_zmq_port: 55556
    enable_depth_zmq: true      # 仅 RealSense
    depth_zmq_port: 56001
```

生成的配置还包含识别字段（`serial_number`、`physical_path`、`bcd_device`、`vid_pid`、`video_id`）和 WebRTC 相关键。

**双彩色（dual-RGB）RealSense。** `binocular: true` 时 `image_shape` 要填左右拼接后的合成尺寸，例如 `[480, 1280]`（每目 640×480）。服务端会切到 `sensors_config_mode` 2C（Color 1 + Color 2）并发布一帧合成图；`binocular: false` 则是 3C（单路 RGB）。`teleimager-server --cf --rs` 会为每台设备列出两种配置。彩色+深度同开受 SDK 限制为 45 fps，纯彩色最高 60 fps。

然后启动服务：

```bash
teleimager-server
```

可用 `--config <路径>`（或环境变量 `$TELEIMAGER_CONFIG`）指定其他配置文件。Linux 下，服务端在已有 CPU 亲和性范围内，RK3588/RK3588S 优先使用 CPU 1–3，Tegra194/234 优先使用 CPU 0–2，其他平台不主动绑核。可用 `--no-affinity` 跳过绑核。

### 2.3 开机自启动

一切验证无误后，可将其安装为 systemd 服务，随机器启动：

```bash
sudo "$(which teleimager-server)" --setup-service
```

它会把 `teleimager.service` 写入 `/etc/systemd/system`，绑定执行该命令的解释器与你的账户（取自 `$SUDO_USER`），并立即启用。服务读取你已经配置好的 `~/.config/teleimager/teleimager_server.yaml`——改完该文件后执行 `sudo systemctl restart teleimager.service`。若在 root shell（`sudo su -`）中执行，需额外加 `--user <名称>`，因为此时 `$SUDO_USER` 为空。

管理命令：`systemctl status / restart / stop / disable teleimager.service`；查看实时日志输出：`journalctl -u teleimager.service -f`。

---

## 3. 📺 运行客户端

### 3.1 ZMQ 方式

服务端运行后，在另一个终端（或另一台机器）启动客户端，指向服务端 IP：

```bash
teleimager-client --host 192.168.123.164        # 默认：192.168.123.164
```

每路摄像头会各自弹出一个 OpenCV 窗口（需要 `teleimager[viewer]`）；服务端在 `depth_zmq_port` 上发布深度后，会自动多出一个深度窗口。

> **彩色编码。** MJPEG 相机（UVC/V4L2 的 MJPG 模式）原样转发，质量由相机固件决定；RealSense 和仅有 YUYV 的相机由主机以 JPEG q95（4:2:2）编码。1280×480 双目 @45fps 时彩色约 55 Mbps、深度约 40 Mbps，请按此规划链路。

无界面订阅示例：

```python
from teleimager.client import TeleImageClient

cam = TeleImageClient("head_camera", server_host="192.168.123.164", color_port=55555)
frame = cam.get_frame()
if frame.jpg is not None:
    open("frame.jpg", "wb").write(frame.jpg)
```

`frame.jpg` 是 JPEG 字节；需要解码后的 `ndarray` 时传 `request_bgr=True`，从 `frame.bgr` 取。

#### 通过 ZMQ 订阅深度（RealSense）

服务端开启 `enable_depth_zmq` 并设置 `depth_zmq_port`，解码端安装 `teleimager[depth]`。深度是 SDK 对齐后的 z16 帧，用 zstd 无损压缩后走独立端口，不影响彩色链路。对齐不是可选项：每条发布的深度帧都会经过 SDK `align`，对齐失败的帧会被直接丢弃，不会发出未对齐数据。彩色+深度同开受 SDK 限制为 45 fps。

```python
from teleimager.client import TeleImageClient

cam = TeleImageClient("head_camera", server_host="192.168.123.164", color_port=55555, depth_port=56001)
frame = cam.get_frame()
if frame.depth is not None:
    depth_m = frame.depth.depth.astype("float32") * frame.depth.depth_scale
```

`frame.depth` 是 `DepthPacket`（`depth`、`depth_scale`、`frame_no`）；首帧到达前或缺少 zstandard 时为 `None`。

### 3.2 WebRTC 方式

在浏览器打开服务端的 WebRTC 页面，点击页面中央的 **start** 按钮：

```text
https://<host_ip>:<webrtc_port>        # 例如 https://192.168.123.164:60001
```

---

## 4. 🧠 设计原理

### 4.1 为什么需要五种摄像头识别方式？

当多个摄像头同时接入时，系统需要可靠的方式区分它们。TeleImager 支持五种标识，按优先级查找：

`physical_path > serial_number > bcd_device > vid_pid > video_id`

每种各有优劣，且厂商对这些字段的使用往往与 USB 规范不一致——字段在规范里的"标准含义"和厂商固件实际写入的值可能完全不同。下表基于实际场景。

| 标识 | 含义 | 🎯 优点 | ⚠️ 缺点 |
|------|------|--------|--------|
| **physical_path** | 内核分配的 USB 拓扑路径——插在哪个物理口 | 只要不换口就稳定；不依赖固件；适合固定部署（头部 + 左右腕） | 换 USB 口就要改配置 |
| **serial_number** | USB 描述符中的字符串，规范上每台唯一 | 换口不变，可移植；规范上就是用来区分单台设备的 | 低成本摄像头可能共用、留空或格式异常 |
| **bcd_device** | BCD 固件版本号；部分厂商按单台设备变化 | 固化在固件中，重启/换口不变；厂商有意时可当序列号用 | 很多厂商同型号所有设备取值相同 |
| **vid_pid** | 16 位 供应商:产品 ID | 极稳定；可一眼区分不同型号 | 同型号通常共享同一 vid_pid |
| **video_id** → `/dev/videoX` | 内核枚举的 V4L2 节点编号 | 最直接：填编号 `X` 即可 | 插拔顺序/重启/枚举顺序都会变——多摄像头下不可靠 |

> `bcd_device` 与 `vid_pid` 的粒度完全取决于厂商做法。请先运行 `teleimager-server --cf` 查看实际值再决定用哪个字段。

### 4.2 为什么需要两种传输方式？

服务端有两大用途，对延迟/带宽的要求不同：

- **ZeroMQ PUB–SUB** —— 通过局域网传输。高质量帧、低开销、高吞吐，在不牺牲太多画质的前提下保持低延迟。适合**录制训练数据**。
- **WebRTC** —— **实时预览**、VR 遥操作、UI 调试。自动码率控制下的低延迟，H.264（默认）/ VP8，兼容浏览器与 VR 设备。

### 4.3 三重环形缓冲区的好处

- **消除画面撕裂** —— 读写永远不落在同一槽位，因此读取者不会读到"写了一半"的帧。
- **始终最新** —— 与 FIFO 队列不同，旧帧会被覆盖，读取者永远拿到最新一帧。对实时性至关重要。

---

## 5. 🧐 FAQ

1. **`--cf` 输出中序列号等字段显示为 `unknown`？**

   部分摄像头需要更高权限才能读取完整硬件信息，可尝试：

   ```bash
   sudo $(which teleimager-server) --cf --uvc
   ```

2. **启动服务端时报 `No module named 'psutil'`？**

   `psutil`（用于可选的 CPU 亲和性调优）已包含在 `teleimager[server]` 中。若你的环境是零散安装导致缺失，执行 `pip install psutil` 补上，或用 `pip install -e ".[server]"` 重装。现在即使缺失也只会打印警告并跳过该优化，不再导致崩溃。

---

## 6. 🙏 Acknowledgement

部分代码参考了 https://github.com/ARCLab-MIT/beavr-bot
