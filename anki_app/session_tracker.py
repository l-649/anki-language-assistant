"""Tracks active browser tabs and triggers auto-shutdown after all tabs close."""

from __future__ import annotations

import threading
from collections.abc import Callable


DEFAULT_IDLE_GRACE_SECONDS = 6.0
DEFAULT_INITIAL_GRACE_SECONDS = 45.0


class ClientSessionTracker:
    """Thread-safe tracker for active SSE client sessions."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._enabled = False
        self._stopping = False
        self._active_clients = 0
        self._on_idle: Callable[[], None] | None = None
        self._idle_grace_seconds = DEFAULT_IDLE_GRACE_SECONDS
        self._timer: threading.Timer | None = None

    @property
    def enabled(self) -> bool:
        with self._lock:
            return self._enabled

    @property
    def stopping(self) -> bool:
        with self._lock:
            return self._stopping

    @property
    def active_clients(self) -> int:
        with self._lock:
            return self._active_clients

    def _cancel_timer_locked(self) -> None:
        if self._timer is not None:
            self._timer.cancel()
            self._timer = None

    def _schedule_timer_locked(self, delay: float) -> None:
        self._cancel_timer_locked()
        timer = threading.Timer(delay, self._fire_if_still_idle)
        timer.daemon = True
        self._timer = timer
        timer.start()

    def _fire_if_still_idle(self) -> None:
        callback: Callable[[], None] | None = None
        with self._lock:
            self._timer = None
            if not self._enabled or self._stopping or self._active_clients > 0:
                return
            self._stopping = True
            callback = self._on_idle
        if callback is not None:
            callback()

    def enable(
        self,
        on_idle: Callable[[], None],
        *,
        idle_grace_seconds: float = DEFAULT_IDLE_GRACE_SECONDS,
        initial_grace_seconds: float = DEFAULT_INITIAL_GRACE_SECONDS,
    ) -> None:
        """Enable auto-shutdown tracking when managed by the windowless launcher."""
        with self._lock:
            self._cancel_timer_locked()
            self._enabled = True
            self._stopping = False
            self._active_clients = 0
            self._on_idle = on_idle
            self._idle_grace_seconds = max(0.05, idle_grace_seconds)
            if initial_grace_seconds > 0:
                self._schedule_timer_locked(initial_grace_seconds)

    def disable(self) -> None:
        """Stop tracking and signal any open SSE streams to close immediately."""
        with self._lock:
            self._cancel_timer_locked()
            self._enabled = False
            self._stopping = True
            self._on_idle = None

    def connect(self) -> None:
        """Register an active browser tab SSE stream."""
        with self._lock:
            self._active_clients += 1
            self._cancel_timer_locked()

    def disconnect(self) -> None:
        """Unregister a closed browser tab and start grace timer when none remain."""
        with self._lock:
            self._active_clients = max(0, self._active_clients - 1)
            if self._enabled and not self._stopping and self._active_clients == 0:
                self._schedule_timer_locked(self._idle_grace_seconds)
