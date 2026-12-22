#!/usr/bin/env python3
"""DualSense Linux benchmark / real-world scenario test harness.

本脚本用于在不修改系统配置、权限和音频状态的前提下，测量 ds5 包的关键延迟、
吞吐、内存稳定性和协议边界，并在检测到真实 DualSense 时执行安全的只读/无损
HID 交互测试。

设计原则:
  * 仅使用 Python 标准库 + numpy；不引入新的第三方依赖。
  * 模拟测试永远可以在无硬件环境运行；缺少 libopus 或音频服务时按 SKIP/WARN 降级。
  * 硬件测试默认以只读 + 非阻塞方式打开 hidraw，仅做只读采集/feature 查询，
    不修改 trigger、不关闭麦克风流、不写输出报告；任何硬件异常降级 WARN/SKIP。
  * 写输出/震动/扬声器低强度脉冲必须显式传入 --hardware-actuate；写延迟使用
    真正零有效位报告（蓝牙 seq 递增，无 effect_off/trigger 有效位）；只有本次
    确实写过输出时退出清理才发送 triggers off/马达归零，绝不发送麦克风关闭报告。
  * 所有 socket、HID fd、UsbipServer、BridgeBackend 资源都在 finally 中清理。

运行示例:
  .venv/bin/python tools/ds5_benchmark.py --mode all
  .venv/bin/python tools/ds5_benchmark.py --mode simulated --duration 3
  .venv/bin/python tools/ds5_benchmark.py --mode hardware --json report.json
  .venv/bin/python tools/ds5_benchmark.py --mode boundary --strict
  .venv/bin/python tools/ds5_benchmark.py --mode latency --hardware-actuate

退出码:
  0  正常完成（非 --strict 模式下不因阈值 FAIL 改变退出码）
  1  --strict 模式下存在 FAIL 检查项
  2  环境/导入/参数/JSON 写入错误
  130 用户中断（Ctrl-C）
"""
from __future__ import annotations

import argparse
import errno
import gc
import json
import math
import os
import platform
import socket
import struct
import subprocess
import sys
import threading
import time
import traceback
import tracemalloc
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple

# 按 __file__ 定位仓库根目录，避免依赖当前工作目录。
REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

try:
    import numpy as np
    _NUMPY_IMPORT_ERROR: Optional[BaseException] = None
except Exception as _exc:  # pragma: no cover - 仅在真实环境缺少 numpy 时触发
    np = None  # type: ignore[assignment]
    _NUMPY_IMPORT_ERROR = _exc

# ---------------------------------------------------------------------------
# 集中常量
# ---------------------------------------------------------------------------

SCHEMA_VERSION = 1
TOOL_VERSION = "1.0.0"

DSP_RATE = 48000
DSP_HOP = 480
REALTIME_BUDGET_MS = 10.0
REALTIME_MAX_OVER_BUDGET_RATIO = 0.01
DEFAULT_DURATION_S = 5.0
HARDWARE_CAPTURE_CAP_S = 2.0
MEMORY_GROWTH_LIMIT_MB = 64.0
PACER_LAG_LIMIT_MS = 10.0
PACER_CADENCE_LIMIT_MS = 20.0
PACER_FIRST_REPLY_LIMIT_MS = 100.0
PACER_SPAN_MIN_FRACTION = 0.5
PACER_SPAN_MAX_FACTOR = 2.0
PACER_SPAN_EXTRA_MS = 100.0
MIN_NONZERO_PEAK = 1e-4
MIN_NONZERO_RMS = 1e-5
HARDWARE_WRITE_TIMEOUT_S = 1.0
HARDWARE_WRITE_MAX_ATTEMPTS = 3
HARDWARE_FEATURE_TIMEOUT_S = 1.0
HARDWARE_FEATURE_MAX_ATTEMPTS = 3
HARDWARE_FEATURE_TOTAL_TIMEOUT_S = 3.0
IMPORT_PROBE_TIMEOUT_S = 20.0

USBIP_HOST = "127.0.0.1"
USBIP_BUSID = "1-1"

STATUS_PASS = "PASS"
STATUS_WARN = "WARN"
STATUS_FAIL = "FAIL"
STATUS_SKIP = "SKIP"
STATUS_INFO = "INFO"
VALID_STATUSES = (STATUS_PASS, STATUS_WARN, STATUS_FAIL, STATUS_SKIP, STATUS_INFO)

EXIT_OK = 0
EXIT_STRICT_FAIL = 1
EXIT_ENV_ERROR = 2
EXIT_INTERRUPTED = 130

HID_FEATURE_SPECS: Tuple[Tuple[int, int, str], ...] = (
    (0x05, 41, "calibration"),
    (0x09, 20, "pairing"),
    (0x20, 64, "firmware"),
)

NEUTRAL_OUTPUT_ITERATIONS = 20
ACTUATION_DURATION_S = 0.06
ACTUATION_MOTOR_LEVEL = 0x18          # 约 9% 幅度，低强度
ACTUATION_SPEAKER_AMPLITUDE = 0.01    # 约 -40 dBFS，短促低幅度
ACTUATION_SPEAKER_SECONDS = 0.03

# 硬件输出清理报告使用的标志：停止兼容震动 + 触觉，关闭左右扳机效果。
CLEANUP_VALID_FLAG0 = 0x01 | 0x02
CLEANUP_VALID_FLAG2 = 0x04


# ---------------------------------------------------------------------------
# 通用数据结构 / 统计工具
# ---------------------------------------------------------------------------


@dataclass
class CheckResult:
    check_id: str
    group: str
    title: str
    status: str
    summary: str
    metrics: Dict[str, Any] = field(default_factory=dict)
    details: List[str] = field(default_factory=list)
    threshold: bool = False

    def as_dict(self) -> Dict[str, Any]:
        return {
            "check_id": self.check_id,
            "group": self.group,
            "title": self.title,
            "status": self.status,
            "summary": self.summary,
            "metrics": self.metrics,
            "details": self.details,
            "threshold": self.threshold,
        }


def add_check(
    checks: List[CheckResult],
    group: str,
    check_id: str,
    title: str,
    status: str,
    summary: str,
    *,
    metrics: Optional[Dict[str, Any]] = None,
    details: Optional[Sequence[str]] = None,
    threshold: bool = False,
) -> CheckResult:
    if status not in VALID_STATUSES:
        status = STATUS_WARN
    item = CheckResult(
        check_id=check_id,
        group=group,
        title=title,
        status=status,
        summary=summary,
        metrics=metrics or {},
        details=list(details or []),
        threshold=bool(threshold),
    )
    checks.append(item)
    return item


def _round(value: Any, ndigits: int = 4) -> Optional[float]:
    if value is None:
        return None
    try:
        number = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    if not math.isfinite(number):
        return None
    return round(number, ndigits)


def _jsonable(value: Any) -> Any:
    if isinstance(value, dict):
        return {str(k): _jsonable(v) for k, v in value.items()}
    if isinstance(value, (list, tuple, set)):
        return [_jsonable(v) for v in value]
    if isinstance(value, Path):
        return str(value)
    if np is not None:
        if isinstance(value, np.generic):
            value = value.item()
        elif isinstance(value, np.ndarray):
            return [_jsonable(v) for v in value.tolist()]
    if isinstance(value, float):
        return value if math.isfinite(value) else None
    if isinstance(value, (str, int, bool)) or value is None:
        return value
    return str(value)


def _fmt(value: Any, ndigits: int = 3, unit: str = "") -> str:
    if value is None:
        return "n/a"
    try:
        number = float(value)
    except (TypeError, ValueError, OverflowError):
        return str(value)
    if not math.isfinite(number):
        return "n/a"
    return f"{number:.{ndigits}f}{unit}"


def summarize_ms(values_ms: Sequence[float]) -> Dict[str, Any]:
    """Return count/min/p50/p95/p99/max/mean/total for millisecond samples."""
    clean: List[float] = []
    for value in values_ms:
        try:
            number = float(value)
        except (TypeError, ValueError, OverflowError):
            continue
        if math.isfinite(number):
            clean.append(number)
    if not clean:
        return {
            "count": 0,
            "min_ms": None,
            "p50_ms": None,
            "p95_ms": None,
            "p99_ms": None,
            "max_ms": None,
            "mean_ms": None,
            "total_ms": 0.0,
        }
    if np is not None:
        arr = np.asarray(clean, dtype=np.float64)
        p50, p95, p99 = np.percentile(arr, [50.0, 95.0, 99.0])
        return {
            "count": int(arr.size),
            "min_ms": _round(float(arr.min())),
            "p50_ms": _round(float(p50)),
            "p95_ms": _round(float(p95)),
            "p99_ms": _round(float(p99)),
            "max_ms": _round(float(arr.max())),
            "mean_ms": _round(float(arr.mean())),
            "total_ms": _round(float(arr.sum())),
        }
    # 正常情况下 numpy 一定可用；保留纯 Python 回退以便工具函数自洽。
    ordered = sorted(clean)

    def pct(p: float) -> float:
        index = min(len(ordered) - 1, max(0, int(round((p / 100.0) * (len(ordered) - 1)))))
        return ordered[index]

    return {
        "count": len(ordered),
        "min_ms": _round(ordered[0]),
        "p50_ms": _round(pct(50)),
        "p95_ms": _round(pct(95)),
        "p99_ms": _round(pct(99)),
        "max_ms": _round(ordered[-1]),
        "mean_ms": _round(sum(ordered) / len(ordered)),
        "total_ms": _round(sum(ordered)),
    }


def _stats_has_data(stats: Dict[str, Any]) -> bool:
    return bool(stats and stats.get("count"))


def _stat_text(stats: Dict[str, Any], prefix: str = "") -> str:
    if not _stats_has_data(stats):
        return f"{prefix}count=0"
    return (
        f"{prefix}count={stats.get('count')} "
        f"p50={_fmt(stats.get('p50_ms'))}ms "
        f"p95={_fmt(stats.get('p95_ms'))}ms "
        f"p99={_fmt(stats.get('p99_ms'))}ms "
        f"max={_fmt(stats.get('max_ms'))}ms"
    )


def _env_positive_float(name: str, default: float) -> float:
    raw = os.environ.get(name)
    if raw is None or not str(raw).strip():
        return float(default)
    try:
        value = float(raw)
    except (TypeError, ValueError):
        return float(default)
    if not math.isfinite(value) or value <= 0.0:
        return float(default)
    return value


def _env_ratio(name: str, default: float) -> float:
    value = _env_positive_float(name, default)
    return value if 0.0 < value <= 1.0 else float(default)


def _resolve_realtime_thresholds(args: argparse.Namespace) -> Tuple[float, float]:
    budget = getattr(args, "realtime_budget_ms", None)
    if budget is None:
        budget = _env_positive_float("DS5_REALTIME_BUDGET_MS", REALTIME_BUDGET_MS)
    else:
        try:
            budget = float(budget)
        except (TypeError, ValueError):
            budget = REALTIME_BUDGET_MS
        if not math.isfinite(budget) or budget <= 0.0:
            budget = REALTIME_BUDGET_MS
    ratio = getattr(args, "max_over_budget_ratio", None)
    if ratio is None:
        ratio = _env_ratio(
            "DS5_MAX_OVER_BUDGET_RATIO", REALTIME_MAX_OVER_BUDGET_RATIO
        )
    else:
        try:
            ratio = float(ratio)
        except (TypeError, ValueError):
            ratio = REALTIME_MAX_OVER_BUDGET_RATIO
        if not math.isfinite(ratio) or ratio <= 0.0 or ratio > 1.0:
            ratio = REALTIME_MAX_OVER_BUDGET_RATIO
    return float(budget), float(ratio)


def _evaluate_realtime_budget(
    times_ms: Sequence[float],
    budget_ms: float,
    max_over_budget_ratio: float,
) -> Dict[str, Any]:
    stats = summarize_ms(times_ms)
    count = len(times_ms)
    over_budget = sum(1 for value in times_ms if float(value) > float(budget_ms))
    over_budget_ratio = (float(over_budget) / float(count)) if count else 0.0
    p99 = stats.get("p99_ms")
    max_ms = stats.get("max_ms")
    sustained_ok = (
        count > 0
        and (
            (p99 is not None and float(p99) <= float(budget_ms))
            or over_budget_ratio <= float(max_over_budget_ratio)
        )
    )
    single_max_over_budget = (
        max_ms is not None and float(max_ms) > float(budget_ms)
    )
    return {
        "stats": stats,
        "count": count,
        "over_budget_blocks": over_budget,
        "over_budget_ratio": over_budget_ratio,
        "sustained_ok": sustained_ok,
        "single_max_over_budget": single_max_over_budget,
    }


def read_proc_status() -> Dict[str, int]:
    """Read VmRSS / VmHWM (kB) from /proc/self/status; empty dict if unavailable."""
    result: Dict[str, int] = {}
    try:
        with open("/proc/self/status", "r", encoding="utf-8", errors="replace") as handle:
            for line in handle:
                if line.startswith("VmRSS:"):
                    parts = line.split()
                    if len(parts) >= 2:
                        result["VmRSS_kb"] = int(parts[1])
                elif line.startswith("VmHWM:"):
                    parts = line.split()
                    if len(parts) >= 2:
                        result["VmHWM_kb"] = int(parts[1])
    except (OSError, ValueError):
        return result
    return result


def rss_snapshot_mb() -> Dict[str, Optional[float]]:
    status = read_proc_status()
    rss_kb = status.get("VmRSS_kb")
    hwm_kb = status.get("VmHWM_kb")
    return {
        "rss_mb": _round(rss_kb / 1024.0, 3) if rss_kb is not None else None,
        "hwm_mb": _round(hwm_kb / 1024.0, 3) if hwm_kb is not None else None,
    }


def cpu_snapshot() -> Dict[str, Optional[float]]:
    process_time = time.process_time()
    try:
        import resource  # Linux 标准库；延迟导入以保持跨平台导入安全

        usage = resource.getrusage(resource.RUSAGE_SELF)
        return {
            "process_time_s": process_time,
            "user_s": float(usage.ru_utime),
            "system_s": float(usage.ru_stime),
            "maxrss_kb": float(usage.ru_maxrss),
        }
    except Exception:
        return {
            "process_time_s": process_time,
            "user_s": None,
            "system_s": None,
            "maxrss_kb": None,
        }


def _cpu_delta_ms(before: Dict[str, Optional[float]], after: Dict[str, Optional[float]]) -> Optional[float]:
    try:
        return _round((float(after["process_time_s"]) - float(before["process_time_s"])) * 1000.0, 3)
    except (KeyError, TypeError, ValueError):
        return None


def _delta(after: Optional[float], before: Optional[float]) -> Optional[float]:
    if after is None or before is None:
        return None
    return _round(float(after) - float(before), 3)


# ---------------------------------------------------------------------------
# 合成信号与测试替身
# ---------------------------------------------------------------------------


def make_haptic_signal(
    kind: str,
    blocks: int,
    *,
    hop: int = DSP_HOP,
    rate: int = DSP_RATE,
    seed: int = 7,
) -> Tuple[Any, Any]:
    """Generate deterministic stereo float32 test audio for HapticEngine."""
    if np is None:
        return [], []
    blocks = max(0, int(blocks))
    n = blocks * int(hop)
    if n <= 0:
        empty = np.zeros(0, dtype=np.float32)
        return empty, empty
    t = np.arange(n, dtype=np.float64) / float(rate)
    zeros = np.zeros(n, dtype=np.float64)
    rng = np.random.default_rng(int(seed))
    if kind == "silence":
        left = zeros
        right = zeros
    elif kind == "tone":
        left = 0.50 * np.sin(2.0 * np.pi * 440.0 * t)
        right = 0.50 * np.sin(2.0 * np.pi * 440.0 * t + 0.25)
    elif kind == "impulse":
        left = np.zeros(n, dtype=np.float64)
        right = np.zeros(n, dtype=np.float64)
        burst_n = max(1, int(0.035 * rate))
        decay = np.exp(-np.arange(burst_n, dtype=np.float64) / (0.006 * rate))
        step = max(1, int(0.25 * rate))
        for start in range(int(0.05 * rate), max(0, n - burst_n) + 1, step):
            hit = 0.70 * rng.standard_normal(burst_n) * decay
            left[start:start + burst_n] += hit
            right[start:start + burst_n] += 0.75 * hit
    elif kind == "music":
        env = 0.60 + 0.30 * np.sin(2.0 * np.pi * 0.5 * t)
        left = env * (
            0.16 * np.sin(2.0 * np.pi * 440.0 * t)
            + 0.09 * np.sin(2.0 * np.pi * 1320.0 * t)
            + 0.07 * rng.standard_normal(n)
        )
        right = env * (
            0.16 * np.sin(2.0 * np.pi * 660.0 * t + 0.2)
            + 0.09 * np.sin(2.0 * np.pi * 1760.0 * t)
            + 0.07 * rng.standard_normal(n)
        )
    elif kind == "stereo_diff":
        left = (
            0.30 * np.sin(2.0 * np.pi * 220.0 * t)
            + 0.16 * np.sin(2.0 * np.pi * 880.0 * t)
        )
        right = (
            0.30 * np.sin(2.0 * np.pi * 330.0 * t + 0.4)
            + 0.16 * np.sin(2.0 * np.pi * 1320.0 * t)
            + 0.04 * rng.standard_normal(n)
        )
    else:  # mix / realistic
        left = (
            0.16 * np.sin(2.0 * np.pi * 440.0 * t)
            + 0.09 * np.sin(2.0 * np.pi * 1320.0 * t)
            + 0.05 * np.sin(2.0 * np.pi * 90.0 * t)
        )
        right = (
            0.16 * np.sin(2.0 * np.pi * 660.0 * t)
            + 0.09 * np.sin(2.0 * np.pi * 1760.0 * t)
            + 0.05 * np.sin(2.0 * np.pi * 110.0 * t)
        )
        burst_n = max(0, int(0.03 * rate))
        if burst_n > 0:
            decay = np.exp(-np.arange(burst_n, dtype=np.float64) / (0.006 * rate))
            step = max(1, int(0.25 * rate))
            for start in range(int(0.08 * rate), max(0, n - burst_n) + 1, step):
                hit = 0.55 * rng.standard_normal(burst_n) * decay
                left[start:start + burst_n] += hit
                right[start:start + burst_n] += 0.8 * hit
    left = np.clip(np.nan_to_num(left, nan=0.0, posinf=1.0, neginf=-1.0), -1.0, 1.0)
    right = np.clip(np.nan_to_num(right, nan=0.0, posinf=1.0, neginf=-1.0), -1.0, 1.0)
    return left.astype(np.float32), right.astype(np.float32)


def make_4ch_frames(seconds: float = 1.0, rate: int = DSP_RATE, seed: int = 11) -> Any:
    """Generate 4-channel S16LE-ready int16 frames (speaker L/R + haptic L/R)."""
    if np is None:
        return None
    n = max(1, int(round(float(seconds) * rate)))
    t = np.arange(n, dtype=np.float64) / float(rate)
    rng = np.random.default_rng(int(seed))
    spk_l = 0.26 * np.sin(2.0 * np.pi * 440.0 * t) + 0.05 * rng.standard_normal(n)
    spk_r = 0.24 * np.sin(2.0 * np.pi * 660.0 * t + 0.3) + 0.05 * rng.standard_normal(n)
    hap_l = 0.16 * np.sin(2.0 * np.pi * 90.0 * t) + 0.04 * rng.standard_normal(n)
    hap_r = 0.16 * np.sin(2.0 * np.pi * 115.0 * t + 0.5) + 0.04 * rng.standard_normal(n)
    arr = np.empty((n, 4), dtype=np.int16)
    for col, signal in enumerate((spk_l, spk_r, hap_l, hap_r)):
        clipped = np.clip(signal, -1.0, 1.0)
        arr[:, col] = np.rint(clipped * 32767.0).astype(np.int16)
    return arr


class FakeBtDevice:
    """In-memory Bluetooth device double for simulated BridgeBackend tests."""

    def __init__(self, uniq: str = "d4:2f:4b:5c:48:3f") -> None:
        self.uniq = uniq
        self.writes: List[bytes] = []
        self.reads: List[bytes] = []
        self.features: Dict[int, bytes] = {}
        self.lock = threading.Lock()
        self.closed = False

    def write_report(self, data: Any) -> int:
        raw = bytes(data)
        with self.lock:
            self.writes.append(raw)
        return len(raw)

    def read_report(self, size: int = 78, timeout_ms: int = 50) -> Optional[bytes]:
        with self.lock:
            if self.reads:
                return self.reads.pop(0)
        # 避免空转抢占 CPU；1ms 足够让后台线程及时响应 stop。
        time.sleep(0.001)
        return None

    def get_feature(self, report_id: int, size: int = 64) -> bytes:
        raw = self.features.get(int(report_id))
        if raw is None:
            raise OSError(f"no fake feature report 0x{int(report_id):02x}")
        return bytes(raw[:int(size)])

    def close(self) -> None:
        self.closed = True


class SequenceCounter:
    """4-bit DualSense Bluetooth output sequence counter."""

    def __init__(self, start: int = 0) -> None:
        self.value = int(start) & 0x0F

    def next(self) -> int:
        value = self.value & 0x0F
        self.value = (value + 1) & 0x0F
        return value


def reference_crc32(seed: int, data_with_tail: bytes) -> bytes:
    """Independent bit-by-bit CRC32 reference (seed first, little-endian tail)."""
    raw = bytes(data_with_tail)
    if len(raw) < 4:
        raise ValueError("data must include a 4-byte CRC tail")
    message = bytes((int(seed) & 0xFF,)) + raw[:-4]
    crc = 0xFFFFFFFF
    for byte in message:
        crc ^= byte
        for _ in range(8):
            crc = (crc >> 1) ^ (0xEDB88320 if (crc & 1) else 0)
    return ((~crc) & 0xFFFFFFFF).to_bytes(4, "little")


def _close_bridge_backend(backend: Any) -> None:
    if backend is None:
        return
    try:
        backend.stop_all()
    except Exception:
        pass
    try:
        backend.close()
    except Exception:
        pass


# ---------------------------------------------------------------------------
# 模块加载与导入内存测量
# ---------------------------------------------------------------------------


_IMPORT_PROBE_SCRIPT = r"""
import json
import sys
import time
from pathlib import Path

root = Path(sys.argv[1])
if str(root) not in sys.path:
    sys.path.insert(0, str(root))


def read_status():
    result = {}
    try:
        with open("/proc/self/status", "r", encoding="utf-8", errors="replace") as handle:
            for line in handle:
                if line.startswith("VmRSS:") or line.startswith("VmHWM:"):
                    parts = line.split()
                    if len(parts) >= 2:
                        key = "VmRSS_kb" if line.startswith("VmRSS:") else "VmHWM_kb"
                        result[key] = int(parts[1])
    except (OSError, ValueError):
        return {}
    return result


def snapshot():
    status = read_status()
    rss = status.get("VmRSS_kb")
    hwm = status.get("VmHWM_kb")
    return (
        round(rss / 1024.0, 3) if rss is not None else None,
        round(hwm / 1024.0, 3) if hwm is not None else None,
    )


before_rss, before_hwm = snapshot()
cpu_before = time.process_time()
started = time.perf_counter_ns()
import ds5
from ds5 import audio, audio_backend, audio_probe, bridge, btcodec, btmic
from ds5 import config, device, dsp, engine, hidproto, triggers
from ds5.usbip import protocol as usbip_protocol
from ds5.usbip import server as usbip_server
elapsed_ms = (time.perf_counter_ns() - started) / 1e6
after_rss, after_hwm = snapshot()
cpu_delta_ms = (time.process_time() - cpu_before) * 1000.0
print(json.dumps({
    "rss_before_mb": before_rss,
    "rss_after_mb": after_rss,
    "rss_delta_mb": (
        round(after_rss - before_rss, 3)
        if before_rss is not None and after_rss is not None
        else None
    ),
    "hwm_before_mb": before_hwm,
    "hwm_after_mb": after_hwm,
    "import_ms": round(elapsed_ms, 3),
    "cpu_delta_ms": round(cpu_delta_ms, 3),
}))
"""


def _measure_import_in_fresh_process() -> Dict[str, Any]:
    """Measure ds5 import RSS/CPU in a clean interpreter (includes its numpy)."""
    try:
        proc = subprocess.run(
            [sys.executable, "-c", _IMPORT_PROBE_SCRIPT, str(REPO_ROOT)],
            capture_output=True,
            text=True,
            timeout=IMPORT_PROBE_TIMEOUT_S,
            check=False,
            cwd=str(REPO_ROOT),
        )
    except Exception as exc:
        return {
            "isolated": False,
            "measurement_error": f"{type(exc).__name__}: {exc}",
        }
    if proc.returncode != 0:
        stderr_lines = (proc.stderr or "").strip().splitlines()
        detail = stderr_lines[-1] if stderr_lines else f"returncode={proc.returncode}"
        return {"isolated": False, "measurement_error": detail}
    try:
        output_lines = (proc.stdout or "").strip().splitlines()
        if not output_lines:
            raise ValueError("empty subprocess output")
        payload = json.loads(output_lines[-1])
    except Exception as exc:
        return {
            "isolated": False,
            "measurement_error": f"JSON probe output invalid: {type(exc).__name__}: {exc}",
        }
    if not isinstance(payload, dict):
        return {"isolated": False, "measurement_error": "probe output is not a dict"}
    payload.update({
        "isolated": True,
        "source": "fresh_subprocess",
        "scope": (
            "fresh interpreter baseline (Python only) -> import ds5 "
            "(includes numpy imported by ds5)"
        ),
    })
    return payload


def load_ds5_modules() -> Tuple[SimpleNamespace, Dict[str, Any]]:
    """Import ds5 modules and record isolated fresh-process import RSS/CPU."""
    if np is None:
        raise RuntimeError("numpy is not available")
    isolated_metrics = _measure_import_in_fresh_process()
    before_rss = rss_snapshot_mb()
    before_cpu = cpu_snapshot()
    started = time.perf_counter_ns()
    import ds5
    from ds5 import audio, audio_backend, audio_probe, bridge, btcodec, btmic
    from ds5 import config, device, dsp, engine, hidproto, triggers
    from ds5.usbip import protocol as usbip_protocol
    from ds5.usbip import server as usbip_server

    elapsed_ms = (time.perf_counter_ns() - started) / 1e6
    after_rss = rss_snapshot_mb()
    after_cpu = cpu_snapshot()
    mods = SimpleNamespace(
        ds5=ds5,
        audio=audio,
        audio_backend=audio_backend,
        audio_probe=audio_probe,
        bridge=bridge,
        btcodec=btcodec,
        btmic=btmic,
        config=config,
        device=device,
        dsp=dsp,
        engine=engine,
        hidproto=hidproto,
        triggers=triggers,
        usbip_protocol=usbip_protocol,
        usbip_server=usbip_server,
    )
    current_metrics = {
        "rss_before_mb": before_rss.get("rss_mb"),
        "rss_after_mb": after_rss.get("rss_mb"),
        "rss_delta_mb": _delta(after_rss.get("rss_mb"), before_rss.get("rss_mb")),
        "hwm_before_mb": before_rss.get("hwm_mb"),
        "hwm_after_mb": after_rss.get("hwm_mb"),
        "import_ms": _round(elapsed_ms, 3),
        "cpu_delta_ms": _cpu_delta_ms(before_cpu, after_cpu),
    }
    if isolated_metrics.get("isolated"):
        metrics = dict(isolated_metrics)
        metrics["current_process"] = current_metrics
    else:
        metrics = dict(current_metrics)
        metrics.update({
            "isolated": False,
            "source": "in_process_fallback",
            "scope": (
                "current process after benchmark module/numpy import "
                "(may include prior allocations; not isolated)"
            ),
            "measurement_error": isolated_metrics.get("measurement_error"),
        })
    return mods, metrics


# ---------------------------------------------------------------------------
# 模拟延迟 / 吞吐
# ---------------------------------------------------------------------------


def run_haptic_latency(mods: SimpleNamespace, args: argparse.Namespace, checks: List[CheckResult]) -> List[Dict[str, Any]]:
    results: List[Dict[str, Any]] = []
    try:
        hop = int(getattr(mods.dsp, "HOP", DSP_HOP))
        rate = int(getattr(mods.dsp, "RATE", DSP_RATE))
    except Exception:
        hop, rate = DSP_HOP, DSP_RATE
    budget_ms, max_over_budget_ratio = _resolve_realtime_thresholds(args)

    # 预热 numpy/FFT 与引擎对象创建，不计入样本。
    try:
        warm_left, warm_right = make_haptic_signal("mix", 10, hop=hop, rate=rate, seed=1)
        warm_engine = mods.dsp.HapticEngine()
        for i in range(10):
            warm_engine.process(warm_left[i * hop:(i + 1) * hop],
                                warm_right[i * hop:(i + 1) * hop])
    except Exception:
        pass

    scenarios: List[Tuple[str, str, int, int]] = [
        ("silence_1s", "silence", int(round(1.0 * rate / hop)), 101),
        ("tone_1s", "tone", int(round(1.0 * rate / hop)), 102),
        ("impulse_1s", "impulse", int(round(1.0 * rate / hop)), 103),
        ("music_noise_1s", "music", int(round(1.0 * rate / hop)), 104),
        ("stereo_diff_1s", "stereo_diff", int(round(1.0 * rate / hop)), 105),
        ("mix_5s", "mix", int(round(5.0 * rate / hop)), 106),
    ]
    long_blocks = int(args.blocks) if int(args.blocks) > 0 else max(1, int(math.ceil(float(args.duration) * rate / hop)))
    scenarios.append(("long_run", "mix", long_blocks, 107))

    for name, kind, blocks, seed in scenarios:
        blocks = max(1, int(blocks))
        left, right = make_haptic_signal(kind, blocks, hop=hop, rate=rate, seed=seed)
        try:
            engine = mods.dsp.HapticEngine()
        except Exception as exc:
            add_check(
                checks, "latency", f"latency.haptic.{name}", f"HapticEngine {name}",
                STATUS_SKIP, f"HapticEngine 初始化失败: {type(exc).__name__}: {exc}",
                metrics={"blocks": blocks, "kind": kind}, threshold=True,
            )
            results.append({"name": name, "kind": kind, "blocks": blocks, "status": STATUS_SKIP,
                            "stats": summarize_ms([]), "over_budget_blocks": 0,
                            "error": f"{type(exc).__name__}: {exc}"})
            continue
        times_ms: List[float] = []
        max_abs = 0.0
        output_sumsq = 0.0
        output_samples = 0
        finite = True
        shape_ok = True
        error: Optional[str] = None
        for i in range(blocks):
            lb = left[i * hop:(i + 1) * hop]
            rb = right[i * hop:(i + 1) * hop]
            t0 = time.perf_counter_ns()
            try:
                wl, wr = engine.process(lb, rb)
            except Exception as exc:
                error = f"{type(exc).__name__}: {exc}"
                break
            times_ms.append((time.perf_counter_ns() - t0) / 1e6)
            try:
                arr_l = np.asarray(wl)
                arr_r = np.asarray(wr)
                if arr_l.shape != (hop,) or arr_r.shape != (hop,):
                    shape_ok = False
                if not (np.all(np.isfinite(arr_l)) and np.all(np.isfinite(arr_r))):
                    finite = False
                else:
                    max_abs = max(max_abs, float(np.max(np.abs(arr_l))), float(np.max(np.abs(arr_r))))
                    flat_l = np.asarray(arr_l, dtype=np.float64).ravel()
                    flat_r = np.asarray(arr_r, dtype=np.float64).ravel()
                    output_sumsq += float(np.dot(flat_l, flat_l) + np.dot(flat_r, flat_r))
                    output_samples += int(flat_l.size + flat_r.size)
            except Exception as exc:
                error = f"{type(exc).__name__}: {exc}"
                break
        output_rms = (
            math.sqrt(output_sumsq / float(output_samples))
            if output_samples > 0 else 0.0
        )
        budget_eval = _evaluate_realtime_budget(
            times_ms, budget_ms, max_over_budget_ratio
        )
        stats = budget_eval["stats"]
        over_budget = budget_eval["over_budget_blocks"]
        over_budget_ratio = budget_eval["over_budget_ratio"]
        sustained_ok = budget_eval["sustained_ok"]
        single_max_over_budget = budget_eval["single_max_over_budget"]
        peak_ok = max_abs <= 1.0 + 1e-5
        non_silent = kind != "silence"
        output_exists_ok = (
            not non_silent
            or (max_abs >= MIN_NONZERO_PEAK and output_rms >= MIN_NONZERO_RMS)
        )
        if error:
            status = STATUS_FAIL
            summary = f"{blocks} blocks error={error}"
        elif not finite or not shape_ok:
            status = STATUS_FAIL
            summary = f"{blocks} blocks finite={finite} shape_ok={shape_ok} {_stat_text(stats)}"
        elif not peak_ok:
            status = STATUS_FAIL
            summary = f"{blocks} blocks output_peak={_fmt(max_abs)} > 1.0"
        elif not sustained_ok:
            status = STATUS_FAIL
            summary = (
                f"{blocks} blocks {_stat_text(stats)} "
                f"over_budget={over_budget} ratio={_fmt(over_budget_ratio)} "
                f"budget={_fmt(budget_ms)}ms"
            )
        elif not output_exists_ok:
            status = STATUS_FAIL
            summary = (
                f"{blocks} blocks output_peak={_fmt(max_abs, 6)} "
                f"output_rms={_fmt(output_rms, 6)} below nonzero threshold"
            )
        else:
            status = STATUS_PASS
            summary = (
                f"{blocks} blocks {_stat_text(stats)} "
                f"over_budget={over_budget}/{blocks} ratio={_fmt(over_budget_ratio)} "
                f"output_peak={_fmt(max_abs, 4)}"
            )
        metrics = {
            "kind": kind,
            "blocks": blocks,
            "input_seconds": _round(blocks * hop / float(rate), 3),
            "stats_ms": stats,
            "realtime_budget_ms": budget_ms,
            "max_over_budget_ratio": max_over_budget_ratio,
            "over_budget_blocks": over_budget,
            "over_budget_ratio": _round(over_budget_ratio, 6),
            "sustained_budget_ok": sustained_ok,
            "single_max_over_budget": single_max_over_budget,
            "output_peak": _round(max_abs, 6),
            "output_rms": _round(output_rms, 6),
            "min_nonzero_peak": MIN_NONZERO_PEAK if non_silent else None,
            "min_nonzero_rms": MIN_NONZERO_RMS if non_silent else None,
            "finite": finite,
            "shape_ok": shape_ok,
        }
        details = [
            f"signal={kind} blocks={blocks} hop={hop} rate={rate}",
            f"p50={_fmt(stats.get('p50_ms'))}ms p95={_fmt(stats.get('p95_ms'))}ms "
            f"p99={_fmt(stats.get('p99_ms'))}ms max={_fmt(stats.get('max_ms'))}ms",
            f"sustained_budget: p99<={_fmt(budget_ms)}ms 或 "
            f"over_budget_ratio<={_fmt(max_over_budget_ratio)} "
            f"(actual={_fmt(over_budget_ratio)}, blocks={over_budget}/{blocks}); "
            "单次 max 仅作 INFO/WARN 展示，不单独判 FAIL",
            f"output_peak={_fmt(max_abs, 6)} output_rms={_fmt(output_rms, 6)}",
        ]
        if single_max_over_budget:
            details.append(
                f"INFO/WARN: single max={_fmt(stats.get('max_ms'))}ms "
                f"> budget={_fmt(budget_ms)}ms"
            )
        if error:
            details.append(f"error={error}")
        add_check(
            checks, "latency", f"latency.haptic.{name}", f"HapticEngine {name}",
            status, summary, metrics=metrics, details=details, threshold=True,
        )
        results.append({
            "name": name,
            "kind": kind,
            "blocks": blocks,
            "status": status,
            "stats": stats,
            "over_budget_blocks": over_budget,
            "over_budget_ratio": _round(over_budget_ratio, 6),
            "sustained_budget_ok": sustained_ok,
            "single_max_over_budget": single_max_over_budget,
            "output_peak": _round(max_abs, 6),
            "output_rms": _round(output_rms, 6),
            "error": error,
        })
    return results


def _bench_codec_feed(
    mods: SimpleNamespace,
    left: Any,
    right: Any,
    chunk_size: int,
    *,
    label: str,
) -> Dict[str, Any]:
    bc = mods.btcodec
    speaker = bc.SpeakerReservoir()
    haptic = bc.HapticDownsampler()
    spk_times: List[float] = []
    hap_times: List[float] = []
    spk_packets = 0
    hap_packets = 0
    bad_payloads = 0
    error: Optional[str] = None
    try:
        for start in range(0, len(left), int(chunk_size)):
            lchunk = left[start:start + chunk_size]
            rchunk = right[start:start + chunk_size]
            t0 = time.perf_counter_ns()
            spk_out = speaker.feed(lchunk, rchunk)
            spk_times.append((time.perf_counter_ns() - t0) / 1e6)
            spk_packets += len(spk_out)
            if any(len(item) != 200 for item in spk_out):
                bad_payloads += 1
            t0 = time.perf_counter_ns()
            hap_out = haptic.feed(lchunk, rchunk)
            hap_times.append((time.perf_counter_ns() - t0) / 1e6)
            hap_packets += len(hap_out)
            if any(len(item) != 64 for item in hap_out):
                bad_payloads += 1
        t0 = time.perf_counter_ns()
        spk_flush = speaker.flush(1)
        spk_flush_ms = (time.perf_counter_ns() - t0) / 1e6
        t0 = time.perf_counter_ns()
        hap_flush = haptic.flush()
        hap_flush_ms = (time.perf_counter_ns() - t0) / 1e6
        t0 = time.perf_counter_ns()
        hap_flush_second = haptic.flush()
        hap_flush_second_ms = (time.perf_counter_ns() - t0) / 1e6
    except Exception as exc:
        error = f"{type(exc).__name__}: {exc}"
        spk_flush = []
        hap_flush = []
        hap_flush_second = []
        spk_flush_ms = hap_flush_ms = hap_flush_second_ms = None
    finally:
        try:
            speaker.close()
        except Exception:
            pass
    spk_stats = summarize_ms(spk_times)
    hap_stats = summarize_ms(hap_times)
    spk_total = spk_stats.get("total_ms") or 0.0
    hap_total = hap_stats.get("total_ms") or 0.0
    return {
        "label": label,
        "chunk_size": int(chunk_size),
        "input_seconds": _round(len(left) / float(DSP_RATE), 3),
        "calls": len(spk_times),
        "speaker": {
            "stats_ms": spk_stats,
            "packets": spk_packets,
            "per_packet_ms": _round(spk_total / spk_packets, 4) if spk_packets else None,
            "all_payloads_200": bad_payloads == 0,
        },
        "haptic": {
            "stats_ms": hap_stats,
            "packets": hap_packets,
            "per_packet_ms": _round(hap_total / hap_packets, 4) if hap_packets else None,
        },
        "flush": {
            "speaker_flush_method": "SpeakerReservoir.flush(count=1): discards partial audio and returns silence packet(s)",
            "speaker_count": len(spk_flush),
            "speaker_lengths": [len(item) for item in spk_flush],
            "speaker_flush_ms": _round(spk_flush_ms, 4),
            "haptic_flush_method": "HapticDownsampler.flush(): zero-pads partial ring into one final payload",
            "haptic_count": len(hap_flush),
            "haptic_lengths": [len(item) for item in hap_flush],
            "haptic_flush_ms": _round(hap_flush_ms, 4),
            "haptic_second_flush_count": len(hap_flush_second),
            "haptic_second_flush_ms": _round(hap_flush_second_ms, 4),
        },
        "bad_payloads": bad_payloads,
        "error": error,
    }


def run_bt_codec(mods: SimpleNamespace, checks: List[CheckResult]) -> Dict[str, Any]:
    results: Dict[str, Any] = {"available": False, "feed": {}, "roundtrip": None, "reason": None}
    bc = mods.btcodec
    try:
        version = bc.opus_version()
    except Exception as exc:
        reason = f"libopus 不可用 / libopus unavailable: {type(exc).__name__}: {exc}"
        results["reason"] = reason
        add_check(
            checks, "latency", "latency.btcodec.libopus", "BT codec libopus availability",
            STATUS_SKIP, reason, threshold=False,
        )
        return results
    results["available"] = True
    results["opus_version"] = str(version)

    left, right = make_haptic_signal("mix", int(round(DSP_RATE / DSP_HOP)), seed=201)  # 1 s @48k
    feed_results: Dict[str, Any] = {}
    for label, chunk_size in (("1ms_48", 48), ("4ms_192", 192), ("batch_480", 480)):
        try:
            row = _bench_codec_feed(mods, left, right, chunk_size, label=label)
        except Exception as exc:
            row = {"label": label, "chunk_size": chunk_size, "error": f"{type(exc).__name__}: {exc}"}
            add_check(
                checks, "latency", f"latency.btcodec.feed.{label}", f"BT codec feed {label}",
                STATUS_WARN, f"codec feed 失败: {row['error']}",
                metrics=row, threshold=False,
            )
            feed_results[label] = row
            continue
        expected_blocks = int((1.0 * 45000.0) // 480.0)
        spk_packets = row["speaker"]["packets"]
        hap_packets = row["haptic"]["packets"]
        flush = row["flush"]
        flush_ok = (
            flush.get("speaker_count") == 1
            and flush.get("speaker_lengths") == [200]
            and flush.get("haptic_count") == 1
            and flush.get("haptic_lengths") == [64]
            and flush.get("haptic_second_flush_count") == 0
        )
        ok = (
            row.get("error") is None
            and spk_packets == expected_blocks
            and hap_packets == expected_blocks
            and row["speaker"].get("all_payloads_200")
            and row.get("bad_payloads") == 0
            and flush_ok
        )
        status = STATUS_PASS if ok else STATUS_FAIL
        summary = (
            f"chunk={chunk_size} spk_pkts={spk_packets} hap_pkts={hap_packets} "
            f"spk_p50={_fmt(row['speaker']['stats_ms'].get('p50_ms'))}ms "
            f"spk_p99={_fmt(row['speaker']['stats_ms'].get('p99_ms'))}ms "
            f"hap_p50={_fmt(row['haptic']['stats_ms'].get('p50_ms'))}ms "
            f"flush_ok={flush_ok} err={row.get('error')}"
        )
        details = [
            f"feed chunk={chunk_size} calls={row['calls']} expected_blocks={expected_blocks}",
            f"speaker per_packet={_fmt(row['speaker'].get('per_packet_ms'))}ms "
            f"{_stat_text(row['speaker']['stats_ms'])}",
            f"haptic per_packet={_fmt(row['haptic'].get('per_packet_ms'))}ms "
            f"{_stat_text(row['haptic']['stats_ms'])}",
            f"flush: speaker={flush.get('speaker_count')}x{flush.get('speaker_lengths')} "
            f"haptic={flush.get('haptic_count')}x{flush.get('haptic_lengths')} "
            f"second_haptic_flush={flush.get('haptic_second_flush_count')}",
            "SpeakerReservoir.flush() 丢弃未编码残帧并输出 count 个静音包；"
            "HapticDownsampler.flush() 将残帧补零成最后一个 payload。",
        ]
        metrics = {"expected_blocks": expected_blocks, **row}
        add_check(
            checks, "latency", f"latency.btcodec.feed.{label}", f"BT codec feed {label}",
            status, summary, metrics=metrics, details=details, threshold=True,
        )
        feed_results[label] = row
    results["feed"] = feed_results

    # Opus 编码/解码回环近似延迟。
    roundtrip: Dict[str, Any] = {}
    try:
        enc = bc.OpusEncoder()
        dec = bc.OpusDecoder()
        try:
            lookahead = int(enc.get_lookahead())
            enc_times: List[float] = []
            dec_times: List[float] = []
            rt_times: List[float] = []
            packet_lens: List[int] = []
            decode_bad = 0
            encode_bad = 0
            input_sumsq = 0.0
            input_samples = 0
            decoded_sumsq = 0.0
            decoded_samples = 0
            decoded_peak = 0.0
            frames = len(left) // 480
            for i in range(frames):
                frame = np.stack((left[i * 480:(i + 1) * 480],
                                  right[i * 480:(i + 1) * 480]), axis=0)
                frame64 = np.asarray(frame, dtype=np.float64).ravel()
                input_sumsq += float(np.dot(frame64, frame64))
                input_samples += int(frame64.size)
                t0 = time.perf_counter_ns()
                packet = enc.encode(frame)
                enc_ms = (time.perf_counter_ns() - t0) / 1e6
                enc_times.append(enc_ms)
                packet_lens.append(len(packet))
                if not packet or len(packet) > 200:
                    encode_bad += 1
                t0 = time.perf_counter_ns()
                decoded = dec.decode(packet)
                dec_ms = (time.perf_counter_ns() - t0) / 1e6
                dec_times.append(dec_ms)
                rt_times.append(enc_ms + dec_ms)
                arr = np.asarray(decoded)
                if arr.shape != (2, 480) or not np.all(np.isfinite(arr)):
                    decode_bad += 1
                else:
                    arr64 = np.asarray(arr, dtype=np.float64).ravel()
                    decoded_sumsq += float(np.dot(arr64, arr64))
                    decoded_samples += int(arr64.size)
                    decoded_peak = max(
                        decoded_peak, float(np.max(np.abs(arr)))
                    )
            input_rms = (
                math.sqrt(input_sumsq / float(input_samples))
                if input_samples > 0 else 0.0
            )
            decoded_rms = (
                math.sqrt(decoded_sumsq / float(decoded_samples))
                if decoded_samples > 0 else 0.0
            )
            energy_ok = (
                decoded_samples > 0
                and decoded_peak >= MIN_NONZERO_PEAK
                and decoded_rms >= MIN_NONZERO_RMS
                and input_rms > 0.0
                and decoded_rms >= 0.1 * input_rms
            )

            # 测量 SpeakerReservoir 产生的 200 字节填充包的解码耗时。
            padded_dec_times: List[float] = []
            padded_bad = 0
            speaker = bc.SpeakerReservoir()
            try:
                padded_packets: List[bytes] = []
                for start in range(0, len(left), 480):
                    padded_packets.extend(speaker.feed(left[start:start + 480],
                                                       right[start:start + 480]))
                for packet in padded_packets:
                    t0 = time.perf_counter_ns()
                    decoded = dec.decode(packet)
                    padded_dec_times.append((time.perf_counter_ns() - t0) / 1e6)
                    arr = np.asarray(decoded)
                    if arr.shape != (2, 480) or not np.all(np.isfinite(arr)):
                        padded_bad += 1
            finally:
                try:
                    speaker.close()
                except Exception:
                    pass
        finally:
            try:
                enc.close()
            except Exception:
                pass
            try:
                dec.close()
            except Exception:
                pass
        roundtrip = {
            "frames": frames,
            "lookahead_samples": lookahead,
            "lookahead_ms": _round(lookahead * 1000.0 / 48000.0, 4),
            "frame_ms": 10.0,
            "approx_algorithmic_latency_ms": _round(10.0 + lookahead * 1000.0 / 48000.0, 4),
            "encode_ms": summarize_ms(enc_times),
            "decode_ms": summarize_ms(dec_times),
            "roundtrip_ms": summarize_ms(rt_times),
            "padded_decode_ms": summarize_ms(padded_dec_times),
            "packet_bytes": {
                "min": min(packet_lens) if packet_lens else None,
                "max": max(packet_lens) if packet_lens else None,
                "median": _round(float(np.median(packet_lens)), 2) if packet_lens else None,
                "limit": 200,
            },
            "encode_bad": encode_bad,
            "decode_bad": decode_bad,
            "padded_decode_bad": padded_bad,
            "padded_packets": len(padded_dec_times),
            "input_rms": _round(input_rms, 6),
            "decoded_rms": _round(decoded_rms, 6),
            "decoded_peak": _round(decoded_peak, 6),
            "decoded_energy_ratio": (
                _round(decoded_rms / input_rms, 4) if input_rms > 0 else None
            ),
            "decoded_energy_ok": energy_ok,
            "min_nonzero_peak": MIN_NONZERO_PEAK,
            "min_nonzero_rms": MIN_NONZERO_RMS,
        }
        ok = (
            encode_bad == 0 and decode_bad == 0 and padded_bad == 0
            and len(packet_lens) == frames and frames > 0
            and max(packet_lens) <= 200 and min(packet_lens) > 0
            and len(padded_dec_times) > 0
            and energy_ok
        )
        status = STATUS_PASS if ok else STATUS_FAIL
        enc_stats = roundtrip["encode_ms"]
        dec_stats = roundtrip["decode_ms"]
        rt_stats = roundtrip["roundtrip_ms"]
        summary = (
            f"frames={frames} lookahead={lookahead} samples "
            f"enc_p50={_fmt(enc_stats.get('p50_ms'))}ms enc_p99={_fmt(enc_stats.get('p99_ms'))}ms "
            f"dec_p50={_fmt(dec_stats.get('p50_ms'))}ms dec_p99={_fmt(dec_stats.get('p99_ms'))}ms "
            f"packet_max={roundtrip['packet_bytes']['max']} "
            f"decoded_rms={_fmt(decoded_rms, 5)} energy_ok={energy_ok}"
        )
        details = [
            f"Opus version: {version} lookahead={lookahead} samples "
            f"({_fmt(roundtrip['lookahead_ms'])}ms); frame=10ms",
            f"input->packet (encode): {_stat_text(enc_stats)}",
            f"packet->PCM (decode): {_stat_text(dec_stats)} "
            f"(padded 200-byte packets: {_stat_text(roundtrip['padded_decode_ms'])})",
            f"encode+decode approx: {_stat_text(rt_stats)}",
            f"decoded energy: input_rms={_fmt(input_rms, 6)} "
            f"decoded_rms={_fmt(decoded_rms, 6)} peak={_fmt(decoded_peak, 6)} "
            f"energy_ok={energy_ok}",
            "OpusEncoder/Decoder 无 flush API；flush 语义见 SpeakerReservoir/HapticDownsampler 测试。",
        ]
        add_check(
            checks, "latency", "latency.btcodec.opus_roundtrip", "Opus encode/decode roundtrip",
            status, summary, metrics=roundtrip, details=details, threshold=True,
        )
    except Exception as exc:
        err = f"{type(exc).__name__}: {exc}"
        roundtrip = {"error": err}
        add_check(
            checks, "latency", "latency.btcodec.opus_roundtrip", "Opus encode/decode roundtrip",
            STATUS_WARN, f"Opus roundtrip 失败: {err}", metrics=roundtrip, threshold=False,
        )
    results["roundtrip"] = roundtrip
    return results


def run_bridge_throughput(mods: SimpleNamespace, checks: List[CheckResult]) -> Dict[str, Any]:
    results: Dict[str, Any] = {"available": False, "throughput": [], "reason": None}
    try:
        mods.btcodec.opus_version()
    except Exception as exc:
        reason = f"libopus 不可用，跳过 BridgeBackend 吞吐测试: {type(exc).__name__}: {exc}"
        results["reason"] = reason
        add_check(
            checks, "latency", "latency.bridge.on_iso_out", "BridgeBackend.on_iso_out throughput",
            STATUS_SKIP, reason, threshold=False,
        )
        return results
    results["available"] = True
    try:
        frames = make_4ch_frames(1.0)
    except Exception as exc:
        reason = f"生成 4ch 测试音频失败: {type(exc).__name__}: {exc}"
        results["reason"] = reason
        add_check(
            checks, "latency", "latency.bridge.on_iso_out", "BridgeBackend.on_iso_out throughput",
            STATUS_WARN, reason, threshold=False,
        )
        return results
    bc = mods.btcodec
    input_frames = int(frames.shape[0])
    input_rate = max(1, int(getattr(bc, "INPUT_RATE", DSP_RATE)))
    reservoir_rate = max(1, int(getattr(bc, "RESERVOIR_RATE", 45000)))
    resampled_frames = input_frames * reservoir_rate // input_rate
    expected_opus_packets = resampled_frames // max(
        1, int(getattr(bc, "OPUS_FRAME_SAMPLES", 480))
    )
    expected_haptic_packets = resampled_frames // max(
        1, int(getattr(bc, "HAPTIC_BLOCK_SAMPLES_45K", 480))
    )
    expected_opus_bytes = int(getattr(bc, "OPUS_PAYLOAD_BYTES", 200))
    expected_haptic_bytes = int(getattr(bc, "HAPTIC_PAYLOAD_BYTES", 64))
    scenarios = (
        ("urb_1ms", 48),
        ("urb_10ms_batch", 480),
    )
    for name, chunk_frames in scenarios:
        backend = None
        fake_bt = FakeBtDevice()
        times_ms: List[float] = []
        error: Optional[str] = None
        max_opus_q = 0
        max_hap_q = 0
        try:
            backend = mods.bridge.BridgeBackend(fake_bt)
            chunk_count = int(math.ceil(frames.shape[0] / float(chunk_frames)))
            started = time.perf_counter()
            for index in range(chunk_count):
                chunk = frames[index * chunk_frames:(index + 1) * chunk_frames]
                payload = np.ascontiguousarray(chunk, dtype="<i2").tobytes()
                t0 = time.perf_counter_ns()
                backend.on_iso_out(payload)
                times_ms.append((time.perf_counter_ns() - t0) / 1e6)
                max_opus_q = max(max_opus_q, len(backend.opus_pending))
                max_hap_q = max(max_hap_q, len(backend.haptic_pending))
                if backend.iso_out_errors:
                    error = f"iso_out_errors={backend.iso_out_errors}"
                    break
            wall_s = time.perf_counter() - started
            stats = summarize_ms(times_ms)
            audio_s = frames.shape[0] / float(DSP_RATE)
            throughput_x = audio_s / wall_s if wall_s > 0 else None
            pending_limit = int(getattr(backend, "MAX_PENDING_PACKETS", 3))
            opus_pending = list(backend.opus_pending)
            haptic_pending = list(backend.haptic_pending)
            opus_accounted = int(backend.opus_drops) + len(opus_pending)
            haptic_accounted = int(backend.haptic_drops) + len(haptic_pending)
            packet_conservation_ok = (
                expected_opus_packets > 0
                and expected_haptic_packets > 0
                and opus_accounted == expected_opus_packets
                and haptic_accounted == expected_haptic_packets
            )
            opus_payloads_ok = (
                bool(opus_pending)
                and all(len(packet) == expected_opus_bytes for packet in opus_pending)
                and any(any(byte != 0 for byte in packet) for packet in opus_pending)
            )
            haptic_payloads_ok = (
                bool(haptic_pending)
                and all(len(packet) == expected_haptic_bytes for packet in haptic_pending)
                and any(any(byte != 0 for byte in packet) for packet in haptic_pending)
            )
            output_payloads_ok = opus_payloads_ok and haptic_payloads_ok
            spk_peak = float(getattr(backend, "spk_peak", 0.0))
            hap_in_peak = float(getattr(backend, "hap_in_peak", 0.0))
            input_identity_ok = (
                spk_peak >= MIN_NONZERO_PEAK
                and hap_in_peak >= MIN_NONZERO_PEAK
            )
            ok = (
                error is None
                and len(times_ms) == chunk_count
                and len(times_ms) > 0
                and max_opus_q <= pending_limit
                and max_hap_q <= pending_limit
                and throughput_x is not None
                and throughput_x >= 1.0
                and int(backend.iso_out_errors) == 0
                and packet_conservation_ok
                and output_payloads_ok
                and input_identity_ok
            )
            status = STATUS_PASS if ok else STATUS_FAIL
            summary = (
                f"{name} audio={audio_s:.2f}s wall={wall_s:.3f}s throughput={_fmt(throughput_x, 2)}x "
                f"p50={_fmt(stats.get('p50_ms'))}ms p99={_fmt(stats.get('p99_ms'))}ms "
                f"opus_q={max_opus_q}/{pending_limit} hap_q={max_hap_q}/{pending_limit} "
                f"drops={backend.opus_drops}/{backend.haptic_drops} "
                f"packets={opus_accounted}/{expected_opus_packets},"
                f"{haptic_accounted}/{expected_haptic_packets} "
                f"payloads_ok={output_payloads_ok}"
            )
            metrics = {
                "scenario": name,
                "chunk_frames": chunk_frames,
                "calls": len(times_ms),
                "audio_seconds": _round(audio_s, 3),
                "wall_seconds": _round(wall_s, 4),
                "throughput_realtime_x": _round(throughput_x, 3),
                "call_ms": stats,
                "max_opus_queue": max_opus_q,
                "max_haptic_queue": max_hap_q,
                "pending_limit": pending_limit,
                "final_opus_queue": len(opus_pending),
                "final_haptic_queue": len(haptic_pending),
                "opus_drops": int(backend.opus_drops),
                "haptic_drops": int(backend.haptic_drops),
                "opus_packets_accounted": opus_accounted,
                "haptic_packets_accounted": haptic_accounted,
                "expected_opus_packets": expected_opus_packets,
                "expected_haptic_packets": expected_haptic_packets,
                "packet_conservation_ok": packet_conservation_ok,
                "opus_payloads_ok": opus_payloads_ok,
                "haptic_payloads_ok": haptic_payloads_ok,
                "output_payloads_ok": output_payloads_ok,
                "input_identity_ok": input_identity_ok,
                "iso_out_errors": int(backend.iso_out_errors),
                "iso_out_drops": int(backend.iso_out_drops),
                "spk_peak": _round(spk_peak, 5),
                "hap_in_peak": _round(hap_in_peak, 5),
            }
            details = [
                f"calls={len(times_ms)} chunk_frames={chunk_frames} "
                f"audio={audio_s:.2f}s wall={wall_s:.3f}s",
                f"call latency: {_stat_text(stats)}",
                f"queue watermarks: opus_pending={max_opus_q}/{pending_limit} "
                f"haptic_pending={max_hap_q}/{pending_limit} "
                f"drops opus={backend.opus_drops} haptic={backend.haptic_drops}",
                f"packet conservation: opus drops+pending={opus_accounted} "
                f"expected={expected_opus_packets}; haptic drops+pending={haptic_accounted} "
                f"expected={expected_haptic_packets}; payloads_ok={output_payloads_ok}; "
                f"input_peak_ok={input_identity_ok}",
                "未启动 stream 线程时 pending 队列达到上限并计入 drop 是预期边界行为。",
            ]
            add_check(
                checks, "latency", f"latency.bridge.{name}", f"BridgeBackend.on_iso_out {name}",
                status, summary, metrics=metrics, details=details, threshold=True,
            )
            results["throughput"].append(metrics)
        except Exception as exc:
            error = f"{type(exc).__name__}: {exc}"
            add_check(
                checks, "latency", f"latency.bridge.{name}", f"BridgeBackend.on_iso_out {name}",
                STATUS_WARN, f"BridgeBackend 测试失败: {error}",
                metrics={"scenario": name, "error": error}, threshold=False,
            )
            results["throughput"].append({"scenario": name, "error": error})
        finally:
            _close_bridge_backend(backend)
    return results


def _recv_exact(sock: socket.socket, size: int) -> bytes:
    data = bytearray()
    while len(data) < size:
        chunk = sock.recv(size - len(data))
        if not chunk:
            raise EOFError(f"socket closed after {len(data)}/{size} bytes")
        data.extend(chunk)
    return bytes(data)


def _usbip_open_import(sock: socket.socket, proto: Any, busid: str = USBIP_BUSID) -> Any:
    sock.sendall(proto.encode_op_req_import(busid))
    header = _recv_exact(sock, 8)
    version, code, status = proto.decode_op_header(header)
    if code != proto.OP_REP_IMPORT:
        raise RuntimeError(f"unexpected USB/IP reply code=0x{code:04x}")
    if status != 0:
        raise RuntimeError(f"USB/IP import rejected status={status}")
    body = _recv_exact(sock, 312)
    status2, device = proto.decode_op_rep_import(header + body)
    if status2 != 0 or device is None:
        raise RuntimeError(f"USB/IP import failed status={status2}")
    return device


def _usbip_iso_out_urb(
    proto: Any,
    seqnum: int,
    start_frame: int,
    data: bytes,
    packets: int,
    *,
    ep: int = 1,
) -> bytes:
    packets = max(1, int(packets))
    packet_len = len(data) // packets
    if packet_len <= 0:
        raise ValueError("ISO OUT data too short for packet count")
    iso_packets = [proto.IsoPacket(i * packet_len, packet_len) for i in range(packets)]
    return proto.encode_cmd_submit(
        seqnum=seqnum,
        direction=proto.USBIP_DIR_OUT,
        ep=ep,
        setup=b"\x00" * 8,
        out_data=data,
        iso_packets=iso_packets,
        transfer_buffer_length=len(data),
        start_frame=int(start_frame),
        number_of_packets=packets,
    )


def _usbip_recv_iso_out_reply(sock: socket.socket, proto: Any) -> Any:
    header = _recv_exact(sock, proto.HEADER_SIZE)
    fields = struct.unpack(">IIIIIiiiiiII", header)
    if fields[0] != proto.RET_SUBMIT:
        raise RuntimeError(f"expected RET_SUBMIT, got command={fields[0]}")
    packets = fields[8]
    iso_count = 0 if proto.is_non_iso(packets) else int(packets)
    if iso_count < 0:
        raise RuntimeError(f"invalid ISO packet count {iso_count}")
    iso_raw = _recv_exact(sock, iso_count * proto.ISO_DESCRIPTOR_SIZE) if iso_count > 0 else b""
    return proto.decode_ret_submit(header + iso_raw, payload_length=0)


def run_usbip_latency(mods: SimpleNamespace, checks: List[CheckResult]) -> Dict[str, Any]:
    results: Dict[str, Any] = {"ok": False, "cleanup": {}}
    proto = mods.usbip_protocol
    server_mod = mods.usbip_server
    server = None
    sock = None
    backend = None
    cleanup_info: Dict[str, Any] = {
        "socket_closed": False,
        "server_stopped": False,
        "errors": [],
    }
    error: Optional[str] = None
    pace_lags: List[float] = []
    cadence_errors: List[float] = []
    first_reply_ms: List[float] = []
    batch_spans_ms: List[float] = []
    pressure_metrics: Dict[str, Any] = {}
    pace_ok = False
    pressure_ok = False
    cleanup_ok = False
    try:
        base = server_mod.DeviceBackend

        class _IsoBenchBackend(base):  # type: ignore[misc, valid-type]
            def __init__(self) -> None:
                try:
                    super().__init__()
                except Exception:
                    pass
                self.lock = threading.Lock()
                self.submit_count = 0
                self.total_bytes = 0

            def submit_iso_out(self, frames: bytes) -> None:
                with self.lock:
                    self.submit_count += 1
                    self.total_bytes += len(frames)

            def on_iso_out(self, frames: bytes) -> None:
                self.submit_iso_out(frames)

        backend = _IsoBenchBackend()
        server = server_mod.UsbipServer(backend, host=USBIP_HOST, port=0, client_timeout=5.0)
        server.start()
        sock = socket.create_connection((USBIP_HOST, server.port), timeout=3.0)
        sock.settimeout(3.0)
        device = _usbip_open_import(sock, proto, USBIP_BUSID)
        results["device"] = {
            "busid": getattr(device, "busid", USBIP_BUSID),
            "idVendor": int(getattr(device, "idVendor", 0)),
            "idProduct": int(getattr(device, "idProduct", 0)),
        }

        seq = 1
        frame = 0
        n_pkts = 4
        data_len = 192
        data = bytes((i * 7 + 3) & 0xFF for i in range(data_len))

        # 预热一个 URB，确认服务端/协议路径正常。
        warm_pkt = _usbip_iso_out_urb(proto, seq, frame, data, n_pkts)
        seq += 1
        frame = (frame + n_pkts) & 0x7FF
        sock.sendall(warm_pkt)
        warm_reply = _usbip_recv_iso_out_reply(sock, proto)
        if warm_reply.status != 0:
            raise RuntimeError(f"USB/IP warmup failed status={warm_reply.status}")
        time.sleep(0.015)

        # 12 个 URB / 批，每个 4 个 ISO 包 => 首末到达跨度约 44ms；共 3 批。
        n_urbs = 12
        for _batch in range(3):
            packets: List[bytes] = []
            seq_list: List[int] = []
            for i in range(n_urbs):
                seq_list.append(seq)
                seq += 1
                packets.append(_usbip_iso_out_urb(proto, seq_list[-1], frame, data, n_pkts))
                frame = (frame + n_pkts) & 0x7FF
            send_start = time.perf_counter_ns()
            sock.sendall(b"".join(packets))
            arrivals: List[int] = []
            for i, expected_seq in enumerate(seq_list):
                reply = _usbip_recv_iso_out_reply(sock, proto)
                recv_at = time.perf_counter_ns()
                if reply.seqnum != expected_seq:
                    raise RuntimeError(f"USB/IP reply seq mismatch: {reply.seqnum} != {expected_seq}")
                if reply.status != 0 or reply.actual_length != data_len:
                    raise RuntimeError(
                        f"USB/IP ISO OUT reply error status={reply.status} actual={reply.actual_length}"
                    )
                if len(reply.iso_packets) != n_pkts:
                    raise RuntimeError(
                        f"USB/IP ISO reply packets={len(reply.iso_packets)} expected={n_pkts}"
                    )
                if any(int(p.actual_length) != 48 or int(p.status) != 0 for p in reply.iso_packets):
                    raise RuntimeError("USB/IP ISO packet descriptor mismatch")
                arrivals.append(recv_at)
                raw_lag = (recv_at - send_start) / 1e6 - i * n_pkts * 1.0
                # Keep signed lag so early/burst delivery cannot be hidden
                # by clamping negative values to zero.
                pace_lags.append(raw_lag)
            batch_spans_ms.append((arrivals[-1] - arrivals[0]) / 1e6)
            first_reply_ms.append((arrivals[0] - send_start) / 1e6)
            for i in range(1, n_urbs):
                cadence_errors.append(
                    (arrivals[i] - arrivals[0]) / 1e6 - i * n_pkts * 1.0
                )
            # 让服务端 _iso_clock 的 next_due 过去，避免下一批首个 URB 被上一批节拍推迟。
            time.sleep(0.012)

        pace_stats = summarize_ms(pace_lags)
        pace_abs_stats = summarize_ms([abs(value) for value in pace_lags])
        cadence_stats = summarize_ms(cadence_errors)
        cadence_abs_stats = summarize_ms(
            [abs(value) for value in cadence_errors]
        )
        first_stats = summarize_ms(first_reply_ms)
        span_stats = summarize_ms(batch_spans_ms)
        expected_batch_span_ms = float((n_urbs - 1) * n_pkts)
        span_min_ms = expected_batch_span_ms * PACER_SPAN_MIN_FRACTION
        span_max_ms = (
            expected_batch_span_ms * PACER_SPAN_MAX_FACTOR
            + PACER_SPAN_EXTRA_MS
        )
        span_ok = (
            len(batch_spans_ms) > 0
            and all(span_min_ms <= span <= span_max_ms
                    for span in batch_spans_ms)
        )
        pace_lag_ok = (
            _stats_has_data(pace_stats)
            and _stats_has_data(pace_abs_stats)
            and pace_stats.get("p99_ms") is not None
            and pace_stats.get("min_ms") is not None
            and pace_abs_stats.get("p99_ms") is not None
            and float(pace_stats["p99_ms"]) <= PACER_LAG_LIMIT_MS
            and float(pace_stats["min_ms"]) >= -PACER_LAG_LIMIT_MS
            and float(pace_abs_stats["p99_ms"]) <= PACER_LAG_LIMIT_MS
        )
        cadence_ok = (
            _stats_has_data(cadence_abs_stats)
            and cadence_abs_stats.get("p99_ms") is not None
            and float(cadence_abs_stats["p99_ms"]) <= PACER_CADENCE_LIMIT_MS
        )
        first_reply_ok = (
            _stats_has_data(first_stats)
            and first_stats.get("max_ms") is not None
            and float(first_stats["max_ms"]) <= PACER_FIRST_REPLY_LIMIT_MS
        )
        pace_ok = pace_lag_ok and cadence_ok and span_ok and first_reply_ok
        add_check(
            checks, "latency", "latency.usbip.pacer", "USB/IP loopback pacer scheduling latency",
            STATUS_PASS if pace_ok else STATUS_FAIL,
            f"URBs={len(pace_lags)} pacer_lag p50={_fmt(pace_stats.get('p50_ms'))}ms "
            f"p95={_fmt(pace_stats.get('p95_ms'))}ms p99={_fmt(pace_stats.get('p99_ms'))}ms "
            f"min={_fmt(pace_stats.get('min_ms'))}ms max={_fmt(pace_stats.get('max_ms'))}ms "
            f"cadence_abs_p99={_fmt(cadence_abs_stats.get('p99_ms'))}ms "
            f"span={_fmt(span_stats.get('min_ms'))}..{_fmt(span_stats.get('max_ms'))}ms "
            f"first_max={_fmt(first_stats.get('max_ms'))}ms "
            f"span_ok={span_ok} cadence_ok={cadence_ok} first_ok={first_reply_ok}",
            metrics={
                "host": USBIP_HOST,
                "port": int(getattr(server, "port", 0)),
                "pacer_lag_ms": pace_stats,
                "pacer_lag_abs_ms": pace_abs_stats,
                "cadence_error_ms": cadence_stats,
                "cadence_abs_error_ms": cadence_abs_stats,
                "batch_span_ms": span_stats,
                "batch_spans_ms": [_round(value, 4) for value in batch_spans_ms],
                "expected_batch_span_ms": expected_batch_span_ms,
                "span_min_ms": span_min_ms,
                "span_max_ms": span_max_ms,
                "first_reply_ms": first_stats,
                "limit_ms": PACER_LAG_LIMIT_MS,
                "cadence_limit_ms": PACER_CADENCE_LIMIT_MS,
                "first_reply_limit_ms": PACER_FIRST_REPLY_LIMIT_MS,
                "pace_lag_ok": pace_lag_ok,
                "cadence_ok": cadence_ok,
                "span_ok": span_ok,
                "first_reply_ok": first_reply_ok,
            },
            details=[
                "每批 12 个 ISO OUT URB，每个 URB 4 个 ISO 包（pacer 调度步进 4ms）。",
                f"pacer_lag (signed): {_stat_text(pace_stats)}",
                f"cadence_error (signed): {_stat_text(cadence_stats)}",
                f"cadence_abs: {_stat_text(cadence_abs_stats)}",
                f"batch arrival span: {_stat_text(span_stats)} expected={_fmt(expected_batch_span_ms)}ms "
                f"bounds=[{_fmt(span_min_ms)}ms, {_fmt(span_max_ms)}ms]",
                f"first reply send->recv: {_stat_text(first_stats)} "
                f"limit={_fmt(PACER_FIRST_REPLY_LIMIT_MS)}ms",
            ],
            threshold=True,
        )

        # 队列压力：默认 per-endpoint 上限 16，一次投递 limit+8 个 URB 触发 STALL 拒绝。
        before_rejected = int(getattr(server, "iso_pace_rejected", 0))
        with backend.lock:
            before_submits = backend.submit_count
        limit = getattr(server, "iso_pace_max_per_endpoint", None)
        if limit is None:
            limit = getattr(server_mod, "ISO_PACE_MAX_PER_ENDPOINT", 16)
        limit = max(1, int(limit))
        burst_n = limit + 8
        burst_packets: List[bytes] = []
        burst_seqs = set()
        for _ in range(burst_n):
            burst_seqs.add(seq)
            burst_packets.append(_usbip_iso_out_urb(proto, seq, frame, data, n_pkts))
            seq += 1
            frame = (frame + n_pkts) & 0x7FF
        sock.sendall(b"".join(burst_packets))
        replies: Dict[int, Any] = {}
        deadline = time.monotonic() + 3.0
        while len(replies) < burst_n and time.monotonic() < deadline:
            try:
                reply = _usbip_recv_iso_out_reply(sock, proto)
            except socket.timeout:
                break
            if reply.seqnum in burst_seqs:
                replies[reply.seqnum] = reply
        accepted = sum(1 for item in replies.values() if item.status == 0)
        stalled = sum(1 for item in replies.values() if item.status == proto.STATUS_STALL)
        missing = burst_n - len(replies)
        server_rejected = int(getattr(server, "iso_pace_rejected", 0)) - before_rejected
        with backend.lock:
            backend_delta = backend.submit_count - before_submits
        pressure_ok = (
            missing == 0
            and stalled > 0
            and server_rejected == stalled
            and backend_delta == accepted
            and accepted > 0
        )
        pressure_metrics = {
            "limit_per_endpoint": limit,
            "submitted": burst_n,
            "accepted": accepted,
            "stalled": stalled,
            "missing_replies": missing,
            "server_iso_pace_rejected": server_rejected,
            "backend_submits": backend_delta,
            "reply_status": {
                "ok": accepted,
                "stall": stalled,
            },
        }
        add_check(
            checks, "latency", "latency.usbip.queue_pressure", "USB/IP pacer queue rejection",
            STATUS_PASS if pressure_ok else STATUS_FAIL,
            f"limit={limit} burst={burst_n} accepted={accepted} stalled={stalled} "
            f"server_rejected={server_rejected} missing={missing}",
            metrics=pressure_metrics,
            details=[
                f"一次性发送 {burst_n} 个 ISO OUT URB（每个 {n_pkts} 包），"
                f"每端点 pacer 上限 {limit}。",
                "服务端对超出 pacing 队列上限的 URB 返回 STALL (-32)，不静默丢包。",
            ],
            threshold=True,
        )
        results.update({
            "pacer": pace_stats,
            "pressure": pressure_metrics,
        })
    except Exception as exc:
        error = f"{type(exc).__name__}: {exc}"
        results["error"] = error
        add_check(
            checks, "latency", "latency.usbip.loopback", "USB/IP loopback benchmark",
            STATUS_WARN, f"USB/IP loopback 测试降级: {error}",
            metrics={"error": error, "host": USBIP_HOST}, threshold=False,
        )
    finally:
        if sock is not None:
            try:
                sock.close()
                cleanup_info["socket_closed"] = True
            except Exception as exc:
                cleanup_info["errors"].append(f"socket.close: {type(exc).__name__}: {exc}")
        if server is not None:
            try:
                server.stop()
                cleanup_info["server_stopped"] = True
            except Exception as exc:
                cleanup_info["errors"].append(f"server.stop: {type(exc).__name__}: {exc}")
        cleanup_info["socket_created"] = sock is not None
        cleanup_info["server_created"] = server is not None
        results["cleanup"] = cleanup_info
        socket_ok = cleanup_info["socket_closed"] if sock is not None else True
        server_ok = cleanup_info["server_stopped"] if server is not None else True
        cleanup_ok = socket_ok and server_ok and not cleanup_info["errors"]
        results["cleanup_ok"] = cleanup_ok
        results["pace_ok"] = bool(pace_ok)
        results["pressure_ok"] = bool(pressure_ok)
        results["ok"] = bool(
            pace_ok and pressure_ok and cleanup_ok and error is None
        )
        add_check(
            checks, "latency", "latency.usbip.cleanup", "USB/IP loopback cleanup",
            STATUS_PASS if cleanup_ok else STATUS_FAIL,
            f"socket_created={cleanup_info['socket_created']} "
            f"socket_closed={cleanup_info['socket_closed']} "
            f"server_created={cleanup_info['server_created']} "
            f"server_stopped={cleanup_info['server_stopped']} "
            f"errors={len(cleanup_info['errors'])}",
            metrics={"cleanup": cleanup_info},
            details=list(cleanup_info["errors"]),
            threshold=False,
        )
    return results


def run_simulated_latency(mods: SimpleNamespace, args: argparse.Namespace, checks: List[CheckResult]) -> Dict[str, Any]:
    results: Dict[str, Any] = {}
    try:
        results["haptic"] = run_haptic_latency(mods, args, checks)
    except Exception as exc:
        add_check(
            checks, "latency", "latency.haptic", "HapticEngine latency",
            STATUS_WARN, f"HapticEngine 测试异常: {type(exc).__name__}: {exc}",
            threshold=False,
        )
        results["haptic"] = []
    try:
        results["btcodec"] = run_bt_codec(mods, checks)
    except Exception as exc:
        add_check(
            checks, "latency", "latency.btcodec", "BT codec latency",
            STATUS_WARN, f"BT codec 测试异常: {type(exc).__name__}: {exc}",
            threshold=False,
        )
        results["btcodec"] = {"available": False, "reason": str(exc)}
    try:
        results["bridge"] = run_bridge_throughput(mods, checks)
    except Exception as exc:
        add_check(
            checks, "latency", "latency.bridge", "BridgeBackend throughput",
            STATUS_WARN, f"BridgeBackend 测试异常: {type(exc).__name__}: {exc}",
            threshold=False,
        )
        results["bridge"] = {"available": False, "reason": str(exc)}
    try:
        results["usbip"] = run_usbip_latency(mods, checks)
    except Exception as exc:
        add_check(
            checks, "latency", "latency.usbip", "USB/IP loopback",
            STATUS_WARN, f"USB/IP 测试异常: {type(exc).__name__}: {exc}",
            threshold=False,
        )
        results["usbip"] = {"ok": False, "error": str(exc)}
    return results


# ---------------------------------------------------------------------------
# 性能 / 内存稳定性
# ---------------------------------------------------------------------------


def run_performance(
    mods: SimpleNamespace,
    args: argparse.Namespace,
    checks: List[CheckResult],
    import_metrics: Dict[str, Any],
) -> Dict[str, Any]:
    results: Dict[str, Any] = {"import_metrics": import_metrics, "long_run": None}
    hop = int(getattr(mods.dsp, "HOP", DSP_HOP))
    rate = int(getattr(mods.dsp, "RATE", DSP_RATE))
    blocks = int(args.blocks) if int(args.blocks) > 0 else max(1, int(math.ceil(float(args.duration) * rate / hop)))
    budget_ms, max_over_budget_ratio = _resolve_realtime_thresholds(args)

    # 预热（不计入稳定性样本）。
    try:
        warm_l, warm_r = make_haptic_signal("mix", 10, hop=hop, rate=rate, seed=301)
        warm = mods.dsp.HapticEngine()
        for i in range(10):
            warm.process(warm_l[i * hop:(i + 1) * hop], warm_r[i * hop:(i + 1) * hop])
    except Exception:
        pass

    left, right = make_haptic_signal("mix", blocks, hop=hop, rate=rate, seed=302)
    gc.collect()
    rss_before = rss_snapshot_mb()
    cpu_before = cpu_snapshot()
    objects_before = len(gc.get_objects())
    engine = mods.dsp.HapticEngine()

    # Controlled Python-allocation baseline for this long-run only.  Numpy
    # buffers may not be fully visible to tracemalloc, so it supplements the
    # /proc RSS / VmHWM-delay measurements instead of replacing them.
    tracing_started = False
    py_mem_before: Optional[int] = None
    py_peak_before: Optional[int] = None
    try:
        if not tracemalloc.is_tracing():
            tracemalloc.start()
            tracing_started = True
        current, peak = tracemalloc.get_traced_memory()
        py_mem_before = int(current)
        py_peak_before = int(peak)
    except Exception:
        py_mem_before = None
        py_peak_before = None

    times_ms: List[float] = []
    sampled_rss: List[float] = []
    max_abs = 0.0
    output_sumsq = 0.0
    output_samples = 0
    finite = True
    shape_ok = True
    error: Optional[str] = None
    wall_start = time.perf_counter()
    sample_every = max(1, blocks // 20)
    for i in range(blocks):
        lb = left[i * hop:(i + 1) * hop]
        rb = right[i * hop:(i + 1) * hop]
        t0 = time.perf_counter_ns()
        try:
            wl, wr = engine.process(lb, rb)
        except Exception as exc:
            error = f"{type(exc).__name__}: {exc}"
            break
        times_ms.append((time.perf_counter_ns() - t0) / 1e6)
        try:
            arr_l = np.asarray(wl)
            arr_r = np.asarray(wr)
            if arr_l.shape != (hop,) or arr_r.shape != (hop,):
                shape_ok = False
            if not (np.all(np.isfinite(arr_l)) and np.all(np.isfinite(arr_r))):
                finite = False
            else:
                max_abs = max(max_abs, float(np.max(np.abs(arr_l))), float(np.max(np.abs(arr_r))))
                flat_l = np.asarray(arr_l, dtype=np.float64).ravel()
                flat_r = np.asarray(arr_r, dtype=np.float64).ravel()
                output_sumsq += float(np.dot(flat_l, flat_l) + np.dot(flat_r, flat_r))
                output_samples += int(flat_l.size + flat_r.size)
        except Exception as exc:
            error = f"{type(exc).__name__}: {exc}"
            break
        if (i + 1) % sample_every == 0:
            snap = rss_snapshot_mb().get("rss_mb")
            if snap is not None:
                sampled_rss.append(float(snap))
    wall_s = time.perf_counter() - wall_start
    gc.collect()
    py_mem_after: Optional[int] = None
    py_peak_after: Optional[int] = None
    if py_mem_before is not None:
        try:
            current, peak = tracemalloc.get_traced_memory()
            py_mem_after = int(current)
            py_peak_after = int(peak)
        except Exception:
            py_mem_after = None
            py_peak_after = None
    if tracing_started:
        try:
            tracemalloc.stop()
        except Exception:
            pass
    rss_after = rss_snapshot_mb()
    cpu_after = cpu_snapshot()
    objects_after = len(gc.get_objects())

    budget_eval = _evaluate_realtime_budget(
        times_ms, budget_ms, max_over_budget_ratio
    )
    stats = budget_eval["stats"]
    over_budget = budget_eval["over_budget_blocks"]
    over_budget_ratio = budget_eval["over_budget_ratio"]
    sustained_ok = budget_eval["sustained_ok"]
    single_max_over_budget = budget_eval["single_max_over_budget"]
    output_rms = (
        math.sqrt(output_sumsq / float(output_samples))
        if output_samples > 0 else 0.0
    )
    peak_ok = max_abs <= 1.0 + 1e-5
    output_exists_ok = (
        max_abs >= MIN_NONZERO_PEAK and output_rms >= MIN_NONZERO_RMS
    )
    latency_ok = (
        error is None
        and finite
        and shape_ok
        and peak_ok
        and sustained_ok
        and output_exists_ok
    )

    sampled_peak = max(sampled_rss) if sampled_rss else rss_after.get("rss_mb")
    rss_delta = _delta(rss_after.get("rss_mb"), rss_before.get("rss_mb"))
    cpu_delta_ms = _cpu_delta_ms(cpu_before, cpu_after)
    vm_hwm_delta_mb = _delta(rss_after.get("hwm_mb"), rss_before.get("hwm_mb"))
    sampled_peak_delta_mb = _delta(sampled_peak, rss_before.get("rss_mb"))
    py_alloc_delta_mb = (
        _round((py_mem_after - py_mem_before) / (1024.0 * 1024.0), 4)
        if py_mem_before is not None and py_mem_after is not None else None
    )
    py_alloc_peak_delta_mb = (
        _round((py_peak_after - py_peak_before) / (1024.0 * 1024.0), 4)
        if tracing_started and py_peak_before is not None and py_peak_after is not None
        else None
    )
    proc_rss_available = (
        rss_before.get("rss_mb") is not None
        and rss_after.get("rss_mb") is not None
        and rss_delta is not None
    )
    traced_available = py_alloc_delta_mb is not None

    growth_values: List[float] = []
    if proc_rss_available:
        for value in (rss_delta, vm_hwm_delta_mb, sampled_peak_delta_mb):
            if value is not None:
                growth_values.append(float(value))
    if traced_available:
        for value in (py_alloc_delta_mb, py_alloc_peak_delta_mb):
            if value is not None:
                growth_values.append(float(value))
    if proc_rss_available:
        memory_ok: Optional[bool] = all(
            value <= MEMORY_GROWTH_LIMIT_MB for value in growth_values
        )
        memory_status = STATUS_PASS if memory_ok else STATUS_FAIL
        memory_threshold = True
        memory_reason: Optional[str] = None
    elif traced_available:
        memory_ok = None
        if growth_values and not all(
            value <= MEMORY_GROWTH_LIMIT_MB for value in growth_values
        ):
            memory_status = STATUS_WARN
            memory_reason = (
                "tracemalloc 增量超过阈值但 /proc/self/status RSS 不可用；"
                "降级 WARN 而非 PASS"
            )
        else:
            memory_status = STATUS_INFO
            memory_reason = (
                "/proc/self/status RSS 不可用；仅提供 tracemalloc 信息，"
                "不判定为 PASS"
            )
        memory_threshold = False
    else:
        memory_ok = None
        memory_status = STATUS_SKIP
        memory_threshold = False
        memory_reason = (
            "/proc/self/status 与 tracemalloc 均不可用，跳过内存稳定性阈值检查"
        )

    metrics = {
        "blocks": blocks,
        "input_seconds": _round(blocks * hop / float(rate), 3),
        "wall_seconds": _round(wall_s, 4),
        "stats_ms": stats,
        "realtime_budget_ms": budget_ms,
        "max_over_budget_ratio": max_over_budget_ratio,
        "over_budget_blocks": over_budget,
        "over_budget_ratio": _round(over_budget_ratio, 6),
        "sustained_budget_ok": sustained_ok,
        "single_max_over_budget": single_max_over_budget,
        "output_peak": _round(max_abs, 6),
        "output_rms": _round(output_rms, 6),
        "min_nonzero_peak": MIN_NONZERO_PEAK,
        "min_nonzero_rms": MIN_NONZERO_RMS,
        "rss_before_mb": rss_before.get("rss_mb"),
        "rss_after_mb": rss_after.get("rss_mb"),
        "rss_delta_mb": rss_delta,
        "sampled_peak_rss_mb": _round(sampled_peak, 3) if sampled_peak is not None else None,
        "sampled_peak_delta_mb": sampled_peak_delta_mb,
        "vm_hwm_before_mb": rss_before.get("hwm_mb"),
        "vm_hwm_after_mb": rss_after.get("hwm_mb"),
        "vm_hwm_delta_mb": vm_hwm_delta_mb,
        "py_alloc_delta_mb": py_alloc_delta_mb,
        "py_alloc_peak_delta_mb": py_alloc_peak_delta_mb,
        "tracemalloc_available": traced_available,
        "proc_rss_available": proc_rss_available,
        "memory_ok": memory_ok,
        "memory_status": memory_status,
        "memory_reason": memory_reason,
        "cpu_delta_ms": cpu_delta_ms,
        "objects_before": objects_before,
        "objects_after": objects_after,
        "objects_delta": objects_after - objects_before,
        "memory_growth_limit_mb": MEMORY_GROWTH_LIMIT_MB,
        "finite": finite,
        "shape_ok": shape_ok,
        "error": error,
    }
    results["long_run"] = metrics

    import_rss_available = (
        import_metrics.get("rss_before_mb") is not None
        and import_metrics.get("rss_after_mb") is not None
        and import_metrics.get("rss_delta_mb") is not None
    )
    if import_rss_available:
        import_status = STATUS_INFO
        import_summary = (
            f"import {_fmt(import_metrics.get('import_ms'))}ms "
            f"RSS {_fmt(import_metrics.get('rss_before_mb'), 2)}->"
            f"{_fmt(import_metrics.get('rss_after_mb'), 2)} MiB "
            f"(delta {_fmt(import_metrics.get('rss_delta_mb'))} MiB) "
            f"CPU delta={_fmt(import_metrics.get('cpu_delta_ms'))}ms "
            "(informational only, no threshold)"
        )
        import_details = [
            f"导入 ds5 模块前 RSS={_fmt(import_metrics.get('rss_before_mb'), 2)} MiB, "
            f"导入后 RSS={_fmt(import_metrics.get('rss_after_mb'), 2)} MiB",
            f"CPU time delta (process_time)={_fmt(import_metrics.get('cpu_delta_ms'))}ms",
            f"measurement source={import_metrics.get('source')} "
            f"isolated={import_metrics.get('isolated')}",
            f"scope: {import_metrics.get('scope')}",
            "import_memory 为纯信息项（INFO），不参与阈值 PASS/FAIL 判定。",
        ]
    else:
        import_status = STATUS_SKIP
        import_summary = (
            "RSS unavailable (/proc/self/status missing); "
            "import memory is not reported as PASS"
        )
        import_details = [
            f"measurement source={import_metrics.get('source')} "
            f"isolated={import_metrics.get('isolated')}",
            f"measurement_error={import_metrics.get('measurement_error')}",
            "缺少 /proc/self/status 指标，导入内存检查降级为 SKIP。",
        ]
    add_check(
        checks, "performance", "performance.import_memory", "ds5 import RSS/CPU delta",
        import_status,
        import_summary,
        metrics=import_metrics,
        details=import_details,
        threshold=False,
    )

    memory_summary = (
        f"blocks={blocks} RSS delta={_fmt(rss_delta)} MiB "
        f"sampled_peak_delta={_fmt(sampled_peak_delta_mb)} MiB "
        f"VmHWM delta={_fmt(vm_hwm_delta_mb)} MiB "
        f"py_alloc_delta={_fmt(py_alloc_delta_mb)} MiB "
        f"limit={MEMORY_GROWTH_LIMIT_MB} MiB status={memory_status}"
    )
    if memory_reason:
        memory_summary += f" reason={memory_reason}"
    add_check(
        checks, "performance", "performance.memory_stability", "Long-run memory stability",
        memory_status,
        memory_summary,
        metrics={
            "blocks": blocks,
            "rss_before_mb": rss_before.get("rss_mb"),
            "rss_after_mb": rss_after.get("rss_mb"),
            "rss_delta_mb": rss_delta,
            "sampled_peak_rss_mb": metrics["sampled_peak_rss_mb"],
            "sampled_peak_delta_mb": sampled_peak_delta_mb,
            "vm_hwm_before_mb": rss_before.get("hwm_mb"),
            "vm_hwm_after_mb": rss_after.get("hwm_mb"),
            "vm_hwm_delta_mb": vm_hwm_delta_mb,
            "py_alloc_delta_mb": py_alloc_delta_mb,
            "py_alloc_peak_delta_mb": py_alloc_peak_delta_mb,
            "proc_rss_available": proc_rss_available,
            "tracemalloc_available": traced_available,
            "memory_ok": memory_ok,
            "memory_status": memory_status,
            "memory_reason": memory_reason,
            "limit_mb": MEMORY_GROWTH_LIMIT_MB,
            "cpu_delta_ms": cpu_delta_ms,
            "objects_delta": objects_after - objects_before,
        },
        details=[
            f"RSS: {_fmt(rss_before.get('rss_mb'), 2)} -> "
            f"{_fmt(rss_after.get('rss_mb'), 2)} MiB; "
            f"delta={_fmt(rss_delta)} MiB (相对本次长跑前基线)",
            f"采样峰值 RSS={_fmt(sampled_peak, 2)} MiB "
            f"(相对基线 delta={_fmt(sampled_peak_delta_mb)} MiB)",
            f"VmHWM: {_fmt(rss_before.get('hwm_mb'), 2)} -> "
            f"{_fmt(rss_after.get('hwm_mb'), 2)} MiB; delta={_fmt(vm_hwm_delta_mb)} MiB "
            "(绝对 VmHWM 含整个进程生命周期，仅使用增量/相对基线进行判定)",
            f"tracemalloc: current_delta={_fmt(py_alloc_delta_mb)} MiB "
            f"peak_delta={_fmt(py_alloc_peak_delta_mb)} MiB "
            "(仅 Python 分配，numpy 缓冲可能未完全计入)",
            "基线口径: 在长跑循环前 gc 后独立快照；all/simulated 模式下 performance 先于"
            "其他模拟段执行；导入内存另由独立子进程测量。",
            f"CPU time delta={_fmt(cpu_delta_ms)}ms wall={_fmt(wall_s)}s",
        ],
        threshold=memory_threshold,
    )

    latency_status = STATUS_PASS if latency_ok else STATUS_FAIL
    latency_summary = (
        f"blocks={blocks} {_stat_text(stats)} "
        f"over_budget={over_budget}/{blocks} ratio={_fmt(over_budget_ratio)} "
        f"output_peak={_fmt(max_abs, 4)} output_rms={_fmt(output_rms, 5)}"
    )
    add_check(
        checks, "performance", "performance.latency_stability", "Long-run haptic latency stability",
        latency_status,
        latency_summary,
        metrics={
            "blocks": blocks,
            "input_seconds": _round(blocks * hop / float(rate), 3),
            "stats_ms": stats,
            "over_budget_blocks": over_budget,
            "over_budget_ratio": _round(over_budget_ratio, 6),
            "realtime_budget_ms": budget_ms,
            "max_over_budget_ratio": max_over_budget_ratio,
            "sustained_budget_ok": sustained_ok,
            "single_max_over_budget": single_max_over_budget,
            "output_peak": _round(max_abs, 6),
            "output_rms": _round(output_rms, 6),
            "min_nonzero_peak": MIN_NONZERO_PEAK,
            "min_nonzero_rms": MIN_NONZERO_RMS,
            "finite": finite,
            "shape_ok": shape_ok,
            "error": error,
        },
        details=[
            f"每块 480 样本，输入总时长 {_fmt(blocks * hop / float(rate))}s",
            f"latency: {_stat_text(stats)} over_budget={over_budget}/{blocks} "
            f"ratio={_fmt(over_budget_ratio)}",
            f"sustained_budget: p99<={_fmt(budget_ms)}ms 或 "
            f"over_budget_ratio<={_fmt(max_over_budget_ratio)}；"
            "单次 max 仅作 INFO/WARN 展示，不单独判 FAIL",
            f"output_peak={_fmt(max_abs, 6)} output_rms={_fmt(output_rms, 6)} "
            f"(min_peak={MIN_NONZERO_PEAK}, min_rms={MIN_NONZERO_RMS})",
        ],
        threshold=True,
    )
    return results


# ---------------------------------------------------------------------------
# 协议 / 队列边界
# ---------------------------------------------------------------------------


def _bridge_constants(mods: SimpleNamespace) -> Dict[str, Any]:
    cls = mods.bridge.BridgeBackend
    return {
        "ISO_OUT_QUEUE_MAX": getattr(cls, "ISO_OUT_QUEUE_MAX", None),
        "MAX_PENDING_PACKETS": getattr(cls, "MAX_PENDING_PACKETS", None),
        "HID_IN_QUEUE_MAX": getattr(cls, "HID_IN_QUEUE_MAX", None),
        "ISO_PACE_MAX_PER_ENDPOINT": getattr(mods.usbip_server, "ISO_PACE_MAX_PER_ENDPOINT", None),
        "ISO_PACE_MAX_GLOBAL": getattr(mods.usbip_server, "ISO_PACE_MAX_GLOBAL", None),
        "USBIP_MAX_ISO_PACKETS": getattr(mods.usbip_protocol, "USBIP_MAX_ISO_PACKETS", None),
        "USBIP_MAX_TRANSFER": getattr(mods.usbip_protocol, "USBIP_MAX_TRANSFER", None),
        "OPUS_PAYLOAD_BYTES": getattr(mods.btcodec, "OPUS_PAYLOAD_BYTES", None),
        "HAPTIC_PAYLOAD_BYTES": getattr(mods.btcodec, "HAPTIC_PAYLOAD_BYTES", None),
    }


def _bridge_backend_available(mods: SimpleNamespace) -> Tuple[bool, Optional[str]]:
    try:
        mods.btcodec.opus_version()
        # 仅检查类导入/构造依赖；实际构造在各测试中完成。
        return True, None
    except Exception as exc:
        return False, f"{type(exc).__name__}: {exc}"


def _boundary_constants(mods: SimpleNamespace, checks: List[CheckResult]) -> Dict[str, Any]:
    constants = _bridge_constants(mods)
    invalid = [key for key, value in constants.items() if value is not None and (not isinstance(value, int) or value <= 0)]
    missing = [key for key, value in constants.items() if value is None]
    status = STATUS_PASS if not invalid and not missing else (STATUS_FAIL if invalid else STATUS_WARN)
    add_check(
        checks, "boundary", "boundary.constants", "Queue/protocol constants",
        status,
        " ".join(f"{key}={value}" for key, value in constants.items()),
        metrics=constants,
        details=[f"missing={missing}", f"invalid={invalid}"],
        threshold=False,
    )
    return constants


def _boundary_bridge_iso_queue(mods: SimpleNamespace, checks: List[CheckResult]) -> None:
    ok, reason = _bridge_backend_available(mods)
    if not ok:
        add_check(
            checks, "boundary", "boundary.bridge_iso_queue", "BridgeBackend ISO_OUT queue bound",
            STATUS_SKIP, f"libopus 不可用: {reason}", threshold=False,
        )
        return
    backend = None
    try:
        cls = mods.bridge.BridgeBackend
        limit = getattr(cls, "ISO_OUT_QUEUE_MAX", None)
        if limit is None:
            add_check(
                checks, "boundary", "boundary.bridge_iso_queue", "BridgeBackend ISO_OUT queue bound",
                STATUS_SKIP, "BridgeBackend.ISO_OUT_QUEUE_MAX 不可用", threshold=False,
            )
            return
        limit = int(limit)
        backend = cls(FakeBtDevice())
        total = limit + 5
        frames = [bytes([i & 0xFF]) * 16 for i in range(total)]
        for frame in frames:
            backend.submit_iso_out(frame)
        queue = list(backend.iso_out_queue)
        retained = len(queue) == limit and queue == frames[-limit:]
        drops = int(backend.iso_out_drops) == total - limit
        status = STATUS_PASS if retained and drops else STATUS_FAIL
        add_check(
            checks, "boundary", "boundary.bridge_iso_queue", "BridgeBackend ISO_OUT queue bound",
            status,
            f"limit={limit} submitted={total} kept={len(queue)} drops={backend.iso_out_drops}",
            metrics={
                "limit": limit,
                "submitted": total,
                "queue_len": len(queue),
                "drops": int(backend.iso_out_drops),
                "kept_latest": queue == frames[-limit:],
            },
            details=[
                f"ISO_OUT_QUEUE_MAX={limit}; 连续 submit {total} 帧后应保留最后 {limit} 帧并计入 drops。",
            ],
            threshold=True,
        )
    except Exception as exc:
        add_check(
            checks, "boundary", "boundary.bridge_iso_queue", "BridgeBackend ISO_OUT queue bound",
            STATUS_WARN, f"测试异常: {type(exc).__name__}: {exc}", threshold=False,
        )
    finally:
        _close_bridge_backend(backend)


def _boundary_bridge_pending_queues(mods: SimpleNamespace, checks: List[CheckResult]) -> None:
    ok, reason = _bridge_backend_available(mods)
    if not ok:
        add_check(
            checks, "boundary", "boundary.bridge_pending_queues", "BridgeBackend pending queues",
            STATUS_SKIP, f"libopus 不可用: {reason}", threshold=False,
        )
        return
    backend = None
    try:
        cls = mods.bridge.BridgeBackend
        limit = int(getattr(cls, "MAX_PENDING_PACKETS", 3))

        class _ManyPackets:
            def __init__(self, prefix: int, size: int) -> None:
                self.prefix = prefix
                self.size = size

            def feed(self, left: Any, right: Any) -> List[bytes]:
                return [bytes([self.prefix, i & 0xFF]) + bytes(self.size - 2) for i in range(10)]

            def close(self) -> None:
                return None

        backend = cls(FakeBtDevice())
        original_reservoir = getattr(backend, "reservoir", None)
        original_downsampler = getattr(backend, "downsampler", None)
        for original in (original_reservoir, original_downsampler):
            close_fn = getattr(original, "close", None)
            if callable(close_fn):
                try:
                    close_fn()
                except Exception:
                    pass
        backend.reservoir = _ManyPackets(0x40, 200)
        backend.downsampler = _ManyPackets(0x80, 64)
        frames = np.full((48, 4), 1000, dtype=np.int16)
        backend.on_iso_out(frames.astype("<i2").tobytes())
        opus_queue = list(backend.opus_pending)
        hap_queue = list(backend.haptic_pending)
        expected_last = [bytes([0x40, i & 0xFF]) + bytes(198) for i in range(10 - limit, 10)]
        expected_last_hap = [bytes([0x80, i & 0xFF]) + bytes(62) for i in range(10 - limit, 10)]
        ok = (
            len(opus_queue) == limit
            and len(hap_queue) == limit
            and int(backend.opus_drops) == 10 - limit
            and int(backend.haptic_drops) == 10 - limit
            and opus_queue == expected_last
            and hap_queue == expected_last_hap
        )
        status = STATUS_PASS if ok else STATUS_FAIL
        add_check(
            checks, "boundary", "boundary.bridge_pending_queues", "BridgeBackend pending queues",
            status,
            f"limit={limit} opus={len(opus_queue)} haptic={len(hap_queue)} "
            f"drops={backend.opus_drops}/{backend.haptic_drops}",
            metrics={
                "limit": limit,
                "opus_len": len(opus_queue),
                "haptic_len": len(hap_queue),
                "opus_drops": int(backend.opus_drops),
                "haptic_drops": int(backend.haptic_drops),
                "kept_latest": ok,
            },
            details=[
                "公开属性 reservoir/downsampler 替换为每次返回 10 个包的测试替身"
                "（替换前显式 close 原对象以释放 OpusEncoder），"
                "验证 MAX_PENDING_PACKETS 上限与最新包保留策略。",
            ],
            threshold=True,
        )
    except Exception as exc:
        add_check(
            checks, "boundary", "boundary.bridge_pending_queues", "BridgeBackend pending queues",
            STATUS_WARN, f"测试异常: {type(exc).__name__}: {exc}", threshold=False,
        )
    finally:
        _close_bridge_backend(backend)


def _boundary_bridge_hid_in_queue(mods: SimpleNamespace, checks: List[CheckResult]) -> None:
    ok, reason = _bridge_backend_available(mods)
    if not ok:
        add_check(
            checks, "boundary", "boundary.bridge_hid_in_queue", "BridgeBackend HID IN queue bound",
            STATUS_SKIP, f"libopus 不可用: {reason}", threshold=False,
        )
        return
    backend = None
    try:
        cls = mods.bridge.BridgeBackend
        limit = int(getattr(cls, "HID_IN_QUEUE_MAX", 4))
        fake_bt = FakeBtDevice()
        total = limit + 3
        for i in range(total):
            report = bytearray(78)
            report[0] = mods.hidproto.BT_INPUT_ID
            report[1] = 0x01
            report[2] = i & 0xFF
            report[3:65] = bytes((i + j) & 0xFF for j in range(62))
            with fake_bt.lock:
                fake_bt.reads.append(bytes(report))
        backend = cls(fake_bt)
        backend.start()
        deadline = time.monotonic() + 2.5
        while time.monotonic() < deadline:
            with fake_bt.lock:
                pending_reads = len(fake_bt.reads)
            if pending_reads == 0 and backend.rx_bt >= total:
                break
            time.sleep(0.005)
        with backend.lock:
            drops = int(backend.hid_in_drops)
            queue_len = len(backend.hid_in_queue)
            rx_bt = int(backend.rx_bt)
        got = []
        while True:
            item = backend.take_hid_in(64)
            if item is None:
                break
            got.append(item)
        expected_ids = list(range(total - limit, total))
        got_ids = [item[1] for item in got if len(item) > 1]
        got_first = [item[0] for item in got if item]
        ok = (
            rx_bt >= total
            and drops == total - limit
            and queue_len == limit
            and got_ids == expected_ids
            and all(x == mods.hidproto.USB_INPUT_ID for x in got_first)
        )
        status = STATUS_PASS if ok else STATUS_FAIL
        add_check(
            checks, "boundary", "boundary.bridge_hid_in_queue", "BridgeBackend HID IN queue bound",
            status,
            f"limit={limit} input={total} drops={drops} drained={len(got)}",
            metrics={
                "limit": limit,
                "input_reports": total,
                "rx_bt": rx_bt,
                "drops": drops,
                "queue_len": queue_len,
                "drained": len(got),
                "drained_ids": got_ids,
            },
            details=[
                "向 FakeBt 注入 HID_IN_QUEUE_MAX+3 个蓝牙 0x31 输入报告，"
                "等待 rx 线程处理后验证只保留最新 limit 个并统计 drops。",
            ],
            threshold=True,
        )
    except Exception as exc:
        add_check(
            checks, "boundary", "boundary.bridge_hid_in_queue", "BridgeBackend HID IN queue bound",
            STATUS_WARN, f"测试异常: {type(exc).__name__}: {exc}", threshold=False,
        )
    finally:
        _close_bridge_backend(backend)


def _boundary_usbip_max_clients(mods: SimpleNamespace, checks: List[CheckResult]) -> None:
    proto = mods.usbip_protocol
    server_mod = mods.usbip_server
    server = None
    sockets: List[socket.socket] = []
    try:
        ctor_ok = False
        try:
            server_mod.UsbipServer(server_mod.DeviceBackend(), host=USBIP_HOST, port=0, max_clients=0)
        except ValueError:
            ctor_ok = True
        server = server_mod.UsbipServer(
            server_mod.DeviceBackend(), host=USBIP_HOST, port=0,
            max_clients=2, client_timeout=3.0,
        )
        server.start()
        for _ in range(2):
            sock = socket.create_connection((USBIP_HOST, server.port), timeout=2.0)
            sock.settimeout(0.5)
            sockets.append(sock)
        time.sleep(0.15)
        third = socket.create_connection((USBIP_HOST, server.port), timeout=2.0)
        third.settimeout(0.5)
        sockets.append(third)
        rejected = False
        detail = ""
        try:
            third.sendall(proto.encode_op_req_devlist())
            data = third.recv(8)
            if data == b"":
                rejected = True
                detail = "third client closed by server"
            else:
                detail = f"unexpected reply {data.hex()}"
        except (ConnectionResetError, BrokenPipeError, ConnectionAbortedError) as exc:
            rejected = True
            detail = f"third client reset ({type(exc).__name__})"
        except socket.timeout:
            detail = "timeout waiting for rejection"
        status = STATUS_PASS if ctor_ok and rejected else STATUS_FAIL
        add_check(
            checks, "boundary", "boundary.usbip_max_clients", "UsbipServer max_clients boundary",
            status,
            f"max_clients=2 ctor_zero_rejected={ctor_ok} third_rejected={rejected} {detail}",
            metrics={
                "max_clients": 2,
                "constructor_zero_rejected": ctor_ok,
                "third_client_rejected": rejected,
                "detail": detail,
            },
            details=[
                "两个空闲客户端占用全部连接槽后，第三个客户端应被服务端关闭。",
            ],
            threshold=True,
        )
    except Exception as exc:
        add_check(
            checks, "boundary", "boundary.usbip_max_clients", "UsbipServer max_clients boundary",
            STATUS_WARN, f"测试异常: {type(exc).__name__}: {exc}", threshold=False,
        )
    finally:
        for sock in sockets:
            try:
                sock.close()
            except Exception:
                pass
        if server is not None:
            try:
                server.stop()
            except Exception:
                pass


def _boundary_haptic_blocks(mods: SimpleNamespace, checks: List[CheckResult]) -> None:
    try:
        sizes = (0, 1, 2, 479, 480, 481, 960, 4096)
        details: List[str] = []
        status = STATUS_PASS
        observed: Dict[str, Any] = {}
        hop = int(getattr(mods.dsp, "HOP", DSP_HOP))
        for size in sizes:
            engine = mods.dsp.HapticEngine()
            if size == 0:
                block = np.zeros(0, dtype=np.float32)
            else:
                t = np.arange(size, dtype=np.float64) / float(DSP_RATE)
                block = (0.4 * np.sin(2.0 * np.pi * 440.0 * t)).astype(np.float32)
            try:
                wl, wr = engine.process(block, block)
                arr_l = np.asarray(wl)
                arr_r = np.asarray(wr)
                finite = bool(np.all(np.isfinite(arr_l)) and np.all(np.isfinite(arr_r)))
                peak = float(max(np.max(np.abs(arr_l)), np.max(np.abs(arr_r)))) if arr_l.size and arr_r.size else 0.0
                bounds_ok = finite and peak <= 1.0 + 1e-5
                shape_ok = (size == 0) or (arr_l.shape == (hop,) and arr_r.shape == (hop,))
                observed[str(size)] = {
                    "out_len_l": int(arr_l.size),
                    "out_len_r": int(arr_r.size),
                    "finite": finite,
                    "peak": _round(peak, 6),
                    "shape_ok": shape_ok,
                }
                if not bounds_ok or not shape_ok:
                    status = STATUS_FAIL
                details.append(
                    f"block={size}: out=({arr_l.size},{arr_r.size}) finite={finite} "
                    f"peak={_fmt(peak)} shape_ok={shape_ok}"
                )
            except Exception as exc:
                status = STATUS_FAIL
                observed[str(size)] = {"error": f"{type(exc).__name__}: {exc}"}
                details.append(f"block={size}: error={type(exc).__name__}: {exc}")
        # 空块行为记录（HapticEngine 当前返回零输出 hop 长度；不强制等于输入长度）。
        empty_len = observed.get("0", {}).get("out_len_l")
        details.append(f"空块返回长度={empty_len}（仅要求不崩溃、有限、有界）")
        add_check(
            checks, "boundary", "boundary.haptic_blocks", "HapticEngine block size boundaries",
            status,
            f"sizes={list(sizes)} all_finite_and_bounded={status == STATUS_PASS}",
            metrics={"sizes": list(sizes), "observed": observed},
            details=details,
            threshold=True,
        )
    except Exception as exc:
        add_check(
            checks, "boundary", "boundary.haptic_blocks", "HapticEngine block size boundaries",
            STATUS_WARN, f"测试异常: {type(exc).__name__}: {exc}", threshold=False,
        )


def _boundary_haptic_silence_idle(mods: SimpleNamespace, checks: List[CheckResult]) -> None:
    try:
        engine = mods.dsp.HapticEngine()
        zero = np.zeros(DSP_HOP, dtype=np.float32)
        times_ms: List[float] = []
        all_zero = True
        for _ in range(600):
            t0 = time.perf_counter_ns()
            wl, wr = engine.process(zero, zero)
            times_ms.append((time.perf_counter_ns() - t0) / 1e6)
            if float(np.max(np.abs(wl))) != 0.0 or float(np.max(np.abs(wr))) != 0.0:
                all_zero = False
                break
        # 从空闲恢复：输入 0.4s 混合信号，输出应有非零触觉响应。
        left, right = make_haptic_signal("mix", 40, hop=DSP_HOP, rate=DSP_RATE, seed=401)
        recovered_peak = 0.0
        recovered_finite = True
        for i in range(40):
            wl, wr = engine.process(left[i * DSP_HOP:(i + 1) * DSP_HOP],
                                    right[i * DSP_HOP:(i + 1) * DSP_HOP])
            arr_l = np.asarray(wl)
            arr_r = np.asarray(wr)
            if not (np.all(np.isfinite(arr_l)) and np.all(np.isfinite(arr_r))):
                recovered_finite = False
            if arr_l.size and arr_r.size:
                recovered_peak = max(recovered_peak, float(np.max(np.abs(arr_l))),
                                     float(np.max(np.abs(arr_r))))
        recovered = recovered_finite and recovered_peak > 0.001
        status = STATUS_PASS if all_zero and recovered else STATUS_FAIL
        stats = summarize_ms(times_ms)
        add_check(
            checks, "boundary", "boundary.haptic_silence_idle", "HapticEngine silence idle loop",
            status,
            f"idle_blocks=600 all_zero={all_zero} recovered_peak={_fmt(recovered_peak, 4)} "
            f"p95={_fmt(stats.get('p95_ms'))}ms",
            metrics={
                "idle_blocks": len(times_ms),
                "all_zero": all_zero,
                "idle_stats_ms": stats,
                "recovered_finite": recovered_finite,
                "recovered_peak": _round(recovered_peak, 6),
            },
            details=[
                "连续 600 个静音块（约 6 秒）期间每块输出必须严格为 0；"
                "之后恢复输入应重新产生非零有限输出。",
            ],
            threshold=True,
        )
    except Exception as exc:
        add_check(
            checks, "boundary", "boundary.haptic_silence_idle", "HapticEngine silence idle loop",
            STATUS_WARN, f"测试异常: {type(exc).__name__}: {exc}", threshold=False,
        )


def _boundary_opus_payload_limit(mods: SimpleNamespace, checks: List[CheckResult]) -> None:
    try:
        version = mods.btcodec.opus_version()
    except Exception as exc:
        add_check(
            checks, "boundary", "boundary.opus_payload_limit", "Opus packet length limit",
            STATUS_SKIP, f"libopus 不可用: {type(exc).__name__}: {exc}", threshold=False,
        )
        return
    enc = None
    try:
        bc = mods.btcodec
        limit = int(getattr(bc, "OPUS_PAYLOAD_BYTES", 200))
        max_packet_bytes = int(getattr(bc, "OPUS_PAYLOAD_BYTES", 200))
        enc = bc.OpusEncoder(max_packet_bytes=max_packet_bytes)
        rng = np.random.default_rng(501)
        frames: List[Any] = [
            np.zeros((2, 480), dtype=np.float32),
            np.ones((2, 480), dtype=np.float32),
            -np.ones((2, 480), dtype=np.float32),
            np.tile(np.array([[1.0, -1.0]], dtype=np.float32), (480, 1)),
            np.stack((np.linspace(-1.0, 1.0, 480, dtype=np.float32),
                      np.linspace(1.0, -1.0, 480, dtype=np.float32)), axis=0),
        ]
        for _ in range(8):
            frames.append(rng.uniform(-1.0, 1.0, (2, 480)).astype(np.float32))
        lengths: List[int] = []
        errors = 0
        for frame in frames:
            try:
                packet = enc.encode(frame)
                lengths.append(len(packet))
            except Exception:
                errors += 1
        max_len = max(lengths) if lengths else None
        min_len = min(lengths) if lengths else None
        ok = (
            errors == 0
            and bool(lengths)
            and min_len is not None and min_len > 0
            and max_len is not None and max_len <= limit
        )
        add_check(
            checks, "boundary", "boundary.opus_payload_limit", "Opus packet length limit",
            STATUS_PASS if ok else STATUS_FAIL,
            f"opus={version} encoded={len(lengths)} min={min_len} max={max_len} limit={limit} errors={errors}",
            metrics={
                "opus_version": version,
                "encoded_frames": len(lengths),
                "min_bytes": min_len,
                "max_bytes": max_len,
                "limit_bytes": limit,
                "errors": errors,
            },
            details=[
                "覆盖全零、全 +1、全 -1、交替极值、线性扫频和随机噪声帧，"
                "所有 Opus 包长度必须 >0 且 <= OPUS_PAYLOAD_BYTES。",
            ],
            threshold=True,
        )
    except Exception as exc:
        add_check(
            checks, "boundary", "boundary.opus_payload_limit", "Opus packet length limit",
            STATUS_WARN, f"测试异常: {type(exc).__name__}: {exc}", threshold=False,
        )
    finally:
        if enc is not None:
            try:
                enc.close()
            except Exception:
                pass


def _boundary_stream_report(mods: SimpleNamespace, checks: List[CheckResult]) -> None:
    try:
        hp = mods.hidproto
        common = bytes((i + 1) & 0xFF for i in range(47))
        opus = bytes((i * 3) & 0xFF for i in range(200))
        haptics = bytes((i * 5 + 7) & 0xFF for i in range(64))
        builder = hp.StreamReport()
        variants = [
            ("common_only", builder.build(common47=common)),
            ("haptics_only", hp.StreamReport().build(common47=common, haptics64=haptics)),
            ("opus_only", hp.StreamReport().build(common47=common, opus200=opus)),
            ("full_mic_false", hp.StreamReport().build(
                common47=common, latency=0x40, haptics64=haptics, opus200=opus, mic=False)),
            ("full_mic_true", hp.StreamReport().build(
                common47=common, latency=0x10, haptics64=haptics, opus200=opus, mic=True)),
        ]
        details: List[str] = []
        all_ok = True
        observed: Dict[str, Any] = {}
        for name, report in variants:
            raw = bytes(report)
            crc_tail = raw[394:398] if len(raw) >= 398 else b""
            crc_impl = bytes(hp.crc32_for(hp.CRC_SEED_OUTPUT, raw)) if len(raw) >= 4 else b""
            crc_ref = reference_crc32(hp.CRC_SEED_OUTPUT, raw) if len(raw) >= 4 else b""
            len_ok = len(raw) == 398
            id_ok = bool(raw) and raw[0] == hp.BT_STREAM_ID
            crc_ok = len_ok and crc_tail == crc_impl == crc_ref
            layout_ok = len_ok and (
                raw[2] == 0x91 and raw[3] == 0x07
                and raw[11] == 0x90 and raw[12] == 0x3F
            )
            if name in ("full_mic_false", "full_mic_true"):
                layout_ok = layout_ok and (
                    raw[76] == 0x92 and raw[77] == 0x40
                    and raw[142] == 0x93 and raw[143] == 0xC8
                )
            if not (len_ok and id_ok and crc_ok and layout_ok):
                all_ok = False
            observed[name] = {
                "len": len(raw),
                "first_byte": raw[0] if raw else None,
                "crc_impl_hex": crc_impl.hex(),
                "crc_ref_hex": crc_ref.hex(),
                "crc_tail_hex": crc_tail.hex(),
                "crc_ok": crc_ok,
                "layout_ok": layout_ok,
            }
            blocks_text = (
                f"0x{raw[2]:02x}/0x{raw[11]:02x}/0x{raw[76]:02x}/0x{raw[142]:02x}"
                if len(raw) >= 143 else "n/a"
            )
            details.append(
                f"{name}: len={len(raw)} id=0x{raw[0]:02x} crc_ok={crc_ok} layout_ok={layout_ok} "
                f"blocks={blocks_text}"
            )
        # 非法固定块长度必须被拒绝。
        invalid_cases = [
            ("common46", {"common47": bytes(46)}),
            ("haptics65", {"common47": common, "haptics64": bytes(65)}),
            ("opus199", {"common47": common, "opus200": bytes(199)}),
        ]
        invalid_ok = True
        for name, kwargs in invalid_cases:
            rejected = False
            try:
                hp.StreamReport().build(**kwargs)
            except (ValueError, TypeError):
                rejected = True
            except Exception:
                rejected = False
            if not rejected:
                invalid_ok = False
            observed[f"invalid_{name}"] = {"rejected": rejected}
            details.append(f"invalid_{name}: rejected={rejected}")
        # BT 0x31 输出报告 CRC 与 seq nibble 也一并检查。
        bt_rep = bytes(hp.bt_output(7, right_effect=mods.triggers.effect_off()))
        bt_crc_ok = (
            len(bt_rep) == 78
            and bt_rep[1] == 0x70
            and bt_rep[74:78] == hp.crc32_for(hp.CRC_SEED_OUTPUT, bt_rep)
            and bt_rep[74:78] == reference_crc32(hp.CRC_SEED_OUTPUT, bt_rep)
        )
        if not bt_crc_ok:
            all_ok = False
        observed["bt_output"] = {
            "len": len(bt_rep),
            "seq_byte": bt_rep[1] if len(bt_rep) > 1 else None,
            "crc_ok": bt_crc_ok,
        }
        details.append(f"bt_output: len={len(bt_rep)} seq=0x{bt_rep[1]:02x} crc_ok={bt_crc_ok}")
        ok = all_ok and invalid_ok and bt_crc_ok
        add_check(
            checks, "boundary", "boundary.stream_report", "StreamReport 398-byte layout and CRC",
            STATUS_PASS if ok else STATUS_FAIL,
            f"variants={len(variants)} all_398_and_crc={all_ok} invalid_rejected={invalid_ok}",
            metrics={"variants": observed},
            details=details,
            threshold=True,
        )
    except Exception as exc:
        add_check(
            checks, "boundary", "boundary.stream_report", "StreamReport 398-byte layout and CRC",
            STATUS_WARN, f"测试异常: {type(exc).__name__}: {exc}", threshold=False,
        )


def run_boundary(mods: SimpleNamespace, args: argparse.Namespace, checks: List[CheckResult]) -> Dict[str, Any]:
    results: Dict[str, Any] = {}
    _boundary_constants(mods, checks)
    for name, fn in (
        ("bridge_iso_queue", _boundary_bridge_iso_queue),
        ("bridge_pending_queues", _boundary_bridge_pending_queues),
        ("bridge_hid_in_queue", _boundary_bridge_hid_in_queue),
        ("usbip_max_clients", _boundary_usbip_max_clients),
        ("haptic_blocks", _boundary_haptic_blocks),
        ("haptic_silence_idle", _boundary_haptic_silence_idle),
        ("opus_payload_limit", _boundary_opus_payload_limit),
        ("stream_report", _boundary_stream_report),
    ):
        try:
            fn(mods, checks)
        except Exception as exc:
            add_check(
                checks, "boundary", f"boundary.{name}", f"Boundary {name}",
                STATUS_WARN, f"测试异常: {type(exc).__name__}: {exc}", threshold=False,
            )
    results["constants"] = _bridge_constants(mods)
    return results


# ---------------------------------------------------------------------------
# 真实硬件（只读优先 / 无损 HID / 显式 actuation）
# ---------------------------------------------------------------------------


def mask_uniq(value: Any) -> str:
    """Mask MAC-like identifiers so reports never leak a full device address."""
    text = str(value or "").strip()
    if not text:
        return "(none)"
    parts = text.split(":")
    if len(parts) == 6 and all(len(part) <= 2 for part in parts):
        return ":".join((parts[0], "**", "**", "**", "**", parts[-1]))
    if len(text) <= 3:
        return "***"
    return f"{text[:1]}***{text[-1:]}"


def describe_device(dev: Any) -> Dict[str, Any]:
    bus = str(getattr(dev, "bus", "unknown"))
    virtual = bool(getattr(dev, "virtual", False))
    bus_label = "virtual-usb" if virtual else bus
    return {
        "path": str(getattr(dev, "path", "")),
        "bus": bus,
        "bus_label": bus_label,
        "virtual": virtual,
        "vendor": f"0x{int(getattr(dev, 'vendor', 0)):04x}",
        "product": f"0x{int(getattr(dev, 'product', 0)):04x}",
        "is_edge": bool(getattr(dev, "is_edge", False)),
        "name": str(getattr(dev, "name", "")),
        "uniq_masked": mask_uniq(getattr(dev, "uniq", "")),
        "hid_id": str(getattr(dev, "hid_id", "")),
    }


def _open_hardware_device(dev: Any, *, allow_write: bool = False) -> Tuple[bool, bool, Optional[str]]:
    """Open nonblocking; read-only unless *allow_write* is explicitly requested."""
    if not allow_write:
        try:
            dev.open(nonblocking=True, readonly=True)
            return True, False, "只读非阻塞打开（默认安全模式）"
        except Exception as exc:
            return False, False, f"O_RDONLY 打开失败: {type(exc).__name__}: {exc}"
    rw_error: Optional[str] = None
    try:
        dev.open(nonblocking=True, readonly=False)
        return True, True, "读写非阻塞打开（显式 opt-in）"
    except Exception as exc:
        rw_error = f"{type(exc).__name__}: {exc}"
    try:
        dev.open(nonblocking=True, readonly=True)
        return True, False, f"O_RDWR 失败，已降级只读非阻塞: {rw_error}"
    except Exception as exc:
        ro_error = f"{type(exc).__name__}: {exc}"
        return False, False, f"O_RDWR={rw_error}; O_RDONLY={ro_error}"


def _is_retryable_hid_io_error(exc: BaseException) -> bool:
    if isinstance(exc, (BlockingIOError, InterruptedError)):
        return True
    return (
        isinstance(exc, OSError)
        and getattr(exc, "errno", None) in (
            errno.EAGAIN, errno.EWOULDBLOCK, errno.EINTR
        )
    )


def _bounded_write_report(
    dev: Any,
    payload: bytes,
    *,
    timeout_s: float = HARDWARE_WRITE_TIMEOUT_S,
    max_attempts: int = HARDWARE_WRITE_MAX_ATTEMPTS,
) -> int:
    """Write one HID report with bounded retries/time for nonblocking fds."""
    deadline = time.monotonic() + max(0.01, float(timeout_s))
    attempts = 0
    last_exc: Optional[BaseException] = None
    while attempts < max(1, int(max_attempts)):
        if time.monotonic() >= deadline:
            break
        attempts += 1
        try:
            return dev.write_report(payload)
        except Exception as exc:
            last_exc = exc
            if not _is_retryable_hid_io_error(exc):
                raise
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            time.sleep(min(0.001, remaining))
    if last_exc is not None:
        raise TimeoutError(
            f"hidraw write timed out after {attempts} attempt(s): "
            f"{type(last_exc).__name__}: {last_exc}"
        ) from last_exc
    raise TimeoutError("hidraw write timed out before first attempt")


def _get_feature_with_timeout(
    dev: Any,
    report_id: int,
    length: int,
    *,
    timeout_s: float = HARDWARE_FEATURE_TIMEOUT_S,
) -> bytes:
    """Call HID feature ioctl in a daemon thread with a bounded timeout."""
    box: Dict[str, Any] = {}
    done = threading.Event()

    def worker() -> None:
        try:
            box["value"] = dev.get_feature(report_id, length)
        except Exception as exc:
            box["error"] = exc
        finally:
            done.set()

    thread = threading.Thread(
        target=worker, name="ds5-benchmark-feature", daemon=True)
    thread.start()
    if not done.wait(max(0.01, float(timeout_s))):
        raise TimeoutError(
            f"feature report 0x{int(report_id):02x} timed out after "
            f"{timeout_s:.2f}s"
        )
    if "error" in box:
        raise box["error"]
    return bytes(box.get("value") or b"")


def _capture_hardware_input(mods: SimpleNamespace, dev: Any, duration_s: float) -> Dict[str, Any]:
    hp = mods.hidproto
    is_bt = str(getattr(dev, "bus", "")) == "bt"
    report_id = hp.BT_INPUT_ID if is_bt else hp.USB_INPUT_ID
    size = hp.BT_INPUT_SIZE if is_bt else hp.USB_INPUT_SIZE
    parse_fn = hp.parse_input_bt if is_bt else hp.parse_input_usb
    battery_offset = 54 if is_bt else 53
    mic_report_type = int(
        getattr(getattr(mods, "btmic", None), "MIC_REPORT_TYPE", 2)
    )
    deadline = time.monotonic() + max(0.05, float(duration_s))
    arrivals: List[float] = []
    intervals_ms: List[float] = []
    reports = 0
    mic_packets = 0
    parse_errors = 0
    unexpected = 0
    battery: Optional[Dict[str, Any]] = None
    error: Optional[str] = None
    while time.monotonic() < deadline:
        try:
            report = dev.read_report(size=size, timeout_ms=20)
        except Exception as exc:
            error = f"{type(exc).__name__}: {exc}"
            break
        if not report:
            continue
        raw = bytes(report)
        if is_bt:
            if not raw or raw[0] != report_id:
                unexpected += 1
                continue
            if len(raw) < 2:
                unexpected += 1
                continue
            rtype = raw[1] & 0x0F
            if rtype == mic_report_type:
                mic_packets += 1
                continue
            if not (rtype & 0x01):
                unexpected += 1
                continue
        else:
            if not raw or raw[0] != report_id:
                unexpected += 1
                continue
        now = time.perf_counter()
        reports += 1
        if arrivals:
            intervals_ms.append((now - arrivals[-1]) * 1000.0)
        arrivals.append(now)
        try:
            parse_fn(raw)
            if len(raw) > battery_offset:
                percent, state = hp.battery_status_byte(raw[battery_offset])
                battery = {"percent": int(percent), "state": str(state)}
        except Exception:
            parse_errors += 1
    elapsed = (arrivals[-1] - arrivals[0]) if len(arrivals) >= 2 else 0.0
    rate_hz = (len(arrivals) - 1) / elapsed if elapsed > 0 else None
    jitter_ms: Optional[float] = None
    if len(intervals_ms) >= 2:
        jitter_ms = _round(float(np.std(np.asarray(intervals_ms, dtype=np.float64))), 4)
    return {
        "reports": reports,
        "mic_packets": mic_packets,
        "parse_errors": parse_errors,
        "unexpected_reports": unexpected,
        "intervals_ms": summarize_ms(intervals_ms),
        "jitter_ms": jitter_ms,
        "rate_hz": _round(rate_hz, 3),
        "battery": battery,
        "error": error,
        "capture_seconds": _round(float(duration_s), 3),
    }


def _measure_feature_reports(mods: SimpleNamespace, dev: Any) -> Dict[str, Any]:
    hp = mods.hidproto
    is_bt = str(getattr(dev, "bus", "")) == "bt"
    results: Dict[str, Any] = {}
    any_error = False
    any_data_error = False
    any_crc_error = False
    firmware_summary: Optional[Dict[str, Any]] = None
    details: List[str] = []
    feature_deadline = time.monotonic() + HARDWARE_FEATURE_TOTAL_TIMEOUT_S
    for report_id, length, label in HID_FEATURE_SPECS:
        times_ms: List[float] = []
        raw: Optional[bytes] = None
        error: Optional[str] = None
        for _attempt in range(HARDWARE_FEATURE_MAX_ATTEMPTS):
            remaining_s = feature_deadline - time.monotonic()
            if remaining_s <= 0:
                error = "feature read total timeout budget exhausted"
                break
            try:
                t0 = time.perf_counter_ns()
                data = _get_feature_with_timeout(
                    dev,
                    report_id,
                    length,
                    timeout_s=min(
                        float(HARDWARE_FEATURE_TIMEOUT_S),
                        max(0.01, remaining_s),
                    ),
                )
                times_ms.append((time.perf_counter_ns() - t0) / 1e6)
                if raw is None:
                    raw = bytes(data)
            except Exception as exc:
                error = f"{type(exc).__name__}: {exc}"
                break
        entry: Dict[str, Any] = {
            "label": label,
            "report_id": f"0x{report_id:02x}",
            "expected_len": length,
            "fetch_ms": summarize_ms(times_ms),
            "error": error,
        }
        if raw is not None:
            entry["actual_len"] = len(raw)
            entry["len_ok"] = len(raw) == length
            entry["report_id_ok"] = bool(raw) and raw[0] == report_id
            if not entry["len_ok"] or not entry["report_id_ok"]:
                any_data_error = True
            if len(raw) >= 5:
                stored = raw[-4:]
                crc_ref = reference_crc32(hp.CRC_SEED_FEATURE, raw)
                crc_impl = bytes(hp.crc32_for(hp.CRC_SEED_FEATURE, raw))
                entry["crc_applicable"] = is_bt
                if is_bt:
                    crc_ok = stored == crc_ref == crc_impl
                    entry["crc_ok"] = crc_ok
                    entry["crc_tail_hex"] = stored.hex()
                    entry["crc_ref_hex"] = crc_ref.hex()
                    if not crc_ok:
                        any_crc_error = True
                else:
                    entry["crc_ok"] = None
                    entry["crc_note"] = "USB feature reports do not carry the BT CRC tail"
            if report_id == 0x09 and len(raw) >= 7:
                # 配对信息含 MAC；只报告是否存在，不输出原始字节。
                entry["pairing_mac_present"] = any(raw[1:7])
            if report_id == 0x20 and len(raw) >= 32:
                hw_version = int.from_bytes(raw[24:28], "little")
                fw_version = int.from_bytes(raw[28:32], "little")
                text_bytes = raw[1:24].split(b"\x00", 1)[0]
                text = "".join(chr(b) if 32 <= b < 127 else " " for b in text_bytes).strip()
                firmware_summary = {
                    "text": text[:48],
                    "hw_version": f"0x{hw_version:08x}",
                    "fw_version": f"0x{fw_version:08x}",
                }
                entry["firmware"] = firmware_summary
        else:
            any_error = True
        if error:
            any_error = True
        results[f"0x{report_id:02x}"] = entry
        details.append(
            f"0x{report_id:02x} ({label}): {_stat_text(entry['fetch_ms'])} "
            f"len={entry.get('actual_len')}/{length} id_ok={entry.get('report_id_ok')} "
            f"crc_ok={entry.get('crc_ok')} error={entry.get('error')}"
        )
    if any_data_error or any_crc_error:
        status = STATUS_FAIL
    elif any_error:
        status = STATUS_WARN
    else:
        status = STATUS_PASS
    summary_parts = []
    for report_id, _length, label in HID_FEATURE_SPECS:
        item = results.get(f"0x{report_id:02x}", {})
        summary_parts.append(
            f"{label}=p50:{_fmt(item.get('fetch_ms', {}).get('p50_ms'))}ms"
            f"/len:{item.get('actual_len')}"
        )
    return {
        "status": status,
        "summary": " ".join(summary_parts),
        "metrics": results,
        "firmware": firmware_summary,
        "details": details,
    }


def _measure_output_writes(
    mods: SimpleNamespace,
    dev: Any,
    seq_counter: SequenceCounter,
) -> Dict[str, Any]:
    hp = mods.hidproto
    is_bt = str(getattr(dev, "bus", "")) == "bt"
    prebuilt: List[bytes] = []
    for _ in range(NEUTRAL_OUTPUT_ITERATIONS):
        if is_bt:
            # Zero valid bits: no effect_off()/trigger flags; seq increments.
            prebuilt.append(bytes(hp.bt_output(
                seq_counter.next(),
                valid_flag0=0,
                valid_flag1=0,
                valid_flag2=0,
            )))
        else:
            prebuilt.append(bytes(hp.usb_output(
                valid_flag0=0,
                valid_flag1=0,
                valid_flag2=0,
            )))
    expected_len = hp.BT_OUTPUT_SIZE if is_bt else hp.USB_OUTPUT_SIZE
    times_ms: List[float] = []
    errors: List[str] = []
    for payload in prebuilt:
        try:
            t0 = time.perf_counter_ns()
            _bounded_write_report(dev, payload)
            times_ms.append((time.perf_counter_ns() - t0) / 1e6)
        except Exception as exc:
            errors.append(f"{type(exc).__name__}: {exc}")
            break
    stats = summarize_ms(times_ms)
    len_ok = all(len(payload) == expected_len for payload in prebuilt)
    if errors:
        status = STATUS_WARN
    elif not times_ms or not len_ok:
        status = STATUS_FAIL
    else:
        status = STATUS_PASS
    return {
        "status": status,
        "summary": (
            f"neutral {len(times_ms)} writes {_stat_text(stats)} "
            f"len={expected_len} errors={len(errors)}"
        ),
        "metrics": {
            "iterations": len(times_ms),
            "neutral_output": True,
            "zero_valid_flags": True,
            "bt_seq_incremented": is_bt,
            "payload_len": expected_len,
            "len_ok": len_ok,
            "write_timeout_s": HARDWARE_WRITE_TIMEOUT_S,
            "write_max_attempts": HARDWARE_WRITE_MAX_ATTEMPTS,
            "write_ms": stats,
            "errors": errors,
        },
        "details": [
            "使用真正零有效位的中性报告（valid_flag0/1/2=0；USB 0x02 / BT 0x31）"
            "测量 write_report 系统调用耗时，不携带任何 trigger 效果字段，"
            "BT sequence nibble 每次递增；不触发震动、扳机、扬声器或 LED 状态变化。",
            f"write latency: {_stat_text(stats)}",
        ],
    }


def _cleanup_report_fields(mods: SimpleNamespace) -> Dict[str, Any]:
    off = mods.triggers.effect_off()
    return {
        "valid_flag0": CLEANUP_VALID_FLAG0,
        "motor_left": 0,
        "motor_right": 0,
        "valid_flag2": CLEANUP_VALID_FLAG2,
        "right_effect": off,
        "left_effect": off,
    }


def _send_cleanup_reports(
    mods: SimpleNamespace,
    dev: Any,
    seq_counter: SequenceCounter,
) -> Dict[str, Any]:
    hp = mods.hidproto
    is_bt = str(getattr(dev, "bus", "")) == "bt"
    result: Dict[str, Any] = {
        "triggers_off": False,
        "motors_zero": False,
        "mic_off": None,
        "errors": [],
        "notes": [],
    }
    fields = _cleanup_report_fields(mods)
    try:
        if is_bt:
            report = bytes(hp.bt_output(seq_counter.next(), **fields))
        else:
            report = bytes(hp.usb_output(**fields))
        _bounded_write_report(dev, report)
        result["triggers_off"] = True
        result["motors_zero"] = True
    except Exception as exc:
        result["errors"].append(f"cleanup output: {type(exc).__name__}: {exc}")
    result["mic_off"] = None
    result["notes"].append(
        "本次未启用或修改麦克风流，清理不发送麦克风关闭报告"
        + ("（BT 0x32）" if is_bt else "（USB UAC）")
        + "。"
    )
    return result


def _run_actuation(
    mods: SimpleNamespace,
    dev: Any,
    seq_counter: SequenceCounter,
) -> Dict[str, Any]:
    hp = mods.hidproto
    is_bt = str(getattr(dev, "bus", "")) == "bt"
    results: Dict[str, Any] = {
        "requested": True,
        "haptic": {},
        "speaker": {},
        "hid_wrote": False,
    }

    def build_output(fields: Dict[str, Any]) -> bytes:
        if is_bt:
            return bytes(hp.bt_output(seq_counter.next(), **fields))
        return bytes(hp.usb_output(**fields))

    # 低强度震动/触觉脉冲。
    hid_wrote = False
    try:
        pulse_fields = {
            "valid_flag0": CLEANUP_VALID_FLAG0,
            "motor_left": ACTUATION_MOTOR_LEVEL,
            "motor_right": ACTUATION_MOTOR_LEVEL,
            "valid_flag2": CLEANUP_VALID_FLAG2,
        }
        t0 = time.perf_counter_ns()
        _bounded_write_report(dev, build_output(pulse_fields))
        hid_wrote = True
        pulse_ms = (time.perf_counter_ns() - t0) / 1e6
        time.sleep(ACTUATION_DURATION_S)
        # 立即发送 triggers off + 马达归零；外层 finally 仅在确实写过输出时再发一次。
        stop_fields = _cleanup_report_fields(mods)
        t0 = time.perf_counter_ns()
        _bounded_write_report(dev, build_output(stop_fields))
        stop_ms = (time.perf_counter_ns() - t0) / 1e6
        results["haptic"] = {
            "ok": True,
            "level": ACTUATION_MOTOR_LEVEL,
            "duration_s": ACTUATION_DURATION_S,
            "pulse_write_ms": _round(pulse_ms, 4),
            "stop_write_ms": _round(stop_ms, 4),
        }
    except Exception as exc:
        results["haptic"] = {"ok": False, "error": f"{type(exc).__name__}: {exc}"}
    results["hid_wrote"] = hid_wrote

    # 低强度、短促的扬声器脉冲（仅当存在 DualSense ALSA 声卡且可打开时）。
    try:
        cards = mods.audio.list_dualsense_cards()
        if not cards:
            results["speaker"] = {"ok": False, "skipped": True, "reason": "未检测到 DualSense ALSA 声卡"}
        else:
            # 优先物理 USB 声卡，避免误触 vhci 虚拟声卡。
            card = sorted(
                cards,
                key=lambda item: (
                    "vhci" in str(item.get("device_path", "")),
                    int(item.get("index", 0)),
                ),
            )[0]
            out = mods.audio.AlsaOut(card=card["index"])
            try:
                out.open()
                frames_n = max(1, int(round(ACTUATION_SPEAKER_SECONDS * DSP_RATE)))
                t = np.arange(frames_n, dtype=np.float64) / float(DSP_RATE)
                tone = (ACTUATION_SPEAKER_AMPLITUDE * np.sin(2.0 * np.pi * 440.0 * t)).astype(np.float32)
                data = np.zeros((frames_n, 4), dtype=np.float32)
                data[:, 0] = tone
                data[:, 1] = tone
                t0 = time.perf_counter_ns()
                out.write_floats(data)
                write_ms = (time.perf_counter_ns() - t0) / 1e6
                results["speaker"] = {
                    "ok": True,
                    "card": int(card["index"]),
                    "pcm": out.pcm_name,
                    "frames": frames_n,
                    "amplitude": ACTUATION_SPEAKER_AMPLITUDE,
                    "write_ms": _round(write_ms, 4),
                }
            finally:
                try:
                    out.close()
                except Exception:
                    pass
    except Exception as exc:
        results["speaker"] = {"ok": False, "error": f"{type(exc).__name__}: {exc}"}
    return results


def run_hardware(mods: SimpleNamespace, args: argparse.Namespace, checks: List[CheckResult]) -> Dict[str, Any]:
    results: Dict[str, Any] = {
        "selected": True,
        "devices": [],
        "primary": None,
        "input": None,
        "features": None,
        "output": None,
        "actuation": None,
        "cleanup": None,
        "skip_reason": None,
    }
    try:
        devices = mods.device.enumerate_devices(include_virtual=True)
    except Exception as exc:
        reason = f"enumerate_devices 失败: {type(exc).__name__}: {exc}"
        results["skip_reason"] = reason
        add_check(
            checks, "hardware", "hardware.device_inventory", "DualSense hardware inventory",
            STATUS_WARN, reason, threshold=False,
        )
        return results
    inventory = [describe_device(dev) for dev in devices]
    results["devices"] = inventory
    if not devices:
        reason = "未检测到 DualSense hidraw 设备（VID 054c, PID 0ce6/0df2）"
        results["skip_reason"] = reason
        add_check(
            checks, "hardware", "hardware.device_inventory", "DualSense hardware inventory",
            STATUS_SKIP, reason, metrics={"devices": []}, threshold=False,
        )
        add_check(
            checks, "hardware", "hardware.actuation", "Optional hardware actuation",
            STATUS_SKIP, "无硬件设备，跳过; 默认不执行任何震动/扬声器输出", threshold=False,
        )
        return results

    # 优先物理 USB，其次物理蓝牙，最后虚拟设备。
    candidates = (
        [d for d in devices if d.bus == "usb" and not d.virtual]
        + [d for d in devices if d.bus == "bt" and not d.virtual]
        + [d for d in devices if d.virtual]
        + [d for d in devices if not (d.bus == "usb" and not d.virtual)
           and not (d.bus == "bt" and not d.virtual) and not d.virtual]
    )
    seen: set = set()
    ordered: List[Any] = []
    for dev in candidates:
        key = getattr(dev, "path", id(dev))
        if key in seen:
            continue
        seen.add(key)
        ordered.append(dev)

    add_check(
        checks, "hardware", "hardware.device_inventory", "DualSense hardware inventory",
        STATUS_PASS,
        f"found={len(devices)} (" + ", ".join(
            f"{item['bus_label']}:{item['path']}" for item in inventory[:4]
        ) + ")",
        metrics={"devices": inventory},
        details=[
            f"path={item['path']} bus={item['bus_label']} virtual={item['virtual']} "
            f"edge={item['is_edge']} product={item['product']} "
            f"uniq_masked={item['uniq_masked']} name={item['name']!r}"
            for item in inventory
        ],
        threshold=False,
    )

    allow_hardware_write = bool(getattr(args, "hardware_actuate", False))
    primary = None
    opened = False
    writable = False
    open_note: Optional[str] = None
    open_errors: List[str] = []
    for dev in ordered:
        ok, can_write, note = _open_hardware_device(
            dev, allow_write=allow_hardware_write
        )
        if ok:
            primary = dev
            opened = True
            writable = can_write
            open_note = note
            break
        open_errors.append(f"{getattr(dev, 'path', '?')}: {note}")
        try:
            dev.close()
        except Exception:
            pass
    if primary is None:
        reason = "; ".join(open_errors) or "无法打开任何 DualSense hidraw 节点"
        results["skip_reason"] = reason
        add_check(
            checks, "hardware", "hardware.open", "DualSense hidraw open",
            STATUS_SKIP, f"无法打开设备: {reason}", metrics={"errors": open_errors}, threshold=False,
        )
        add_check(
            checks, "hardware", "hardware.actuation", "Optional hardware actuation",
            STATUS_SKIP, "设备不可打开，跳过 actuation", threshold=False,
        )
        return results

    results["primary"] = describe_device(primary)
    open_status = STATUS_PASS
    if allow_hardware_write and not writable:
        open_status = STATUS_WARN
    add_check(
        checks, "hardware", "hardware.open", "DualSense hidraw open",
        open_status,
        f"path={getattr(primary, 'path', '')} bus={getattr(primary, 'bus', '')} "
        f"writable={writable} nonblocking=True note={open_note or 'ok'}",
        metrics={
            "path": str(getattr(primary, "path", "")),
            "bus": str(getattr(primary, "bus", "")),
            "writable": writable,
            "nonblocking": True,
            "hardware_actuate": allow_hardware_write,
            "note": open_note,
        },
        details=[
            f"主测试设备: {results['primary']}",
            "默认以 readonly=True, nonblocking=True 打开；"
            "只有 --hardware-actuate 显式 opt-in 才尝试读写打开。",
        ],
        threshold=False,
    )

    seq_counter = SequenceCounter()
    did_write = False
    cleanup_result: Optional[Dict[str, Any]] = None
    try:
        capture_s = max(0.05, min(float(args.duration), HARDWARE_CAPTURE_CAP_S))
        try:
            input_result = _capture_hardware_input(mods, primary, capture_s)
            results["input"] = input_result
            intervals = input_result.get("intervals_ms", {})
            if input_result.get("error") and not input_result.get("reports"):
                in_status = STATUS_WARN
            elif not input_result.get("reports"):
                in_status = STATUS_WARN
            elif input_result.get("parse_errors") or input_result.get("unexpected_reports"):
                in_status = STATUS_WARN
            else:
                in_status = STATUS_PASS
            battery = input_result.get("battery")
            battery_text = (
                f"{battery.get('percent')}%/{battery.get('state')}" if battery else "unknown"
            )
            add_check(
                checks, "hardware", "hardware.input_timing_battery",
                "HID input timing and battery",
                in_status,
                f"reports={input_result.get('reports')} "
                f"mic_packets={input_result.get('mic_packets')} "
                f"rate={_fmt(input_result.get('rate_hz'), 1)}Hz "
                f"interval_p50={_fmt(intervals.get('p50_ms'))}ms "
                f"p95={_fmt(intervals.get('p95_ms'))}ms jitter={_fmt(input_result.get('jitter_ms'))}ms "
                f"battery={battery_text}",
                metrics=input_result,
                details=[
                    f"只读/非阻塞采集 {_fmt(capture_s)}s（上限 {HARDWARE_CAPTURE_CAP_S}s），"
                    f"BT 麦克风包单独计数={input_result.get('mic_packets')}，"
                    f"解析错误={input_result.get('parse_errors')} 意外报告={input_result.get('unexpected_reports')}",
                    f"到达间隔: {_stat_text(intervals)} jitter(stddev)={_fmt(input_result.get('jitter_ms'))}ms",
                    f"电量（来自安全输入报告）: {battery}",
                ],
                threshold=False,
            )
        except Exception as exc:
            add_check(
                checks, "hardware", "hardware.input_timing_battery",
                "HID input timing and battery",
                STATUS_WARN, f"输入采集异常: {type(exc).__name__}: {exc}", threshold=False,
            )

        try:
            feature_result = _measure_feature_reports(mods, primary)
            results["features"] = feature_result
            if feature_result.get("firmware"):
                if results.get("primary") is not None:
                    results["primary"]["firmware"] = feature_result["firmware"]
                for item in results.get("devices", []):
                    if item.get("path") == results["primary"].get("path"):
                        item["firmware"] = feature_result["firmware"]
            add_check(
                checks, "hardware", "hardware.feature_reports",
                "HID feature reports 0x05/0x09/0x20",
                feature_result["status"], feature_result["summary"],
                metrics=feature_result.get("metrics", {}),
                details=feature_result.get("details", []),
                threshold=True,
            )
        except Exception as exc:
            add_check(
                checks, "hardware", "hardware.feature_reports",
                "HID feature reports 0x05/0x09/0x20",
                STATUS_WARN, f"feature report 测试异常: {type(exc).__name__}: {exc}",
                threshold=False,
            )

        try:
            if allow_hardware_write and writable:
                output_result = _measure_output_writes(mods, primary, seq_counter)
                did_write = did_write or output_result.get("metrics", {}).get("iterations", 0) > 0
                results["output"] = output_result
                add_check(
                    checks, "hardware", "hardware.output_write_latency",
                    "HID output report write latency",
                    output_result["status"], output_result["summary"],
                    metrics=output_result.get("metrics", {}),
                    details=output_result.get("details", []),
                    threshold=False,
                )
            elif allow_hardware_write:
                add_check(
                    checks, "hardware", "hardware.output_write_latency",
                    "HID output report write latency",
                    STATUS_SKIP,
                    "已请求 --hardware-actuate，但设备只能只读打开，跳过输出写延迟测量",
                    threshold=False,
                )
            else:
                add_check(
                    checks, "hardware", "hardware.output_write_latency",
                    "HID output report write latency",
                    STATUS_SKIP,
                    "默认只读/非阻塞模式；输出写延迟需要 --hardware-actuate 显式 opt-in",
                    threshold=False,
                )
        except Exception as exc:
            add_check(
                checks, "hardware", "hardware.output_write_latency",
                "HID output report write latency",
                STATUS_WARN, f"输出写测试异常: {type(exc).__name__}: {exc}",
                threshold=False,
            )

        if allow_hardware_write:
            if writable:
                try:
                    act_result = _run_actuation(mods, primary, seq_counter)
                    did_write = did_write or bool(act_result.get("hid_wrote"))
                    results["actuation"] = act_result
                    haptic = act_result.get("haptic", {})
                    speaker = act_result.get("speaker", {})
                    speaker_error = speaker.get("ok") is False and not speaker.get("skipped")
                    status = STATUS_PASS if bool(haptic.get("ok")) and not speaker_error else STATUS_WARN
                    add_check(
                        checks, "hardware", "hardware.actuation",
                        "Optional low-intensity actuation",
                        status,
                        f"haptic_ok={haptic.get('ok')} speaker_ok={speaker.get('ok')} "
                        f"speaker_skipped={speaker.get('skipped', False)}",
                        metrics=act_result,
                        details=[
                            f"haptic={haptic}",
                            f"speaker={speaker}",
                            "actuation 已显式启用；仅当本次确实写过 HID 输出时才在结束清理发送 "
                            "triggers off/马达归零；不会发送麦克风关闭报告。",
                        ],
                        threshold=False,
                    )
                except Exception as exc:
                    add_check(
                        checks, "hardware", "hardware.actuation",
                        "Optional low-intensity actuation",
                        STATUS_WARN, f"actuation 异常: {type(exc).__name__}: {exc}",
                        threshold=False,
                    )
            else:
                add_check(
                    checks, "hardware", "hardware.actuation",
                    "Optional low-intensity actuation",
                    STATUS_SKIP, "只读访问，无法执行 actuation", threshold=False,
                )
        else:
            add_check(
                checks, "hardware", "hardware.actuation",
                "Optional low-intensity actuation",
                STATUS_SKIP,
                "默认关闭；仅执行只读/非阻塞 HID 交互；如需写入/低强度脉冲请显式传入 --hardware-actuate",
                threshold=False,
            )
    except Exception as exc:
        add_check(
            checks, "hardware", "hardware.unexpected", "Hardware test harness",
            STATUS_WARN, f"硬件测试异常（已降级）: {type(exc).__name__}: {exc}",
            details=traceback.format_exc().splitlines()[-3:],
            threshold=False,
        )
    finally:
        if opened and did_write:
            try:
                cleanup_result = _send_cleanup_reports(mods, primary, seq_counter)
            except Exception as exc:
                cleanup_result = {
                    "triggers_off": False,
                    "motors_zero": False,
                    "mic_off": None,
                    "errors": [f"{type(exc).__name__}: {exc}"],
                    "notes": [],
                }
            results["cleanup"] = cleanup_result
            triggers_ok = bool(cleanup_result.get("triggers_off")) and bool(cleanup_result.get("motors_zero"))
            if triggers_ok and not cleanup_result.get("errors"):
                cleanup_status = STATUS_PASS
            else:
                # Hardware cleanup failures degrade to WARN, never crash/FAIL
                # the optional hardware section.
                cleanup_status = STATUS_WARN
            add_check(
                checks, "hardware", "hardware.cleanup",
                "Hardware cleanup / restore",
                cleanup_status,
                f"triggers_off={cleanup_result.get('triggers_off')} "
                f"motors_zero={cleanup_result.get('motors_zero')} "
                f"mic_off={cleanup_result.get('mic_off')} "
                f"errors={len(cleanup_result.get('errors', []))}",
                metrics=cleanup_result,
                details=[
                    "本次确实写过 HID 输出，发送 triggers.effect_off() + 马达归零输出报告；"
                    "未启用/修改麦克风流，因此不发送麦克风关闭报告。",
                    f"notes={cleanup_result.get('notes')}",
                ],
                threshold=False,
            )
        elif opened:
            add_check(
                checks, "hardware", "hardware.cleanup",
                "Hardware cleanup / restore",
                STATUS_SKIP,
                "本次未发送任何输出报告（默认只读/未 actuation），无需恢复设备状态",
                threshold=False,
            )
        if opened:
            try:
                primary.close()
            except Exception:
                pass
    return results


# ---------------------------------------------------------------------------
# 主机/音频环境汇总（只读）
# ---------------------------------------------------------------------------


def run_host_summary(mods: SimpleNamespace, checks: List[CheckResult]) -> Dict[str, Any]:
    results: Dict[str, Any] = {"devices": [], "alsa_cards": [], "audio": {}}
    try:
        devices = mods.device.enumerate_devices(include_virtual=True)
        inventory = [describe_device(dev) for dev in devices]
        results["devices"] = inventory
        add_check(
            checks, "summary", "summary.devices", "Host DualSense devices",
            STATUS_PASS,
            f"found={len(inventory)}",
            metrics={"devices": inventory},
            details=[
                f"{item['bus_label']} {item['path']} virtual={item['virtual']} "
                f"edge={item['is_edge']} uniq={item['uniq_masked']} firmware={item.get('firmware')}"
                for item in inventory
            ],
            threshold=False,
        )
    except Exception as exc:
        add_check(
            checks, "summary", "summary.devices", "Host DualSense devices",
            STATUS_WARN, f"设备枚举失败: {type(exc).__name__}: {exc}", threshold=False,
        )

    try:
        cards = mods.audio.list_dualsense_cards()
        compact_cards = []
        for card in cards:
            compact_cards.append({
                "index": card.get("index"),
                "id": card.get("id"),
                "name": card.get("name"),
                "bus": card.get("bus"),
                "product": f"0x{int(card.get('product', 0)):04x}",
                "is_edge": bool(card.get("is_edge")),
                "driver": card.get("driver"),
            })
        results["alsa_cards"] = compact_cards
        add_check(
            checks, "summary", "summary.alsa_cards", "DualSense ALSA cards",
            STATUS_PASS,
            f"count={len(compact_cards)}",
            metrics={"cards": compact_cards},
            details=[str(item) for item in compact_cards],
            threshold=False,
        )
    except Exception as exc:
        add_check(
            checks, "summary", "summary.alsa_cards", "DualSense ALSA cards",
            STATUS_WARN, f"ALSA 声卡查询失败: {type(exc).__name__}: {exc}", threshold=False,
        )

    try:
        probe = mods.audio_probe.probe_audio()
        capabilities = {}
        for name, cap in (getattr(probe, "capabilities", {}) or {}).items():
            capabilities[str(name)] = {
                "ok": bool(getattr(cap, "ok", False)),
                "reason": str(getattr(cap, "reason", "") or ""),
            }
        selected_backend = None
        try:
            selected_backend = mods.audio_backend.select_backend(probe=probe).name
        except Exception:
            selected_backend = None
        audio_info = {
            "server": str(getattr(probe, "server", "none")),
            "server_label": str(probe.server_label()) if hasattr(probe, "server_label") else "",
            "pulse_connected": bool(getattr(probe, "pulse_connected", False)),
            "pulse_local": bool(getattr(probe, "pulse_local", False)),
            "pipewire_connected": bool(getattr(probe, "pipewire_connected", False)),
            "pw_cat_raw": bool(getattr(probe, "pw_cat_raw", False)),
            "alsa_present": os.path.isdir("/dev/snd"),
            "proc_asound_cards_present": os.path.isfile("/proc/asound/cards"),
            "tools": {str(k): bool(v) for k, v in (getattr(probe, "tools", {}) or {}).items()},
            "capabilities": capabilities,
            "selected_backend": selected_backend,
        }
        results["audio"] = audio_info
        add_check(
            checks, "summary", "summary.audio_capabilities", "Host audio backend capabilities",
            STATUS_PASS,
            f"server={audio_info['server']} pulse={audio_info['pulse_connected']} "
            f"pipewire={audio_info['pipewire_connected']} alsa={audio_info['alsa_present']} "
            f"selected={selected_backend}",
            metrics=audio_info,
            details=[
                f"read-only probe only; no default sink/volume/permission changes.",
                f"capabilities={capabilities}",
            ],
            threshold=False,
        )
    except Exception as exc:
        add_check(
            checks, "summary", "summary.audio_capabilities", "Host audio backend capabilities",
            STATUS_WARN, f"音频能力探测失败: {type(exc).__name__}: {exc}", threshold=False,
        )
    return results


# ---------------------------------------------------------------------------
# 报告输出 / JSON / CLI
# ---------------------------------------------------------------------------


def summarize_results(checks: List[CheckResult], strict: bool) -> Dict[str, Any]:
    counts = {status: 0 for status in VALID_STATUSES}
    for item in checks:
        counts[item.status] = counts.get(item.status, 0) + 1
    failed = [item.check_id for item in checks if item.status == STATUS_FAIL]
    warned = [item.check_id for item in checks if item.status == STATUS_WARN]
    skipped = [
        {"check_id": item.check_id, "reason": item.summary}
        for item in checks if item.status == STATUS_SKIP
    ]
    if failed:
        overall = STATUS_FAIL
    elif counts.get(STATUS_WARN, 0) > 0:
        overall = STATUS_WARN
    elif checks:
        overall = STATUS_PASS
    else:
        overall = STATUS_INFO
    strict_failed = bool(strict and failed)
    exit_code = EXIT_STRICT_FAIL if strict_failed else EXIT_OK
    return {
        "overall_status": overall,
        "counts": {status: int(counts.get(status, 0)) for status in VALID_STATUSES},
        "failed_checks": failed,
        "warned_checks": warned,
        "skipped": skipped,
        "strict_mode": bool(strict),
        "strict_failed": strict_failed,
        "threshold_failures": [item.check_id for item in checks if item.status == STATUS_FAIL and item.threshold],
        "exit_code": exit_code,
    }


def _print_section(
    key: str,
    data: Dict[str, Any],
    labels: Dict[str, str],
) -> None:
    print(f"\n[{labels.get(key, key)}]")
    if not isinstance(data, dict):
        print(f"  {data}")
        return
    if key == "simulated_latency":
        haptic = data.get("haptic") or []
        for row in haptic:
            stats = row.get("stats") or {}
            print(
                f"  haptic {row.get('name', '?')}: blocks={row.get('blocks')} "
                f"p50={_fmt(stats.get('p50_ms'))}ms p95={_fmt(stats.get('p95_ms'))}ms "
                f"p99={_fmt(stats.get('p99_ms'))}ms max={_fmt(stats.get('max_ms'))}ms "
                f"over10ms={row.get('over_budget_blocks')} status={row.get('status')}"
            )
        codec = data.get("btcodec") or {}
        if codec.get("available") is False:
            print(f"  btcodec: SKIP ({codec.get('reason')})")
        else:
            print(f"  btcodec libopus: {codec.get('opus_version')}")
            for label, row in (codec.get("feed") or {}).items():
                if "error" in row:
                    print(f"  btcodec feed {label}: WARN ({row.get('error')})")
                    continue
                print(
                    f"  btcodec feed {label}: spk={row['speaker']['packets']} pkts "
                    f"p50={_fmt(row['speaker']['stats_ms'].get('p50_ms'))}ms "
                    f"p99={_fmt(row['speaker']['stats_ms'].get('p99_ms'))}ms | "
                    f"hap={row['haptic']['packets']} pkts "
                    f"p50={_fmt(row['haptic']['stats_ms'].get('p50_ms'))}ms "
                    f"p99={_fmt(row['haptic']['stats_ms'].get('p99_ms'))}ms"
                )
            rt = codec.get("roundtrip") or {}
            if rt and "error" not in rt:
                print(
                    f"  btcodec opus roundtrip: enc_p50={_fmt(rt['encode_ms'].get('p50_ms'))}ms "
                    f"enc_p99={_fmt(rt['encode_ms'].get('p99_ms'))}ms "
                    f"dec_p50={_fmt(rt['decode_ms'].get('p50_ms'))}ms "
                    f"dec_p99={_fmt(rt['decode_ms'].get('p99_ms'))}ms "
                    f"lookahead={rt.get('lookahead_samples')} samples"
                )
            elif rt:
                print(f"  btcodec opus roundtrip: WARN ({rt.get('error')})")
        bridge = data.get("bridge") or {}
        if bridge.get("available") is False:
            print(f"  bridge: SKIP ({bridge.get('reason')})")
        else:
            for row in bridge.get("throughput") or []:
                if "error" in row:
                    print(f"  bridge {row.get('scenario')}: WARN ({row.get('error')})")
                    continue
                print(
                    f"  bridge {row['scenario']}: calls={row['calls']} "
                    f"throughput={_fmt(row['throughput_realtime_x'], 2)}x "
                    f"p50={_fmt(row['call_ms'].get('p50_ms'))}ms "
                    f"p99={_fmt(row['call_ms'].get('p99_ms'))}ms "
                    f"queues={row['max_opus_queue']}/{row['max_haptic_queue']} "
                    f"drops={row['opus_drops']}/{row['haptic_drops']}"
                )
        usbip = data.get("usbip") or {}
        if usbip.get("pacer"):
            stats = usbip["pacer"]
            print(
                f"  usbip pacer: p50={_fmt(stats.get('p50_ms'))}ms "
                f"p95={_fmt(stats.get('p95_ms'))}ms p99={_fmt(stats.get('p99_ms'))}ms "
                f"max={_fmt(stats.get('max_ms'))}ms"
            )
        if usbip.get("pressure"):
            p = usbip["pressure"]
            print(
                f"  usbip queue pressure: submitted={p['submitted']} accepted={p['accepted']} "
                f"stalled={p['stalled']} server_rejected={p['server_iso_pace_rejected']} "
                f"missing={p['missing_replies']}"
            )
        if usbip.get("error"):
            print(f"  usbip: WARN ({usbip['error']})")
        if usbip.get("cleanup"):
            c = usbip["cleanup"]
            print(f"  usbip cleanup: socket_closed={c.get('socket_closed')} "
                  f"server_stopped={c.get('server_stopped')} errors={len(c.get('errors', []))}")
    elif key == "performance":
        imp = data.get("import_metrics") or {}
        print(
            f"  import: {_fmt(imp.get('import_ms'))}ms RSS "
            f"{_fmt(imp.get('rss_before_mb'), 2)}->{_fmt(imp.get('rss_after_mb'), 2)} MiB "
            f"(delta={_fmt(imp.get('rss_delta_mb'))} MiB) cpu_delta={_fmt(imp.get('cpu_delta_ms'))}ms"
        )
        lr = data.get("long_run") or {}
        if lr:
            stats = lr.get("stats_ms") or {}
            print(
                f"  long_run: blocks={lr.get('blocks')} p50={_fmt(stats.get('p50_ms'))}ms "
                f"p95={_fmt(stats.get('p95_ms'))}ms p99={_fmt(stats.get('p99_ms'))}ms "
                f"max={_fmt(stats.get('max_ms'))}ms over10ms={lr.get('over_budget_blocks')}"
            )
            print(
                f"  memory: rss_delta={_fmt(lr.get('rss_delta_mb'))} MiB "
                f"sampled_peak={_fmt(lr.get('sampled_peak_rss_mb'))} MiB "
                f"VmHWM={_fmt(lr.get('vm_hwm_after_mb'))} MiB "
                f"cpu_delta={_fmt(lr.get('cpu_delta_ms'))}ms"
            )
    elif key == "boundary":
        constants = data.get("constants") or {}
        print("  constants: " + " ".join(f"{k}={v}" for k, v in constants.items()))
    elif key == "hardware":
        if data.get("skip_reason"):
            print(f"  SKIP: {data['skip_reason']}")
        for item in data.get("devices") or []:
            fw = item.get("firmware")
            print(
                f"  device {item.get('path')} bus={item.get('bus_label')} "
                f"virtual={item.get('virtual')} edge={item.get('is_edge')} "
                f"uniq={item.get('uniq_masked')} firmware={fw}"
            )
        inp = data.get("input")
        if inp:
            intervals = inp.get("intervals_ms") or {}
            battery = inp.get("battery")
            print(
                f"  input: reports={inp.get('reports')} rate={_fmt(inp.get('rate_hz'), 1)}Hz "
                f"interval_p50={_fmt(intervals.get('p50_ms'))}ms "
                f"p95={_fmt(intervals.get('p95_ms'))}ms jitter={_fmt(inp.get('jitter_ms'))}ms "
                f"battery={battery}"
            )
        feat = data.get("features")
        if feat:
            print(f"  features: {feat.get('summary')} status={feat.get('status')}")
        out = data.get("output")
        if out:
            print(f"  output: {out.get('summary')} status={out.get('status')}")
        act = data.get("actuation")
        if act:
            print(
                f"  actuation: haptic_ok={act.get('haptic', {}).get('ok')} "
                f"speaker_ok={act.get('speaker', {}).get('ok')} "
                f"speaker_skipped={act.get('speaker', {}).get('skipped', False)}"
            )
        cl = data.get("cleanup")
        if cl:
            print(
                f"  cleanup: triggers_off={cl.get('triggers_off')} "
                f"motors_zero={cl.get('motors_zero')} mic_off={cl.get('mic_off')} "
                f"errors={len(cl.get('errors', []))}"
            )
    elif key == "host_summary":
        print(f"  devices: {len(data.get('devices') or [])}")
        print(f"  alsa_cards: {data.get('alsa_cards')}")
        audio = data.get("audio") or {}
        if audio:
            print(
                f"  audio: server={audio.get('server')} pulse={audio.get('pulse_connected')} "
                f"pipewire={audio.get('pipewire_connected')} alsa={audio.get('alsa_present')} "
                f"proc_asound={audio.get('proc_asound_cards_present')} "
                f"selected_backend={audio.get('selected_backend')}"
            )
            print(f"  capabilities: {audio.get('capabilities')}")
        else:
            print("  audio: unavailable")


def print_report(report: Dict[str, Any], args: argparse.Namespace) -> None:
    labels = {
        "simulated_latency": "1. Simulated latency / 模拟延迟与吞吐",
        "performance": "2. Performance & memory / 性能与内存",
        "boundary": "3. Boundary pressure / 边界与协议压力",
        "hardware": "4. Hardware / 真实硬件",
        "host_summary": "5. Host summary / 主机与音频能力汇总",
    }
    env = report.get("environment", {})
    imp = report.get("import_metrics", {})
    print("=" * 88)
    print(f"DualSense Linux Benchmark v{TOOL_VERSION}")
    print(
        f"mode={args.mode} duration={args.duration}s blocks={args.blocks} "
        f"strict={bool(args.strict)} hardware_actuate={bool(args.hardware_actuate)}"
    )
    print(
        f"python={env.get('python')} numpy={env.get('numpy')} "
        f"ds5={env.get('ds5_version')} repo={env.get('repo_root')}"
    )
    print(
        f"import ds5: {_fmt(imp.get('import_ms'))}ms RSS "
        f"{_fmt(imp.get('rss_before_mb'), 2)}->{_fmt(imp.get('rss_after_mb'), 2)} MiB "
        f"(delta={_fmt(imp.get('rss_delta_mb'))} MiB) "
        f"CPU delta={_fmt(imp.get('cpu_delta_ms'))}ms"
    )
    for key in ("simulated_latency", "performance", "boundary", "hardware", "host_summary"):
        if key not in report.get("sections", {}):
            continue
        data = report["sections"][key]
        _print_section(key, data, labels)

    print("\n" + "=" * 88)
    print("Summary table / 汇总表")
    print(f"{'STATUS':<6} {'GROUP':<12} {'CHECK':<38} SUMMARY")
    print("-" * 88)
    checks_data = report.get("checks", [])
    for item in checks_data:
        summary = str(item.get("summary", ""))
        if not args.verbose and len(summary) > 110:
            summary = summary[:107] + "..."
        print(
            f"{item.get('status', '?'):<6} {item.get('group', ''):<12} "
            f"{item.get('check_id', ''):<38} {summary}"
        )
    summary = report.get("summary", {})
    counts = summary.get("counts", {})
    print("-" * 88)
    print(
        "Counts: "
        + " ".join(f"{status}={counts.get(status, 0)}" for status in
                   (STATUS_PASS, STATUS_WARN, STATUS_FAIL, STATUS_SKIP, STATUS_INFO))
        + f" | overall={summary.get('overall_status')} exit={summary.get('exit_code')}"
    )
    if summary.get("skipped"):
        print("Skipped / 跳过原因:")
        for item in summary["skipped"]:
            print(f"  - {item.get('check_id')}: {item.get('reason')}")
    if args.strict:
        print(
            "Strict mode: threshold/invariant failures cause exit code 1 "
            f"(failed={len(summary.get('failed_checks', []))})."
        )
    else:
        print(
            "Info mode: FAIL/WARN are reported in summary but do not change exit code; "
            "use --strict to fail on FAIL."
        )
    if args.verbose:
        print("\nDetailed checks / 详细结果")
        for item in checks_data:
            print(f"\n[{item.get('status')}] {item.get('check_id')} - {item.get('title')}")
            for detail in item.get("details", []):
                print(f"  {detail}")
            print("  metrics=" + json.dumps(_jsonable(item.get("metrics", {})),
                                            ensure_ascii=False, sort_keys=True))
    print("=" * 88)


def _positive_float(text: str) -> float:
    try:
        value = float(text)
    except (TypeError, ValueError) as exc:
        raise argparse.ArgumentTypeError(f"无效数值 / invalid number: {text!r}") from exc
    if not math.isfinite(value) or value <= 0.0:
        raise argparse.ArgumentTypeError(
            f"必须为有限正数 / must be a finite positive number: {text!r}"
        )
    return value


def _positive_fraction(text: str) -> float:
    try:
        value = float(text)
    except (TypeError, ValueError) as exc:
        raise argparse.ArgumentTypeError(f"无效数值 / invalid number: {text!r}") from exc
    if not math.isfinite(value) or value <= 0.0 or value > 1.0:
        raise argparse.ArgumentTypeError(
            f"必须为 (0, 1] 内的有限比例 / must be a finite ratio in (0, 1]: {text!r}"
        )
    return value


def _nonnegative_int(text: str) -> int:
    try:
        value = int(text, 10)
    except (TypeError, ValueError) as exc:
        raise argparse.ArgumentTypeError(f"无效整数 / invalid integer: {text!r}") from exc
    if value < 0:
        raise argparse.ArgumentTypeError(
            f"必须为非负整数 / must be a non-negative integer: {text!r}"
        )
    return value


def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="ds5_benchmark.py",
        description=(
            "DualSense Linux benchmark / scenario test harness. "
            "模拟测试可在无硬件环境运行；真实硬件仅做安全交互，默认不震动/不播音。"
        ),
    )
    parser.add_argument(
        "--mode",
        choices=("all", "simulated", "hardware", "latency", "performance", "boundary"),
        default="all",
        help=(
            "all=模拟全部+检测到硬件时运行硬件；simulated=仅模拟；"
            "hardware=仅硬件；latency=模拟延迟+检测到硬件时运行硬件；"
            "performance=内存/CPU/长跑；boundary=边界压力。默认 all"
        ),
    )
    parser.add_argument(
        "--duration",
        type=_positive_float,
        default=DEFAULT_DURATION_S,
        help="长跑/稳定性模拟时长（秒），默认 5.0；硬件输入采集最多 2 秒",
    )
    parser.add_argument(
        "--blocks",
        type=_nonnegative_int,
        default=0,
        help="覆盖长跑/稳定性测试的 480 样本块数；0 表示按 --duration 自动计算",
    )
    parser.add_argument(
        "--json",
        metavar="PATH",
        default=None,
        help="将完整结构化 JSON 报告写入 PATH（默认只打印报告）",
    )
    parser.add_argument(
        "--verbose",
        action="store_true",
        help="输出详细指标与检查项详情",
    )
    parser.add_argument(
        "--strict",
        action="store_true",
        help="阈值/不变量断言失败时返回非零退出码（1）",
    )
    parser.add_argument(
        "--realtime-budget-ms",
        type=_positive_float,
        default=None,
        metavar="MS",
        help=(
            "实时处理预算 (ms)，默认 10.0；也可通过环境变量 "
            "DS5_REALTIME_BUDGET_MS 配置。持续指标 p99 与 over-budget 比例"
            "均超过阈值才判 FAIL，单次 max 仅 INFO/WARN 展示。"
        ),
    )
    parser.add_argument(
        "--max-over-budget-ratio",
        type=_positive_fraction,
        default=None,
        metavar="RATIO",
        help=(
            "允许超过实时预算的块比例上限 (0,1]，默认 0.01；也可通过环境变量 "
            "DS5_MAX_OVER_BUDGET_RATIO 配置。"
        ),
    )
    parser.add_argument(
        "--hardware-actuate",
        action="store_true",
        help=(
            "显式 opt-in 允许真实硬件写入：中性零有效位输出写延迟测量与低强度"
            "震动/扬声器脉冲；默认只读/非阻塞。仅当本次确实写过输出时才在结束"
            "发送 triggers off/马达归零；不会关闭麦克风流。"
        ),
    )
    return parser


def _write_json(path: str, report: Dict[str, Any]) -> None:
    target = Path(path).expanduser()
    if not str(path).strip():
        raise ValueError("JSON 路径为空 / empty JSON path")
    if target.parent and str(target.parent) not in ("", "."):
        target.parent.mkdir(parents=True, exist_ok=True)
    payload = json.dumps(_jsonable(report), ensure_ascii=False, indent=2, allow_nan=False)
    with open(target, "w", encoding="utf-8") as handle:
        handle.write(payload)
        handle.write("\n")


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = build_arg_parser()
    args = parser.parse_args(argv)

    if np is None:
        print(
            "错误 / Error: 缺少 numpy，无法运行基准测试。\n"
            f"原因 / reason: {_NUMPY_IMPORT_ERROR}\n"
            "请使用项目虚拟环境运行，例如:\n"
            f"  {REPO_ROOT / '.venv' / 'bin' / 'python'} {Path(__file__).resolve()} --mode simulated",
            file=sys.stderr,
        )
        return EXIT_ENV_ERROR

    try:
        mods, import_metrics = load_ds5_modules()
    except Exception as exc:
        print(
            f"错误 / Error: 无法导入 ds5 包: {type(exc).__name__}: {exc}\n"
            f"请确认仓库根目录可导入: {REPO_ROOT}",
            file=sys.stderr,
        )
        return EXIT_ENV_ERROR

    environment = {
        "python": platform.python_version(),
        "platform": platform.platform(),
        "numpy": getattr(np, "__version__", "unknown"),
        "ds5_version": str(getattr(mods.ds5, "__version__", "unknown")),
        "repo_root": str(REPO_ROOT),
    }
    checks: List[CheckResult] = []
    sections: Dict[str, Any] = {}
    mode = args.mode

    def _run_section(name: str, fn: Callable[[], Dict[str, Any]]) -> Dict[str, Any]:
        try:
            return fn()
        except KeyboardInterrupt:
            raise
        except Exception as exc:
            add_check(
                checks, name, f"{name}.unexpected", f"Section {name}",
                STATUS_WARN, f"分节异常（已降级）: {type(exc).__name__}: {exc}",
                details=traceback.format_exc().splitlines()[-4:],
                threshold=False,
            )
            return {"error": f"{type(exc).__name__}: {exc}"}

    try:
        # Run performance earliest in modes that include it so the long-run
        # RSS/VmHWM/tracemalloc baseline is captured before other simulation
        # sections allocate memory. (Import metrics also use a fresh process.)
        if mode in ("all", "simulated", "performance"):
            sections["performance"] = _run_section(
                "performance", lambda: run_performance(mods, args, checks, import_metrics)
            )
        if mode in ("all", "simulated", "latency"):
            sections["simulated_latency"] = _run_section(
                "latency", lambda: run_simulated_latency(mods, args, checks)
            )
        if mode in ("all", "simulated", "boundary"):
            sections["boundary"] = _run_section(
                "boundary", lambda: run_boundary(mods, args, checks)
            )
        if mode in ("all", "hardware", "latency"):
            sections["hardware"] = _run_section(
                "hardware", lambda: run_hardware(mods, args, checks)
            )
        else:
            sections["hardware"] = {
                "selected": False,
                "skip_reason": f"mode={mode} 不运行硬件测试",
            }
        sections["host_summary"] = _run_section(
            "host_summary", lambda: run_host_summary(mods, checks)
        )
    except KeyboardInterrupt:
        print("\n已中断 / Interrupted by user.", file=sys.stderr)
        return EXIT_INTERRUPTED

    summary = summarize_results(checks, strict=bool(args.strict))
    report = {
        "schema_version": SCHEMA_VERSION,
        "tool": "ds5_benchmark",
        "tool_version": TOOL_VERSION,
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "args": vars(args),
        "environment": environment,
        "import_metrics": import_metrics,
        "sections": sections,
        "checks": [item.as_dict() for item in checks],
        "summary": summary,
    }
    print_report(report, args)

    if args.json:
        try:
            _write_json(args.json, report)
            print(f"JSON report written / 已写入 JSON: {Path(args.json).expanduser()}")
        except Exception as exc:
            print(
                f"错误 / Error: 写入 JSON 报告失败: {type(exc).__name__}: {exc}",
                file=sys.stderr,
            )
            return EXIT_ENV_ERROR
    return int(summary.get("exit_code", EXIT_OK))


if __name__ == "__main__":
    raise SystemExit(main())
