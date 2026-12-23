# 第三方组件与许可声明

本文件汇总 DS5Hub Linux 项目使用的第三方源代码与发行产物（尤其是 AppImage）
可能捆绑的第三方组件及其许可信息。本文件不是法律意见；具体义务以各组件许可证原文为准。
发布产物应随附本文件与 `LICENSES/` 目录，以满足署名与许可证随附要求。

## 项目自身许可

DS5Hub Linux 自身源码以 MIT 许可证发布，版权行与全文见根目录 `LICENSE`。

## 参考与派生项目

### PS5Haptics（MIT，存在代码派生）

- 项目：PS5Haptics — https://github.com/QINYAN123/PS5Haptics
- 版权：Copyright (c) 2026 轻言black (GitHub: QINYAN123)
- 许可：MIT
- 使用方式：`ds5/dsp.py` 派生/复制自上游的 `haptic_dsp.py`，保留上游版权与 MIT 许可声明。
- 上游 `viiper_host/` 目录是独立的 GPL-3.0 程序（通过本机套接字与主程序通信），
  本项目**未使用**该目录或其中的代码/二进制。
- 上游许可证全文（含 `viiper_host/` 例外说明原文）见 `LICENSES/PS5Haptics-MIT.txt`，
  并附于本文件下方。

### DS5-USBIP（GPL-3.0-or-later，仅协议与思路参考）

- 项目：DS5-USBIP — https://github.com/rhoquinn8217/DS5-USBIP
- 版权：Copyright (C) 2026 Ciprian Teodor Misaila；fork additions Copyright (C) 2026 rhoquinn8217
- 许可：GPL-3.0-or-later
- 使用方式：仅参考其协议、参数与实现思路（如 `0x36` 音频流、45 kHz reservoir、
  Opus 参数、USB/IP 与 DualSense 描述符等），**未复制其源代码**。
- 上游许可见其仓库 `LICENSE`。

### DualShock Calibration GUI / dualshock-tools（MIT，仅协议与思路参考）

- 项目：DualShock Calibration GUI — https://github.com/dualshock-tools/dualshock-tools.github.io
- 版权：Copyright (c) 2024 the_al
- 许可：MIT；许可证全文见 `LICENSES/dualshock-tools-MIT.txt`。
- 使用方式：`ds5/calibrate.py` 的 DualSense / DualSense Edge USB 特征报告校准协议、
  NVS 写入保护流程、微调索引与安全门槛参考了该项目及其公开网页工具
  [GamepadTester.cn PS 手柄校准](https://www.gamepadtester.cn/ps-controller-calibration/)
  的行为与阈值；本项目以 Python 独立实现，并附带离线协议测试。
- 校准功能仅适用于原装 DualSense / DualSense Edge 的 USB 有线连接；永久保存会覆盖
  手柄原有校准数据，请在确认临时效果并满足电量等安全条件后再保存。

### PS5Haptics MIT 许可证全文

```text
MIT License

Copyright (c) 2026 轻言black (GitHub: QINYAN123)

Permission is hereby granted, free of charge, to any person obtaining a copy
of this software and associated documentation files (the "Software"), to deal
in the Software without restriction, including without limitation the rights
to use, copy, modify, merge, publish, distribute, sublicense, and/or sell
copies of the Software, and to permit persons to whom the Software is
furnished to do so, subject to the following conditions:

The above copyright notice and this permission notice shall be included in all
copies or substantial portions of the Software.

THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND, EXPRESS OR
IMPLIED, INCLUDING BUT NOT LIMITED TO THE WARRANTIES OF MERCHANTABILITY,
FITNESS FOR A PARTICULAR PURPOSE AND NONINFRINGEMENT. IN NO EVENT SHALL THE
AUTHORS OR COPYRIGHT HOLDERS BE LIABLE FOR ANY CLAIM, DAMAGES OR OTHER
LIABILITY, WHETHER IN AN ACTION OF CONTRACT, TORT OR OTHERWISE, ARISING FROM,
OUT OF OR IN CONNECTION WITH THE SOFTWARE OR THE USE OR OTHER DEALINGS IN THE
SOFTWARE.

Exception: the folder viiper_host/ (VIIPERHost) loads libVIIPER and is licensed
under GPL-3.0 (see viiper_host/LICENSE). It is a separate program; PS5声音触感
only talks to it over a local socket.
```

## AppImage 可能捆绑的第三方组件

AppImage 会从构建主机打包运行时、GTK/音频库、numpy/scipy 及可选系统组件。
实际打包闭包随构建环境与后续裁剪而变化，发布前应以实际 AppDir 中的文件清单核对。
下表列出已知组件、SPDX 许可标识、主要义务与来源链接；未逐一复制系统库的完整许可证文本，
完整文本通常随对应发行版软件包或上游源码提供，也可从下列链接获取。

| 组件 | SPDX 许可 | 主要义务与说明 | 来源 |
| --- | --- | --- | --- |
| AppImage type2-runtime（嵌入 AppImage 文件头） | `MIT` | 保留版权与许可声明；发布 AppImage 内嵌静态 runtime 20251108 | https://github.com/AppImage/type2-runtime |
| Python 运行时 | `PSF-2.0` | 保留版权与许可声明；分发修改版需遵守 PSF 条款 | https://www.python.org/psf/license/ |
| PyGObject | `LGPL-2.1-or-later` | 动态链接、允许用户替换库；提供对应源码获取方式 | https://gitlab.gnome.org/GNOME/pygobject |
| GTK 4 | `LGPL-2.1-or-later` | 同上 | https://gitlab.gnome.org/GNOME/gtk |
| libadwaita | `LGPL-2.1-or-later` | 同上 | https://gitlab.gnome.org/GNOME/libadwaita |
| GLib | `LGPL-2.1-or-later` | 同上 | https://gitlab.gnome.org/GNOME/glib |
| gdk-pixbuf | `LGPL-2.0-or-later` | 动态链接、允许替换库 | https://gitlab.gnome.org/GNOME/gdk-pixbuf |
| librsvg | `LGPL-2.1-or-later` | 动态链接、允许替换库 | https://gitlab.gnome.org/GNOME/librsvg |
| GStreamer | `LGPL-2.1-or-later` | 动态链接、允许替换库 | https://gitlab.freedesktop.org/gstreamer/gstreamer |
| ALSA libasound | `LGPL-2.1-or-later` | 动态链接、允许替换库 | https://www.alsa-project.org/ |
| PulseAudio 工具与 libpulse | `LGPL-2.1-or-later` | `pactl`/`parec`/`pacat` 等工具与库；保留声明，库允许替换 | https://www.freedesktop.org/wiki/Software/PulseAudio/ |
| NumPy | `BSD-3-Clause` | 保留版权与免责声明；不得以作者名义背书 | https://numpy.org/ |
| SciPy | `BSD-3-Clause` | 同上 | https://scipy.org/ |
| OpenBLAS | `BSD-3-Clause` | 同上 | https://www.openblas.net/ |
| libgfortran / libquadmath | `GPL-3.0-or-later WITH GCC-exception-3.1` | 随 GCC 运行时分发；附许可证与例外文本，遵守 GPL 源码提供义务 | https://gcc.gnu.org/ |
| libopus | `BSD-3-Clause` | 保留版权与免责声明 | https://opus-codec.org/ |
| RNNoise（可选） | `BSD-3-Clause` | 保留版权与免责声明 | https://gitlab.xiph.org/xiph/rnnoise |
| PipeWire | `MIT` | 保留版权与许可声明 | https://pipewire.org/ |
| Adwaita 图标主题 | `CC-BY-SA-3.0 OR LGPL-3.0-only` | 署名并保留许可信息；修改需按相同许可共享 | https://gitlab.gnome.org/GNOME/adwaita-icon-theme |
| GSettings schemas | `LGPL-2.1-or-later` | 保留声明，允许替换 | 随对应 GNOME 组件分发 |

### 传递依赖与可选/GPL 模块说明

- 实际 AppDir 中可能包含的传递依赖包括（非穷举）：`libreadline`、`libgdbm`
  （`GPL-3.0-or-later`），`libcolord`、`libtinysparql`、`libjbig`、`liblzo2`
  （`GPL-2.0-or-later`）等。完整清单与许可以构建产物内的实际文件及对应发行版软件包为准。
- 本项目的 AppImage 构建后续可能裁剪或不打入可选的 GPL 模块与相关传递依赖；
  届时以实际发布产物为准更新本清单。
- 对 LGPL/GPL 动态库：AppImage 以动态链接方式使用，并保持库文件可被用户替换
  （例如通过 `LD_LIBRARY_PATH` 或替换 AppDir 内对应库），以满足 LGPL 的可替换要求。
  对于 GPL/LGPL 组件的对应源码，可从上述上游链接或构建所用发行版源码包获取；
  发布方应在发布页面提供源码获取说明，并随产物附上本文件、`LICENSE` 与 `LICENSES/`。

## 发布产物要求

- 随附 `LICENSE`、`LICENSES/`（含 `PS5Haptics-MIT.txt`、`dualshock-tools-MIT.txt` 与 `AppImage-type2-runtime-MIT.txt`）与本文件 `THIRD_PARTY_NOTICES.md`。
- 在“关于”或文档中保留项目版权、上游致谢与无关联声明。
- 发布前按实际 AppDir 核对第三方组件清单与许可证，必要时补充完整许可证文本。
