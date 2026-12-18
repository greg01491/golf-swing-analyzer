"""Orchestrates the per-camera streams and turns a trigger into a saved
session -- the module the audio-trigger service (Phase 2) will call into."""

from __future__ import annotations

import threading
import time
from pathlib import Path

from golf_sim.capture.buffer import RollingBuffer
from golf_sim.capture.extract import extract_window
from golf_sim.capture.resample import resample_to_grid
from golf_sim.capture.source import CameraSource, OpenCVCameraSource
from golf_sim.capture.stream import CameraStream
from golf_sim.capture.writer import SessionWriter
from golf_sim.config import Config, resolve_state_path


class CaptureService:
    def __init__(self, config: Config, sources: dict[str, CameraSource] | None = None):
        self.config = config
        # Must cover the *whole* capture window, not just the pre-trigger delay:
        # extraction keeps polling this same buffer for post-trigger frames too,
        # and eviction is age-relative-to-newest-frame, so anything shorter would
        # evict the start of the window before extraction finishes.
        buffer_age = config.audio_trigger.capture_duration_s + config.cameras.buffer_margin_s

        self.streams: dict[str, CameraStream] = {}
        self.camera_meta: dict[str, dict] = {}
        for dev in config.cameras.devices:
            source = (
                sources[dev.role]
                if sources is not None
                else OpenCVCameraSource(
                    dev.id,
                    dev.width,
                    dev.height,
                    dev.fps,
                    name=dev.name,
                    rotation_deg=dev.rotation_deg,
                    controls=dev,
                )
            )
            buffer = RollingBuffer(max_age_s=buffer_age)
            self.streams[dev.role] = CameraStream(dev.role, source, buffer)
            # a 90/270 rotation swaps the saved frame's actual dimensions --
            # reflect that here so metadata.json matches the real clip
            rotated_90 = dev.rotation_deg in (90, 270)
            self.camera_meta[dev.role] = {
                "camera_id": dev.id,
                "width": dev.height if rotated_90 else dev.width,
                "height": dev.width if rotated_90 else dev.height,
                "fps": dev.fps,
                "device_name": dev.name,
                "rotation_deg": dev.rotation_deg,
                "requested_fps": dev.fps,
            }

        self.writer = SessionWriter(resolve_state_path(config.storage.data_dir))
        self._stop_event = threading.Event()

    def start(self) -> None:
        self._stop_event.clear()
        try:
            for stream in self.streams.values():
                stream.start()
        except Exception as start_error:
            self.request_stop()
            cleanup_errors = []
            try:
                self.release_sources()
            except Exception as exc:
                cleanup_errors.append(exc)
            try:
                self.wait_stopped()
            except Exception as exc:
                cleanup_errors.append(exc)
            if cleanup_errors:
                raise ExceptionGroup(
                    "capture startup failed and cleanup was incomplete",
                    [start_error, *cleanup_errors],
                ) from start_error
            raise

    def request_stop(self) -> None:
        self._stop_event.set()
        for stream in self.streams.values():
            stream.request_stop()

    def release_sources(self) -> None:
        errors = []
        for stream in self.streams.values():
            try:
                stream.release_source()
            except Exception as exc:
                errors.append(exc)
        if errors:
            raise RuntimeError(
                f"failed to release camera sources: {'; '.join(str(error) for error in errors)}"
            ) from errors[0]

    def wait_stopped(self) -> None:
        errors = []
        for stream in self.streams.values():
            try:
                stream.wait_stopped()
            except Exception as exc:
                errors.append(exc)
        if errors:
            raise RuntimeError(
                f"failed to stop camera streams: {'; '.join(str(error) for error in errors)}"
            ) from errors[0]

    def stop(self) -> None:
        self.request_stop()
        errors = []
        try:
            self.release_sources()
        except Exception as exc:
            errors.append(exc)
        try:
            self.wait_stopped()
        except Exception as exc:
            errors.append(exc)
        if errors:
            raise RuntimeError(
                f"failed to stop capture service: {'; '.join(str(error) for error in errors)}"
            ) from errors[0]

    def capture_now(self, trigger_time: float | None = None, club: str | None = None) -> Path:
        """trigger_time defaults to now (manual/dev capture); the audio
        trigger service passes the exact moment it detected the impact so
        the extracted window is anchored to that instant, not to whenever
        this method happens to run."""
        if trigger_time is None:
            trigger_time = time.monotonic()
        pre = self.config.audio_trigger.pre_capture_delay_s
        duration = self.config.audio_trigger.capture_duration_s

        start_time = trigger_time - pre
        clips = {}
        for role, stream in self.streams.items():
            raw = extract_window(
                stream.buffer,
                trigger_time,
                pre,
                duration,
                cancel_event=self._stop_event,
            )
            raw_duration = raw[-1].timestamp - raw[0].timestamp if len(raw) > 1 else 0.0
            self.camera_meta[role].update(
                {
                    "geometry_controls": getattr(stream.source, "control_readbacks", {}),
                    "capture_mode": getattr(stream.source, "capture_mode", {}),
                    "source_frame_count": len(raw),
                    "source_duration_s": round(raw_duration, 6),
                    "source_effective_fps": (
                        round((len(raw) - 1) / raw_duration, 3) if raw_duration > 0 else None
                    ),
                    "resampled_to_grid": True,
                }
            )
            clips[role] = resample_to_grid(
                raw, start_time, duration, fps=self.camera_meta[role]["fps"]
            )
            self.camera_meta[role]["source_receipt_offsets_s"] = [
                round(frame.source_timestamp - start_time, 6) for frame in clips[role]
            ]
        return self.writer.write_session(
            clips,
            self.camera_meta,
            pre,
            duration,
            extra_metadata={"club": club} if club is not None else None,
        )
