"""Numbered steps for one project, with a regular sign of life in the log while a step is busy.

A step can be one long `svn` or `cm` command that says nothing until it ends. A background thread writes a line for it
every few seconds, so a slow run and a stuck run do not look the same.
"""

from __future__ import annotations

import logging
import threading
import time
from typing import Callable

STEPS = 6
FIRST_MINUTES = 120.0  # seconds with a line every QUICK seconds; a longer step gets one every SLOW seconds
QUICK, SLOW = 10.0, 30.0


def duration(seconds: float) -> str:
    whole = int(seconds)
    return f"{whole // 60}m {whole % 60:02d}s" if whole >= 60 else f"{whole}s"


class Steps:
    """``start`` ends the step before it; ``close`` ends the last one."""

    def __init__(self, log: logging.Logger, label: str) -> None:
        self._log, self._label = log, label
        self._lock = threading.Lock()
        self._over = threading.Event()
        self._thread: threading.Thread | None = None
        self.stage = "Setup"
        self._head = ""
        self._detail: Callable[[], str] | None = None
        self._count = ""
        self._began = self._said = 0.0

    def start(self, number: int, text: str, detail: Callable[[], str] | None = None) -> None:
        """``detail`` is asked for a short status, such as "120 of 745 files", each time a line is due."""
        self._finish()
        with self._lock:
            self.stage = f"Step {number}/{STEPS} {text}"
            self._head = f"[{self._label}] step {number}/{STEPS} {text}"
            self._detail, self._count = detail, ""
            self._began = self._said = time.monotonic()
        self._log.info("%s", self._head)
        if self._thread is None:
            self._thread = threading.Thread(target=self._beat, daemon=True)
            self._thread.start()

    def tick(self, done: int, total: int, what: str) -> None:
        """Remember how far the step is; the next line shows it."""
        self._count = f"{done:,} of {total:,} {what}"

    def close(self, finished: bool = True) -> None:
        """Stop. A step that failed is not reported as finished."""
        if finished:
            self._finish()
        with self._lock:
            self._head = ""
        self._over.set()

    def _finish(self) -> None:
        with self._lock:
            head, self._head = self._head, ""
            took = time.monotonic() - self._began
        if head:
            self._log.info("%s: finished in %s", head, duration(took))

    def _beat(self) -> None:
        while not self._over.wait(min(QUICK, 1.0)):
            with self._lock:
                head, detail, began, said = self._head, self._detail, self._began, self._said
            now = time.monotonic()
            if not head or now - said < (QUICK if now - began < FIRST_MINUTES else SLOW):
                continue
            try:
                status = detail() if detail else self._count
            except Exception:  # noqa: BLE001 - a status line must never stop a run
                status = ""
            with self._lock:
                if self._head != head:  # the step ended meanwhile
                    continue
                self._said = time.monotonic()
                self._log.info("%s: %s%s so far", head, f"{status}, " if status else "still working, ", duration(now - began))
