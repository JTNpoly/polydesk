"""
Keeps the robot's memory low. Python frees memory but Linux often doesn't get it back
(it stays "reserved"), so memory creeps up until the 1100 MB safety restart. These two
tricks hand freed memory back: fewer memory pools, and a 'give it back now' call.
"""
import ctypes
import gc
import logging

log = logging.getLogger("polydesk")
try:
    _libc = ctypes.CDLL("libc.so.6")
except Exception:
    _libc = None


def setup():
    """Call once at start, before threads: use 2 memory pools instead of one per thread."""
    try:
        if _libc is not None:
            _libc.mallopt(-8, 2)      # M_ARENA_MAX = 2
    except Exception as e:
        log.info("mallopt skipped: %s", e)


def trim():
    """Free what's unused and give it back to the system."""
    try:
        gc.collect()
        if _libc is not None:
            _libc.malloc_trim(0)
    except Exception:
        pass
