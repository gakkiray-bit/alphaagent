"""
Patrol Runner & Concurrency Guard Module (盘中巡检调度与防并发锁模块).
Prevents browser 20s polling and backend 45s daemon threads from racing on patrol_once().
"""

import threading
import time
from typing import Any, Callable, Dict


class PatrolRunner:
    """Serializes intraday patrol execution with non-blocking mutex + minimum cooldown throttle."""

    def __init__(self, min_interval_sec: float = 10.0):
        self._mutex = threading.Lock()
        self._last_finish_ts = 0.0
        self.min_interval_sec = float(min_interval_sec)

    def run_serialized(
        self,
        patrol_fn: Callable[[], Dict[str, Any]],
        fallback_status_fn: Callable[[], Dict[str, Any]],
    ) -> Dict[str, Any]:
        if not self._mutex.acquire(blocking=False):
            return fallback_status_fn()
        try:
            now_ts = time.time()
            if (now_ts - self._last_finish_ts) < self.min_interval_sec:
                return fallback_status_fn()
            res = patrol_fn()
            self._last_finish_ts = time.time()
            return res
        finally:
            self._mutex.release()
