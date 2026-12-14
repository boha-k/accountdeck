"""Seconds since this Mac's last keyboard or mouse input (SPEC §7.3, §0 D3). P5 fills it.

It reads CoreGraphics `CGEventSourceSecondsSinceLastEventType(kCGEventSourceStateCombinedSessionState,
kCGAnyInputEventType)` through ctypes; that needs no permission prompt (manual check 7 of §12 confirms it). It decides
the Mac in use (the smallest idle time among Macs heard within 150 s) and whether a Linked Mac's user is active.
"""
from __future__ import annotations


def seconds_since_input() -> float | None:
    """Seconds since the last input event, or None when it cannot be read (then nothing counts as active)."""
    raise NotImplementedError("idle.seconds_since_input: P5")
