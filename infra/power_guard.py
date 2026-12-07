"""
Windows sleep-prevention & cycle sleep-gap detector.
Zero-op on non-Windows platforms so AWS/Linux workers remain unaffected.
"""
from __future__ import annotations

import logging
import sys
import time

logger = logging.getLogger("crave.power")

_ES_CONTINUOUS = 0x80000000
_ES_SYSTEM_REQUIRED = 0x00000001
_ES_AWAYMODE_REQUIRED = 0x00000040


def keep_awake(enable: bool = True) -> bool:
    """Prevent Windows from idling to sleep while the trading loop runs."""
    if sys.platform != "win32":
        return False
    try:
        import ctypes
        flags = (
            _ES_CONTINUOUS | _ES_SYSTEM_REQUIRED | _ES_AWAYMODE_REQUIRED
            if enable else _ES_CONTINUOUS
        )
        res = ctypes.windll.kernel32.SetThreadExecutionState(flags)
        return bool(res)
    except Exception as e:
        logger.debug(f"[PowerGuard] keep_awake failed: {e}")
        return False


def detect_sleep_gap(last_wall: float, expected_interval_s: float,
                     now_wall: float | None = None) -> float:
    """Return excess downtime seconds (> expected_interval + 90s) if host slept."""
    if last_wall <= 0:
        return 0.0
    now = time.time() if now_wall is None else float(now_wall)
    elapsed = now - float(last_wall)
    threshold = max(float(expected_interval_s) + 90.0, 240.0)
    return elapsed if elapsed > threshold else 0.0
