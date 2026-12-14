"""When this Mac was last used, and what kind of Mac it is (SPEC §7.3, §8.1, §0 D3).

The time since the last keyboard or mouse input decides the Mac in use, which is the one that shows notifications
(notify.mac_in_use), and whether a Linked Mac's user is active. CoreGraphics gives it through ctypes: a length of time,
never what was typed, and macOS asks for no permission. Nothing of the real Mac is read in safe mode.
"""
from __future__ import annotations

import ctypes
import functools
import math
import subprocess

from ..config import safe_mode

CORE_GRAPHICS = "/System/Library/Frameworks/CoreGraphics.framework/CoreGraphics"
SESSION, ANY_INPUT = 0, 0xFFFFFFFF        # kCGEventSourceStateCombinedSessionState, kCGAnyInputEventType


@functools.cache
def _since_last_event():
    call = ctypes.CDLL(CORE_GRAPHICS).CGEventSourceSecondsSinceLastEventType
    call.restype, call.argtypes = ctypes.c_double, (ctypes.c_int32, ctypes.c_uint32)
    return call


def seconds_since_input() -> float | None:
    """Seconds since the last input event, or None when it cannot be read (then nothing counts as active)."""
    if safe_mode():
        return None
    try:
        seconds = _since_last_event()(SESSION, ANY_INPUT)
    except (OSError, AttributeError):
        return None
    return seconds if math.isfinite(seconds) and seconds >= 0 else None


@functools.cache
def _kind():
    try:
        done = subprocess.run(["/usr/bin/pmset", "-g", "batt"], capture_output=True, text=True, timeout=2, check=False)
    except (OSError, subprocess.SubprocessError):
        return None
    if done.returncode != 0 or not done.stdout.strip():
        return None
    return "laptop" if "InternalBattery" in done.stdout else "desktop"


def mac_kind() -> str | None:
    """"laptop" for a Mac with a battery of its own, else "desktop"; None when it cannot be read. Asked once."""
    return None if safe_mode() else _kind()
