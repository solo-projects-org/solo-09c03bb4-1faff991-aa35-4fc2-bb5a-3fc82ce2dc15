"""Injectable UTC clock.

All ledger bookkeeping is done in *UTC epoch seconds*.  Keeping ``time.time``
behind one small function lets tests pin the clock deterministically while
production code keeps using the real wall clock.
"""

from __future__ import annotations

import time


def utc_now_second() -> int:
    """Current UTC time as a whole epoch second (sub-second part truncated)."""
    return int(time.time())
