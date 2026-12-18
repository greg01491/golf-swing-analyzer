"""Listens to a mic source, detects trigger events, and dispatches them --
decoupled from the capture pipeline via a plain callback so this module
knows nothing about cameras/storage (see CONTRIBUTING.md module boundaries)."""

from __future__ import annotations

import threading
import time
from collections.abc import Callable

from golf_sim.audio.level import compute_level_db
from golf_sim.audio.source import AudioSource
from golf_sim.audio.trigger import TriggerDetector


class AudioTriggerService:
    def __init__(
        self,
        source: AudioSource,
        detector: TriggerDetector,
        on_trigger: Callable[[float], None],
    ):
        self.source = source
        self.detector = detector
        self.on_trigger = on_trigger
        self.last_level_db: float | None = None
        self.last_error: str | None = None

        self._armed = threading.Event()
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._dispatch_threads: list[threading.Thread] = []
        self._dispatch_lock = threading.Lock()
        self._stopping = False

    def start(self) -> None:
        with self._dispatch_lock:
            self._stopping = False
        self.source.open()
        self._stop.clear()
        self._thread = threading.Thread(target=self._run, name="audio-trigger", daemon=True)
        try:
            self._thread.start()
        except Exception as start_error:
            self._thread = None
            try:
                self.source.close()
            except Exception as close_error:
                with self._dispatch_lock:
                    self._stopping = True
                raise ExceptionGroup(
                    "failed to start audio listener and release its source",
                    [start_error, close_error],
                ) from start_error
            with self._dispatch_lock:
                self._stopping = True
            raise

    def _run(self) -> None:
        while not self._stop.is_set():
            try:
                block = self.source.read()
            except Exception as exc:
                # Mic unplugged/driver error must not kill the listener
                # thread (NFR5): surface the error, blank the level meter,
                # and keep retrying at a gentle pace in case it comes back.
                self.last_error = str(exc)
                self.last_level_db = None
                time.sleep(1.0)
                continue
            if self._stop.is_set():
                break
            if block is None:
                time.sleep(0.001)
                continue
            self.last_error = None
            level_db = compute_level_db(block.samples)
            self.last_level_db = level_db
            if self._armed.is_set() and self.detector.check(level_db, block.timestamp):
                self._dispatch(block.timestamp)

    def _dispatch(self, trigger_time: float) -> None:
        thread = threading.Thread(target=self.on_trigger, args=(trigger_time,), daemon=True)
        with self._dispatch_lock:
            if self._stopping:
                return
            self._dispatch_threads.append(thread)
            thread.start()

    def arm(self) -> None:
        if self._stop.is_set():
            raise RuntimeError("audio trigger service is stopped")
        self._armed.set()

    def disarm(self) -> None:
        self._armed.clear()

    def is_armed(self) -> bool:
        return self._armed.is_set()

    def manual_trigger(self) -> None:
        """Fallback for when auto-detection misses (FR8) -- bypasses the
        threshold/cooldown check but still starts a cooldown window so it
        doesn't immediately double-fire with a real detection."""
        now = time.monotonic()
        self.detector.reset_cooldown(now)
        self._dispatch(now)

    def request_stop(self) -> None:
        with self._dispatch_lock:
            self._stopping = True
            self._armed.clear()
            self._stop.set()
            self.last_level_db = None

    def release_source(self) -> None:
        self.source.close()

    def wait_stopped(self) -> None:
        deadline = time.monotonic() + 10.0
        if self._thread is not None:
            self._thread.join(timeout=2.0)
            if self._thread.is_alive():
                raise TimeoutError("audio listener did not stop within 2 seconds")
            self._thread = None
        with self._dispatch_lock:
            dispatch_threads = tuple(self._dispatch_threads)
        for thread in dispatch_threads:
            thread.join(timeout=max(0.0, deadline - time.monotonic()))
        still_running = [thread for thread in dispatch_threads if thread.is_alive()]
        with self._dispatch_lock:
            self._dispatch_threads = still_running
        if still_running:
            raise TimeoutError(
                f"{len(still_running)} capture callback(s) did not finish within 10 seconds"
            )
        self.last_level_db = None

    def stop(self) -> None:
        self.request_stop()
        errors: list[Exception] = []
        try:
            self.release_source()
        except Exception as exc:
            errors.append(exc)
        try:
            self.wait_stopped()
        except Exception as exc:
            errors.append(exc)
        if errors:
            raise RuntimeError(
                f"failed to stop audio trigger service: {'; '.join(str(error) for error in errors)}"
            ) from errors[0]
