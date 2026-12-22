# Changelog

本项目版本号遵循 [Semantic Versioning](https://semver.org/lang/zh-CN/)，变更记录按版本倒序排列。

## [Unreleased]

### 变更

- 项目更名为 **DS5Hub Linux**：仓库、目录、Launcher、发布产物（`DS5Hub-Linux-<version>-<arch>`）、配置目录（`~/.config/ds5hub-linux`）、桌面入口（`dev.hpsy.DS5Hub`）与系统权限路径统一改用 `ds5hub-linux`。
- 兼容迁移：首次启动自动从旧 `~/.config/dualsense-linux/config.json` 复制配置；安装、卸载与 `setup_root.sh` 会清理旧 `dualsense-linux` 的启动器、桌面入口、图标与 udev/sudoers/service 等系统文件。

### 构建与测试

- 将 ISO pacing 韵律测试改为确定性的服务端调度时间断言，避免高负载 CI 下的墙钟竞态。
- 将 `CHANGELOG.md` 纳入 AppImage / tar.gz 的 `usr/share/doc/ds5hub-linux/` 文档目录，修复发布包内 README 的相对链接。

## [0.2.0] - 2026-12-22

### 新增

- 界面增加系统配置警告徽标与首次启动引导，权限缺失、过期、未确认或依赖/驱动异常时给出明确提示与处理入口。（`34f49bd`）
- 总览页采用方案 C 摘要布局，集中呈现连接、音频、触觉、麦克风与系统状态。（`2b0b4f2`）
- 新增真实手柄与模拟基准脚本 `tools/ds5_benchmark.py`，并补充真实场景延迟、性能边界与行为边界测试。（`f308455`、`e5127a3`）
- 配置加载增加严格字段校验、数值范围收敛与非法 JSON 常量拒绝；配置保存失败时回滚内存状态。（`bd6d0d6`）
- 新增 `CHANGELOG.md`，并恢复随源码与发布包分发的 `THIRD_PARTY_NOTICES.md`。

### 变更

- 调整默认音频参数：扬声器前置增益 `4 → 6`，麦克风降噪强度 `0.6 → 0.3`，噪声门阈值 `-38 dB → -55 dB`。（`2b0b4f2`）
- 优化音频编解码、降噪、触觉热路径及缓冲/轮询策略，降低热路径锁竞争与开销。（`ac1ddbf`、`6c72ea9`）
- 重写 README 为单文件说明，精简安装、环境要求、使用要点、开发与许可章节；移除已过时的 `docs/` 文档。

### 修复

- 修复从父进程继承 `APPIMAGE`/`APPDIR` 导致的环境泄漏与桌面入口路径错误，并修复 sudoers 权限状态误报。（`35527f2`）
- 修复桥接期间共享 `hidraw` 关闭时机、默认输出选择与音量轮询问题。（`6c72ea9`）
- 修复 `MicBridge` 与 `MonitorTap` 并发启停及资源清理问题。（`c81666b`）
- 修复引擎停止与桥接并发生命周期问题，为退出/重启流程增加有界停止。（`bb054d4`、`5515545`）
- 修复 USB/IP 慢客户端阻塞、pacer 生命周期、协议校验、会话与并发清理问题。（`cefff87`、`9268f17`）
- 修复 UI 托盘、退出流程与系统权限集成问题，并加固核心引擎、音频与桥接稳定性。（`9d2550b`、`bd6d0d6`）
- 修复测试中的线程竞态与降噪测试输入增益基准。（`15765f3`、`0627dc5`）

### 构建与测试

- 强化 AppImage 构建校验与环境检测：校验 Ubuntu 22.04 基线（glibc 2.35 / Python 3.10），完善 AppRun 自检与构建信息校验。（`c4bd62e`、`35527f2`）
- 补充配置、脚本、UI 逻辑、生命周期与并发回归测试；当前测试套件共 1027 项。

## [0.1.0] - 2026-12-18

- 首个公开版本：DualSense / DualSense Edge 控制面板与工具集，包含蓝牙 USB/IP 桥接、系统音频触觉、扬声器/耳机控制、麦克风降噪、配置诊断与系统权限管理，以及 AppImage / tar.gz 发布产物。
