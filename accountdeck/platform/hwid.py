"""Which Mac this is, as a hash of its hardware id (SPEC §3.4, `hw`).

Migration Assistant and a cloned disk bring a data folder to another Mac together with its keychain, so nothing in the
two tells the new Mac from the old one. The id that macOS gives for the hardware does: it stays the same through
restarts and updates, and another Mac or a new logic board has another one. Only its hash is kept, so nobody can read
this Mac's id out of the keychain items. Nothing of the real Mac is read in safe mode.
"""
from __future__ import annotations

import ctypes
import functools
import hashlib

from ..config import safe_mode

_CONTEXT = b"AD2 link hw v1"          # both keychain items hold the hash, so this is frozen once 2.4 is released
_WAIT = 2                             # seconds; with 0 the call could wait for ever
MADE_UP = hashlib.sha256(_CONTEXT + b"safe mode").hexdigest()


class _Timespec(ctypes.Structure):
    _fields_ = (("tv_sec", ctypes.c_long), ("tv_nsec", ctypes.c_long))


@functools.cache
def _gethostuuid():
    call = ctypes.CDLL(None).gethostuuid
    call.restype, call.argtypes = ctypes.c_int, (ctypes.c_char_p, ctypes.POINTER(_Timespec))
    return call


def hardware_hash() -> str | None:
    """64 hex that are the same at every start on this Mac and on no other one, or None when macOS doesn't say: then
    this Mac is taken for the one that wrote the items. A made-up value in safe mode."""
    if safe_mode():
        return MADE_UP
    uuid = ctypes.create_string_buffer(16)
    try:
        failed = _gethostuuid()(uuid, ctypes.byref(_Timespec(_WAIT, 0)))
    except (OSError, AttributeError):
        return None
    return None if failed or not any(uuid.raw) else hashlib.sha256(_CONTEXT + uuid.raw).hexdigest()
