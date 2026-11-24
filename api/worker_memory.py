"""Best-effort release of unused memory at worker job boundaries."""

import ctypes
import gc
import logging
import sys


log = logging.getLogger(__name__)


def release_unused_memory():
    """Collect unreachable objects, then ask glibc to return free pages to the OS.

    Call after the job and its exception handler have returned, so traceback
    frames no longer retain the import payload. Live objects (including data
    used by the review thread and shared caches) are left intact. Platforms
    without malloc_trim still benefit from collection.
    """
    try:
        gc.collect()
        if sys.platform != 'linux':
            return
        try:
            trim = ctypes.CDLL(None).malloc_trim
        except (AttributeError, OSError):
            return
        trim.argtypes = [ctypes.c_size_t]
        trim.restype = ctypes.c_int
        trim(0)
    except Exception:
        # Memory housekeeping must never fail a job or stop the worker loop.
        log.warning('Unable to release unused worker memory', exc_info=True)
