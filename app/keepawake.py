"""Keep a Windows PC awake without forcing the display to stay on.

``ES_SYSTEM_REQUIRED`` stops idle sleep. ``ES_DISPLAY_REQUIRED`` is intentionally
not set, so the monitor can still power off during a multi-day run.
On any other operating system this is a no-op so the app can be tested elsewhere.
"""

from __future__ import annotations

import sys

ES_CONTINUOUS = 0x80000000
ES_SYSTEM_REQUIRED = 0x00000001
ES_DISPLAY_REQUIRED = 0x00000002


def set_keep_awake(enabled: bool) -> bool:
    """Apply or clear the keep-awake request. Returns False when unsupported."""
    if sys.platform != "win32":
        return False
    import ctypes

    flags = ES_CONTINUOUS | (ES_SYSTEM_REQUIRED if enabled else 0)
    if flags & ES_DISPLAY_REQUIRED:
        raise RuntimeError("display-required must not be set")
    ctypes.windll.kernel32.SetThreadExecutionState(flags)
    return True
