#!/usr/bin/env python3
"""Generate / verify the fixed-point FIR prototype for Bluetooth haptics.

The runtime module ``ds5/bt_haptic_fir.py`` embeds the 512 Q1.23 coefficients
as a constant table and has no SciPy dependency.  This offline development tool
(which *does* require SciPy) designs the prototype, quantizes it, verifies the
design/fixed-point metrics, and can render or check the module.

Usage:

    ./.venv/bin/python3 tools/gen_haptic_fir.py --check
    ./.venv/bin/python3 tools/gen_haptic_fir.py --output ds5/bt_haptic_fir.py
    ./.venv/bin/python3 tools/gen_haptic_fir.py            # print module source

Design (ADR-0015 section 1):

* 512 taps (16 phases x 32 taps), linear phase, Kaiser beta=5.65
* cutoff 1200 Hz at 48 kHz input, decimated 16:1 to 3 kHz output
* passband 0..1000 Hz ripple <= 0.1 dB (relative to 100 Hz <= 1.5 dB)
* stopband >= 1400 Hz attenuation >= 60 dB
* group delay 255.5 input samples = 5.323 ms
"""
from __future__ import annotations

import argparse
import hashlib
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import numpy as np  # noqa: E402

INPUT_RATE = 48000
OUTPUT_RATE = 3000
DECIMATION = 16
FIR_TAPS = 512
PHASE_COUNT = 16
TAPS_PER_PHASE = 32
CUTOFF_HZ = 1200.0
KAISER_BETA = 5.65
COEFF_BITS = 23
COEFF_SCALE = 1 << COEFF_BITS
GROUP_DELAY_SAMPLES = 255.5
GROUP_DELAY_MS = 5.323

# Acceptance limits from ADR-0015 section 1.
MAX_PASSBAND_RIPPLE_DB = 0.1
MAX_RELATIVE_100HZ_DB = 1.5
MIN_STOPBAND_ATTENUATION_DB = 60.0
STOPBAND_START_HZ = 1400.0


def design_float_coefficients() -> np.ndarray:
    """Design the 512-tap Kaiser-windowed linear-phase low-pass prototype."""
    from scipy import signal

    if FIR_TAPS != PHASE_COUNT * TAPS_PER_PHASE:
        raise ValueError("taps must equal phases * taps_per_phase")
    coeffs = signal.firwin(
        FIR_TAPS,
        cutoff=CUTOFF_HZ,
        window=("kaiser", KAISER_BETA),
        fs=INPUT_RATE,
    )
    coeffs = np.asarray(coeffs, dtype=np.float64)
    if coeffs.shape != (FIR_TAPS,):
        raise ValueError(f"unexpected firwin shape: {coeffs.shape}")
    return coeffs


def round_half_away_from_zero(values: np.ndarray) -> np.ndarray:
    """Round float values to int64 half away from zero (deterministic)."""
    x = np.asarray(values, dtype=np.float64)
    rounded = np.where(x >= 0.0, np.floor(x + 0.5), np.ceil(x - 0.5))
    return rounded.astype(np.int64)


def quantize_q23(coeffs_float: np.ndarray) -> np.ndarray:
    """Quantize normalized prototype coefficients to Q1.23 int32."""
    scaled = np.asarray(coeffs_float, dtype=np.float64) * float(COEFF_SCALE)
    q = round_half_away_from_zero(scaled)
    if np.any(q < -(1 << 31)) or np.any(q > (1 << 31) - 1):
        raise ValueError("Q1.23 coefficient outside int32 range")
    return q.astype(np.int32)


def coefficients_checksum(coeffs_q23: np.ndarray) -> str:
    """SHA-256 over the 512 Q1.23 int32 impulse-response values (LE)."""
    q = np.asarray(coeffs_q23, dtype="<i4")
    if q.shape != (FIR_TAPS,):
        raise ValueError(f"expected {FIR_TAPS} coefficients, got {q.shape}")
    return hashlib.sha256(q.tobytes()).hexdigest()


def frequency_response_db(
    freqs_hz: np.ndarray,
    coeffs_q23: np.ndarray | None = None,
    *,
    quantized: bool = True,
) -> np.ndarray:
    """Magnitude response in dB (DC-normalized 0 dB reference gain)."""
    if coeffs_q23 is None:
        coeffs_q23 = quantize_q23(design_float_coefficients())
    if quantized:
        c = np.asarray(coeffs_q23, dtype=np.float64) / float(COEFF_SCALE)
    else:
        c = np.asarray(design_float_coefficients(), dtype=np.float64)
    freqs = np.atleast_1d(np.asarray(freqs_hz, dtype=np.float64))
    n = np.arange(FIR_TAPS, dtype=np.float64)
    # Chunk frequencies to bound temporary memory for dense checks.
    out = np.empty(freqs.shape[0], dtype=np.float64)
    for start in range(0, freqs.shape[0], 2048):
        chunk = freqs[start:start + 2048]
        phase = np.exp(-2j * np.pi * np.outer(chunk, n) / float(INPUT_RATE))
        response = np.abs(phase @ c)
        out[start:start + chunk.shape[0]] = 20.0 * np.log10(
            np.maximum(response, 1.0e-15)
        )
    return out


def measure_design_metrics(q23: np.ndarray | None = None) -> dict:
    """Measure the quantized prototype against ADR-0015 spectral limits."""
    if q23 is None:
        q23 = quantize_q23(design_float_coefficients())
    q23 = np.asarray(q23, dtype=np.int32)

    passband_freqs = np.linspace(0.0, 1000.0, 4001)
    pass_db = frequency_response_db(passband_freqs, q23)
    pass_ripple = float(np.max(pass_db) - np.min(pass_db))
    at_100 = float(frequency_response_db(np.array([100.0]), q23)[0])
    max_rel_100 = float(np.max(np.abs(pass_db - at_100)))

    stop_freqs = np.linspace(STOPBAND_START_HZ, INPUT_RATE / 2.0, 10001)
    stop_db = frequency_response_db(stop_freqs, q23)
    stop_max = float(np.max(stop_db))
    stop_worst_hz = float(stop_freqs[int(np.argmax(stop_db))])

    named_freqs = (50, 100, 200, 340, 500, 800, 1000, 1400, 2000)
    named_db = frequency_response_db(np.array(named_freqs, dtype=np.float64), q23)
    named_ref = float(named_db[list(named_freqs).index(100)])
    return {
        "taps": FIR_TAPS,
        "phases": PHASE_COUNT,
        "taps_per_phase": TAPS_PER_PHASE,
        "cutoff_hz": CUTOFF_HZ,
        "kaiser_beta": KAISER_BETA,
        "group_delay_samples": GROUP_DELAY_SAMPLES,
        "group_delay_ms": GROUP_DELAY_MS,
        "passband_ripple_db": round(pass_ripple, 6),
        "passband_max_relative_100hz_db": round(max_rel_100, 6),
        "stopband_max_db": round(stop_max, 6),
        "stopband_worst_hz": round(stop_worst_hz, 3),
        "stopband_attenuation_db": round(-stop_max, 6),
        "response_100hz_db": round(at_100, 6),
        "responses_db": {
            str(f): round(float(db - named_ref), 6)
            for f, db in zip(named_freqs, named_db)
        },
        "checksum_sha256": coefficients_checksum(q23),
    }


def check_metrics(metrics: dict) -> list[str]:
    """Return a list of human-readable metric violations (empty == pass)."""
    problems = []
    if metrics["passband_ripple_db"] > MAX_PASSBAND_RIPPLE_DB:
        problems.append(
            f"passband ripple {metrics['passband_ripple_db']} dB exceeds "
            f"{MAX_PASSBAND_RIPPLE_DB} dB"
        )
    if metrics["passband_max_relative_100hz_db"] > MAX_RELATIVE_100HZ_DB:
        problems.append(
            "passband relative to 100 Hz "
            f"{metrics['passband_max_relative_100hz_db']} dB exceeds "
            f"{MAX_RELATIVE_100HZ_DB} dB"
        )
    if metrics["stopband_attenuation_db"] < MIN_STOPBAND_ATTENUATION_DB:
        problems.append(
            f"stopband attenuation {metrics['stopband_attenuation_db']} dB "
            f"is below {MIN_STOPBAND_ATTENUATION_DB} dB"
        )
    return problems


def _coeff_literal_block(q23: np.ndarray, per_line: int = 8) -> str:
    lines = []
    values = [int(v) for v in q23]
    for start in range(0, len(values), per_line):
        row = ", ".join(str(v) for v in values[start:start + per_line])
        lines.append(f"    {row},")
    return "\n".join(lines)


def render_module(q23: np.ndarray | None = None) -> str:
    """Render the complete ``ds5/bt_haptic_fir.py`` module source."""
    if q23 is None:
        q23 = quantize_q23(design_float_coefficients())
    q23 = np.asarray(q23, dtype=np.int32)
    metrics = measure_design_metrics(q23)
    problems = check_metrics(metrics)
    if problems:
        raise RuntimeError("FIR design failed metrics: " + "; ".join(problems))
    if not np.array_equal(q23, q23[::-1]):
        raise RuntimeError("quantized FIR prototype is not linear phase")
    checksum = coefficients_checksum(q23)
    table = _coeff_literal_block(q23)
    return f'''"""Fixed-point FIR prototype for 48 kHz -> 3 kHz Bluetooth haptics.

GENERATED by ``tools/gen_haptic_fir.py``; do not edit the coefficient table by
hand.  Runtime code depends only on numpy and the constant table below (no
SciPy).  The offline generator designs and verifies the prototype:

* {FIR_TAPS} taps ({PHASE_COUNT} phases x {TAPS_PER_PHASE} taps), linear phase
* Kaiser window beta={KAISER_BETA}, cutoff={CUTOFF_HZ:g} Hz at {INPUT_RATE} Hz
* passband 0..1000 Hz ripple {metrics["passband_ripple_db"]:.6f} dB
  (relative to 100 Hz {metrics["passband_max_relative_100hz_db"]:.6f} dB)
* stopband >= {STOPBAND_START_HZ:g} Hz attenuation
  {metrics["stopband_attenuation_db"]:.6f} dB
* group delay {GROUP_DELAY_SAMPLES} input samples = {GROUP_DELAY_MS} ms at 48 kHz

Coefficients are Q1.23 signed int32 normalized so sum(h) ~= 2^23 (unity DC
gain).  ``COEFF_CHECKSUM_SHA256`` is SHA-256 over the 512 coefficients in
impulse-response order, each encoded as little-endian int32.
"""

from __future__ import annotations

import hashlib

import numpy as np

INPUT_RATE = {INPUT_RATE}
OUTPUT_RATE = {OUTPUT_RATE}
DECIMATION = {DECIMATION}
FIR_TAPS = {FIR_TAPS}
PHASE_COUNT = {PHASE_COUNT}
FIR_PHASES = PHASE_COUNT
TAPS_PER_PHASE = {TAPS_PER_PHASE}
CUTOFF_HZ = {CUTOFF_HZ:g}
KAISER_BETA = {KAISER_BETA}
COEFF_BITS = {COEFF_BITS}
Q_FRACTION_BITS = COEFF_BITS
COEFF_SCALE = 1 << COEFF_BITS
GROUP_DELAY_SAMPLES = {GROUP_DELAY_SAMPLES}
GROUP_DELAY_MS = {GROUP_DELAY_MS}

COEFF_CHECKSUM_SHA256 = "{checksum}"
COEFF_CHECKSUM = COEFF_CHECKSUM_SHA256

# 512 Q1.23 int32 coefficients in impulse-response order h[0..511].
HAPTIC_FIR_COEFFS_Q23 = (
{table}
)
FIR_COEFFS_Q23 = HAPTIC_FIR_COEFFS_Q23

_COEFFS_I64 = np.asarray(HAPTIC_FIR_COEFFS_Q23, dtype=np.int64)
_COEFFS_I64_REV = _COEFFS_I64[::-1].copy()
_COEFFS_I64.flags.writeable = False
_COEFFS_I64_REV.flags.writeable = False


def coefficients_q23() -> np.ndarray:
    """Return a writable copy of the 512 Q1.23 int32 coefficients."""
    return np.asarray(HAPTIC_FIR_COEFFS_Q23, dtype=np.int32).copy()


def coefficients_i64_reversed() -> np.ndarray:
    """Return the read-only int64 reversed coefficient vector for FIR dots."""
    return _COEFFS_I64_REV


def phases_q23() -> np.ndarray:
    """Return coefficients as a (PHASE_COUNT, TAPS_PER_PHASE) Q1.23 array.

    Row ``p`` contains ``h[p + {PHASE_COUNT}*j]`` for j=0..{TAPS_PER_PHASE - 1}, i.e.
    the standard polyphase decomposition of the 16:1 decimator.
    """
    flat = np.asarray(HAPTIC_FIR_COEFFS_Q23, dtype=np.int32)
    return flat.reshape(TAPS_PER_PHASE, PHASE_COUNT).T.copy()


def coefficients_checksum(coeffs_q23=None) -> str:
    """Return SHA-256 over the Q1.23 coefficients (little-endian int32)."""
    if coeffs_q23 is None:
        coeffs_q23 = HAPTIC_FIR_COEFFS_Q23
    q = np.asarray(coeffs_q23, dtype="<i4")
    if q.shape != (FIR_TAPS,):
        raise ValueError(f"expected {{FIR_TAPS}} coefficients, got {{q.shape}}")
    return hashlib.sha256(q.tobytes()).hexdigest()


def frequency_response_db(freqs_hz, coeffs_q23=None) -> np.ndarray:
    """Magnitude response in dB of the Q1.23 prototype (numpy only)."""
    if coeffs_q23 is None:
        coeffs_q23 = HAPTIC_FIR_COEFFS_Q23
    c = np.asarray(coeffs_q23, dtype=np.float64) / float(COEFF_SCALE)
    freqs = np.atleast_1d(np.asarray(freqs_hz, dtype=np.float64))
    n = np.arange(FIR_TAPS, dtype=np.float64)
    out = np.empty(freqs.shape[0], dtype=np.float64)
    for start in range(0, freqs.shape[0], 2048):
        chunk = freqs[start:start + 2048]
        phase = np.exp(-2j * np.pi * np.outer(chunk, n) / float(INPUT_RATE))
        out[start:start + chunk.shape[0]] = 20.0 * np.log10(
            np.maximum(np.abs(phase @ c), 1.0e-15)
        )
    return out


def decimate_block_acc(block, history) -> np.ndarray:
    """Convolve one 512-frame block and decimate 16:1 with Q1.23 int64 math.

    ``block`` is shape ``(512, 2)`` int16, ``history`` is shape ``(511, 2)``
    int16 holding the 511 samples immediately preceding the block (zeros for
    a fresh stream).  Output ``m`` (0..31) is the causal FIR output at input
    sample ``n = 16*m + 15``::

        acc[m] = sum_{{k=0..511}} c[k] * x[n - k]

    Returns shape ``(32, 2)`` int64 accumulator values.  Downstream
    quantization divides by ``2^(23+8) = 2^31`` (S16 -> S8 is 2^8, Q1.23 is
    2^23) with round-half-away-from-zero and clamps to [-128, 127].
    """
    block_arr = np.asarray(block, dtype=np.int16)
    hist_arr = np.asarray(history, dtype=np.int16)
    if block_arr.shape != (FIR_TAPS, 2):
        raise ValueError(f"block must have shape ({FIR_TAPS}, 2), got {{block_arr.shape}}")
    if hist_arr.shape != (FIR_TAPS - 1, 2):
        raise ValueError(
            f"history must have shape ({FIR_TAPS - 1}, 2), got {{hist_arr.shape}}"
        )
    extended = np.concatenate((hist_arr, block_arr), axis=0)
    windows = np.lib.stride_tricks.sliding_window_view(
        extended, FIR_TAPS, axis=0
    )
    # windows[t] = x[t : t + 512] where t is the offset from the start of the
    # 511-sample history.  Output m needs the window ending at input sample
    # 16*m + 15, i.e. window start t = 16*m + 15.
    selected = windows[15::16]
    if selected.shape[0] != FIR_TAPS // DECIMATION:
        raise RuntimeError(f"unexpected decimated window count: {{selected.shape}}")
    return np.matmul(selected.astype(np.int64), _COEFFS_I64_REV)
'''


def check_module(path: Path | None = None) -> tuple[bool, dict]:
    """Verify the checked-in/current runtime module against a fresh design."""
    if path is None:
        path = ROOT / "ds5" / "bt_haptic_fir.py"
    q = quantize_q23(design_float_coefficients())
    metrics = measure_design_metrics(q)
    problems = check_metrics(metrics)

    try:
        from ds5 import bt_haptic_fir as fmod
    except Exception as exc:  # pragma: no cover - diagnostic path
        return False, {
            "ok": False,
            "path": str(path),
            "problems": [f"cannot import ds5.bt_haptic_fir: {type(exc).__name__}: {exc}"],
            "metrics": metrics,
        }

    expected_meta = {
        "INPUT_RATE": INPUT_RATE,
        "OUTPUT_RATE": OUTPUT_RATE,
        "DECIMATION": DECIMATION,
        "FIR_TAPS": FIR_TAPS,
        "PHASE_COUNT": PHASE_COUNT,
        "TAPS_PER_PHASE": TAPS_PER_PHASE,
        "CUTOFF_HZ": CUTOFF_HZ,
        "KAISER_BETA": KAISER_BETA,
        "COEFF_BITS": COEFF_BITS,
        "COEFF_SCALE": COEFF_SCALE,
        "GROUP_DELAY_SAMPLES": GROUP_DELAY_SAMPLES,
        "GROUP_DELAY_MS": GROUP_DELAY_MS,
        "COEFF_CHECKSUM_SHA256": metrics["checksum_sha256"],
    }
    for name, expected in expected_meta.items():
        actual = getattr(fmod, name, None)
        if actual != expected:
            problems.append(f"constant {name}={actual!r}, expected {expected!r}")

    table = getattr(fmod, "HAPTIC_FIR_COEFFS_Q23", None)
    if table is None:
        problems.append("missing HAPTIC_FIR_COEFFS_Q23")
    else:
        runtime_q = np.asarray(table, dtype=np.int32)
        if runtime_q.shape != q.shape:
            problems.append(
                f"coefficient count {runtime_q.shape}, expected {q.shape}"
            )
        elif not np.array_equal(runtime_q, q):
            diff = int(np.count_nonzero(runtime_q != q))
            problems.append(f"{diff} coefficient(s) differ from fresh design")
        if runtime_q.size == FIR_TAPS:
            actual_checksum = coefficients_checksum(runtime_q)
            if actual_checksum != metrics["checksum_sha256"]:
                problems.append(
                    "coefficient checksum mismatch: "
                    f"{actual_checksum} != {metrics['checksum_sha256']}"
                )
            if not np.array_equal(runtime_q, runtime_q[::-1]):
                problems.append("runtime coefficient table is not linear phase")
            runtime_metrics = measure_design_metrics(runtime_q)
            problems.extend(check_metrics(runtime_metrics))
        else:
            runtime_metrics = None
    if problems:
        return False, {
            "ok": False,
            "path": str(path),
            "problems": problems,
            "metrics": metrics,
            "runtime_metrics": runtime_metrics if table is not None else None,
        }
    return True, {
        "ok": True,
        "path": str(path),
        "problems": [],
        "metrics": metrics,
        "runtime_metrics": runtime_metrics,
    }


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(
        description="Generate/verify the fixed-point haptic FIR prototype"
    )
    parser.add_argument(
        "--check",
        action="store_true",
        help="verify ds5/bt_haptic_fir.py matches a fresh design and metrics",
    )
    parser.add_argument(
        "--output",
        metavar="PATH",
        default=None,
        help="write generated module source to PATH (default: print to stdout)",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        help="emit check/metrics summary as JSON",
    )
    args = parser.parse_args(argv)

    if args.check:
        ok, report = check_module()
        if args.json:
            print(json.dumps(report, ensure_ascii=False, sort_keys=True))
        else:
            metrics = report["metrics"]
            print(
                f"[haptic-fir] taps={metrics['taps']} "
                f"phases={metrics['phases']}x{metrics['taps_per_phase']} "
                f"group_delay={metrics['group_delay_samples']} samples "
                f"({metrics['group_delay_ms']} ms)"
            )
            print(
                f"[haptic-fir] passband_ripple={metrics['passband_ripple_db']} dB "
                f"rel100={metrics['passband_max_relative_100hz_db']} dB "
                f"stopband={metrics['stopband_attenuation_db']} dB "
                f"checksum={metrics['checksum_sha256']}"
            )
            if report["problems"]:
                for problem in report["problems"]:
                    print(f"[haptic-fir] ERROR: {problem}", file=sys.stderr)
            else:
                print(f"[haptic-fir] OK: {report['path']} matches fresh design")
        return 0 if ok else 1

    source = render_module()
    if args.output:
        out = Path(args.output)
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(source, encoding="utf-8")
        metrics = measure_design_metrics()
        if args.json:
            print(json.dumps(metrics, ensure_ascii=False, sort_keys=True))
        else:
            print(f"wrote {out}")
            print(
                f"[haptic-fir] checksum={metrics['checksum_sha256']} "
                f"passband_ripple={metrics['passband_ripple_db']} dB "
                f"stopband={metrics['stopband_attenuation_db']} dB"
            )
    else:
        sys.stdout.write(source)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
