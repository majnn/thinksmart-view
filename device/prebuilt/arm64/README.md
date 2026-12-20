# ThinkSmart View (CD-18781Y) Ubuntu 24.04 ARM64 硬件增强预编译组件

本目录存放针对 **Ubuntu 24.04 Noble (`aarch64-linux-gnu`) + Linux `6.19.5-msm8953`** 交叉编译的 7 个轻量硬件增强组件（由 `device/install.sh` 自动进行 SHA256 校验后部署）：

| 文件 | 部署路径 | 作用说明 | 开源许可说明 |
| --- | --- | --- | --- |
| `s5kc505a_cam_helper` | `/usr/local/bin/s5kc505a_cam_helper` | S5KC505A 5MP MIPI CSI-2 传感器零常驻功耗 `15fps` 源头抽帧软 ISP 采集器（含 2×2 Bayer 解马赛克、AWB、AE、$\gamma=2.2$ 与静态链接 `libturbojpeg` SIMD 压缩，无观看者自动 `STREAMOFF` 休眠）。 | GPL-3.0-or-later（内置静态链接 `libjpeg-turbo` BSD-3-Clause） |
| `apq8053-lenovo-cd-18781y.dtb` | `/boot/apq8053-lenovo-cd-18781y.dtb` | 基于 `thinksmart-ubuntu-20261101.img` 原厂设备树（SHA256 `0136683c...`）打入 `apq8053-camera.dts.patch` 后的设备树，启用 `camss@1b00020`、`cci@1b0c000`、`24MHz mclk0` 及摄像头供电轨。`install.sh` 仅在校验原厂基准哈希一致时自动备份 `.bak` 并替换，杜绝跨内核版本误刷风险。 | GPL-2.0（同 Linux Kernel DTB） |
| `uxplay` | `/usr/local/bin/uxplay` | 基于上游 [FDH2/UxPlay](https://github.com/FDH2/UxPlay) `1.74` 编译，修复 Ubuntu 仓库旧版 `1.68` 对新版 iOS `SPS+PPS` 头花屏 Bug，定制 `WMM AC_VI` 无线队列优先级、`TCP_QUICKACK` 重武装、抗抖动单调时钟及 `48kHz F32LE` 重采样音频管线。 | GPL-3.0-or-later（遵循上游 UxPlay 许可） |
| `libuxplay_autorotate.so` | `/usr/local/lib/libuxplay_autorotate.so` | 通过 `LD_PRELOAD` 注入 `uxplay` 的 GStreamer 视口插件：投屏期间读取机身 `BMA253` 重力传感器，用 ARM64 NEON `8×8` SIMD 转置实现零软件缩放自动横竖屏切换（空闲期零 I2C 轮询）。 | GPL-3.0-or-later |
| `libthinksmart_spectrum.so` | `/usr/local/lib/libthinksmart_spectrum.so` | 光谱主页和沉浸页播放音乐时，在 8 寸和 10 寸的 Wayland 桌面使用独立透明图层。保留原生像素密度，按显示器节奏绘制。构建命令见 [thinksmart_spectrum.c](thinksmart_spectrum.c)。 | GPL-3.0-or-later |
| `libweston_frametime.so` | `/usr/local/lib/libweston_frametime.so` | 防止大屏突然黑 2～3 秒再回主页。显示驱动有时会把同一帧的时间算早几微秒，Weston 13 遇到时间倒退就会自己退出；`thinksmart-kiosk-session` 用 `LD_PRELOAD` 把它只加载给 Weston，遇到倒退时沿用上一次的时间，其余原样放行。源码 [`weston_frametime.c`](weston_frametime.c)，编译命令写在文件开头。它拦下了什么：`journalctl -t thinksmart-kiosk-session -g weston-frametime`。 | GPL-3.0-or-later |
| `libspa-codec-bluez5-aac.so` | `/usr/lib/aarch64-linux-gnu/spa-0.2/bluez5/libspa-codec-bluez5-aac.so` | 补齐 Ubuntu 24.04 默认未随包分发的 PipeWire `0.3/1.0` BlueZ5 Fraunhofer FDK-AAC 蓝牙编解码插件（运行依赖 `libfdk-aac2`），使 iPhone 蓝牙连接支持原生高清 `AAC`。 | MIT（PipeWire SPA 接口）+ Fraunhofer FDK-AAC License |

> **版本升级提示**：若后续手动升级系统的 `pipewire` 或 `gstreamer1.0` 主版本，建议重新编译对应 ABI 的 `libspa-codec-bluez5-aac.so` 与 `uxplay`。`libweston_frametime.so` 只配 Weston 13：版本不对或加载失败时，大屏会自动不用它，照常启动。

## 光谱播放图层

`thinksmart_spectrum.py` 从本机主页接收四个音频分量。音乐播放时，横竖屏的主页和沉浸页通过 Wayland 子表面绘制光环。触摸区域为空，仍由网页处理手势。歌词背景、待机、普通浏览器和不支持该图层的设备沿用网页绘制。播放暂停、切页、弹窗覆盖和频谱断流时释放原生表面。

可拖动的歌曲在光谱主页播放时，网页按播放器时间计算当前歌词、下一句和进度，随音频数据发送。原生库用 Pango/Cairo 和 Wayland 共享内存绘制三个透明子表面。歌词只在换行时排版，时间和刻度在跨秒或进度经过新刻度时刷新，指针在 40 × 88 像素的小图层里保留亚像素位置。它们随光环一起提交。确认接管后，网页保留触控和无障碍信息，停止重复绘制。拖动预览、旧版原生库或通信超时时，网页会接回显示。

构建还需要 `libpango1.0-dev`、`libcairo2-dev` 和 `pkg-config`。两种 View 的 GTK 环境已提供运行时的 Pango、PangoCairo 和 Cairo 库。

两台 View 的 60 Hz DSI 屏幕共用 Weston 的 `repaint-window=15`，给桌面合成留出更多时间。该参数影响整个桌面，未改动屏幕模式或处理器频率策略。构建原生库后须更新同目录的 `SHA256SUMS`。本地运行 `python3 -B -m unittest device.tests.test_spectrum_layer` 和 `node tools/check_home_themes.cjs` 可检查打包、消息传递和自动回退。

### 实机静音诊断

仅在维护时使用。先确认设备空闲。在启动 kiosk 前，由 root 创建权限为 `0600` 的普通空文件 `/run/thinksmart-spectrum-probe`，启动后移除。仅创建后 90 秒内的标记有效。仅重载 kiosk 会短暂重开界面。正常启动不会运行测试。

诊断在启动约 22 秒后开始，用 25 Hz 测试信号驱动完全透明的同一套几何与着色器，不打开声卡。小伙伴的角色动效会暂时定住，触摸或测试定时结束后恢复。每种布局约 12 秒，略过最初 750 毫秒。按横屏主页、横屏沉浸、竖屏主页、反向竖屏沉浸的顺序，查看 `journalctl -b -t thinksmart-kiosk-session -g '^spectrum-probe' -o cat`。

每行前四项为帧回调的数量、跨度、超过 25 毫秒的间隔数和最大间隔。后五项为 `wp_presentation` 反馈的呈现数量、跨度、超过 25 毫秒的间隔数、最大间隔和被丢弃的提交数。时间单位均为毫秒。呈现数量大于 1 时，按 `1000 × (呈现数量 − 1) / 呈现跨度` 计算。透明图层测试只反映渲染和合成开销，评估长时间听歌还应覆盖音频解码与页面更新。
