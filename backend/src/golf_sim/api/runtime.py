"""Holds the live capture + audio-trigger services behind the API.

Kept separate from the FastAPI app so the app stays testable without
touching real cameras/mics: tests construct a CaptureRuntime with synthetic
sources, the real server constructs one from config.
"""

from __future__ import annotations

import logging
import threading
from collections.abc import Callable
from pathlib import Path

from golf_sim.audio.service import AudioTriggerService
from golf_sim.audio.source import AudioSource, SounddeviceMicSource
from golf_sim.audio.trigger import TriggerDetector
from golf_sim.capture.extract import CaptureCancelledError
from golf_sim.capture.service import CaptureService
from golf_sim.capture.source import CameraSource
from golf_sim.config import Club, Config

logger = logging.getLogger(__name__)


class CaptureRuntime:
    def __init__(
        self,
        config: Config,
        camera_sources: dict[str, CameraSource] | None = None,
        audio_source: AudioSource | None = None,
    ):
        self.config = config
        self._camera_sources = camera_sources
        self._audio_source = audio_source
        self._capture: CaptureService | None = None
        self._audio: AudioTriggerService | None = None
        self._lock = threading.RLock()
        self._accepting_starts = True
        self.last_session_dir: Path | None = None
        self.last_error: str | None = None
        self.selected_club: Club | None = None
        # Called with the session dir after every successful capture; the API
        # server wires this to auto-processing when processing.auto_process
        # is enabled. Must not raise.
        self.on_session: Callable[[Path], None] | None = None

    @property
    def running(self) -> bool:
        return self._capture is not None

    @property
    def armed(self) -> bool:
        return self._audio is not None and self._audio.is_armed()

    @property
    def mic_level_db(self) -> float | None:
        return self._audio.last_level_db if self._audio else None

    @property
    def mic_error(self) -> str | None:
        return self._audio.last_error if self._audio else None

    @property
    def camera_health(self) -> dict[str, bool]:
        if self._capture is None:
            return {}
        return {role: stream.healthy for role, stream in self._capture.streams.items()}

    def latest_frame(self, role: str):
        """Most recent buffered frame image for a camera (None if not
        running/empty) -- powers the live preview endpoint."""
        if self._capture is None or role not in self._capture.streams:
            return None
        frame = self._capture.streams[role].buffer.latest()
        return None if frame is None else frame.image

    def capture_calibration_shot(self) -> Path:
        """Immediate capture for the calibration wizard: same pipeline as a
        trigger but never dispatches auto-processing (the caller marks the
        session as a calibration shot instead)."""
        if not self.running:
            self.start_cameras()
        assert self._capture is not None
        import time as _time

        return self._capture.capture_now(_time.monotonic())

    def _on_trigger(self, trigger_time: float) -> None:
        assert self._capture is not None
        club = self.selected_club
        if club is None:
            self.last_error = "select a club before capturing"
            return
        try:
            session_dir = self._capture.capture_now(trigger_time, club=club)
            logger.info("captured session %s", session_dir)
        except CaptureCancelledError:
            return
        except Exception as exc:  # capture failure must not kill the listener (NFR5)
            self.last_error = str(exc)
            logger.exception("capture failed")
            return
        if self.on_session is not None:
            try:
                self.on_session(session_dir)
            except Exception:  # processing kickoff failure must not kill the listener
                logger.exception("on_session hook failed")
        # Publish only after the processing hook has marked the session as
        # running. Otherwise the UI can discover it in this narrow window,
        # observe an idle status, and never poll for the completed results.
        self.last_session_dir = session_dir

    def start_cameras(self) -> None:
        with self._lock:
            self._ensure_starts_allowed()
            if self.running:
                return
            self.last_error = None
            capture = CaptureService(self.config, sources=self._camera_sources)
            capture.start()
            self._capture = capture

    def start(self) -> None:
        with self._lock:
            self._ensure_starts_allowed()
            capture_created = False
            if self._capture is None:
                self.last_error = None
                capture = CaptureService(self.config, sources=self._camera_sources)
                capture.start()
                self._capture = capture
                capture_created = True
            if self._audio is not None:
                return
            audio_source = self._audio_source or SounddeviceMicSource(
                device=self.config.audio_trigger.device
            )
            detector = TriggerDetector(
                threshold_db=self.config.audio_trigger.threshold_db,
                cooldown_s=self.config.audio_trigger.trigger_cooldown_s,
            )
            audio = AudioTriggerService(audio_source, detector, self._on_trigger)
            try:
                audio.start()
            except Exception:
                if capture_created:
                    self._capture.stop()
                    self._capture = None
                raise
            self._audio = audio

    def _ensure_starts_allowed(self) -> None:
        if not self._accepting_starts:
            raise RuntimeError("desktop capture session is closed; reopen the analyzer first")

    def open_desktop_session(self) -> None:
        with self._lock:
            self._accepting_starts = False
            self.stop(immediate=True)
            self._accepting_starts = True

    def stop(self, immediate: bool = False) -> None:
        with self._lock:
            audio = self._audio
            capture = self._capture
            if immediate:
                self._accepting_starts = False
                if audio is not None:
                    audio.request_stop()
                if capture is not None:
                    capture.request_stop()

                audio_errors: list[Exception] = []
                capture_errors: list[Exception] = []
                if audio is not None:
                    try:
                        audio.release_source()
                    except Exception as exc:
                        audio_errors.append(exc)
                if capture is not None:
                    try:
                        capture.release_sources()
                    except Exception as exc:
                        capture_errors.append(exc)
                    try:
                        capture.wait_stopped()
                    except Exception as exc:
                        capture_errors.append(exc)
                if audio is not None:
                    try:
                        audio.wait_stopped()
                    except Exception as exc:
                        audio_errors.append(exc)

                if not audio_errors:
                    self._audio = None
                if not capture_errors:
                    self._capture = None
                errors = audio_errors + capture_errors
            else:
                errors = []
                if audio is not None:
                    try:
                        audio.stop()
                        self._audio = None
                    except Exception as exc:
                        errors.append(exc)
                if capture is not None:
                    try:
                        capture.stop()
                        self._capture = None
                    except Exception as exc:
                        errors.append(exc)
            if errors:
                raise RuntimeError(
                    f"failed to stop capture: {'; '.join(str(error) for error in errors)}"
                ) from errors[0]

    def arm(self) -> None:
        # `running` only reflects the cameras, so the calibration wizard (which
        # calls start_cameras()) leaves _capture set with no mic behind it.
        # Gating on it here skipped start() and left _audio None, surfacing as
        # a message-less AssertionError ("failed to arm: "). start() is
        # idempotent per subsystem, so just always call it.
        with self._lock:
            self.start()
            assert self._audio is not None
            self._audio.arm()

    def disarm(self, immediate: bool = False) -> None:
        # Fully tear down (not just stop listening) so a subsequent arm()
        # rebuilds CaptureService from self.config -- otherwise the
        # OpenCVCameraSource instances built at the last start() silently
        # keep stale settings (e.g. camera rotation) until the whole app is
        # relaunched, even though PUT /api/config claims disarm/arm applies it.
        self.stop(immediate=immediate)

    def manual_trigger(self) -> None:
        if self.selected_club is None:
            raise ValueError("select a club before capturing")
        # Same camera-only `running` trap as arm(): after the calibration
        # wizard the mic has never been created.
        with self._lock:
            self.start()
            assert self._audio is not None
            self._audio.manual_trigger()

    def select_club(self, club: Club) -> None:
        self.selected_club = club
        self.last_error = None
