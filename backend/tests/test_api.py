import json
from pathlib import Path

import pytest
import yaml
from fastapi.testclient import TestClient
from pydantic import ValidationError

from golf_sim.api.runtime import CaptureRuntime
from golf_sim.api.server import MetricReviewAnnotation, create_app
from golf_sim.audio.source import SyntheticAudioSource
from golf_sim.capture.source import SyntheticCameraSource
from golf_sim.config import CURRENT_METRIC_RANGE_DEFINITION_VERSION, Config, load_config


@pytest.fixture
def config(tmp_path) -> Config:
    raw = yaml.safe_load(load_config().model_dump_json())  # start from real config shape
    raw["storage"]["data_dir"] = str(tmp_path / "data")
    raw["storage"]["db_file"] = str(tmp_path / "data" / "sessions.db")
    # must be test-isolated too -- this fixture previously read the real
    # project's config/calibration/ dir, which silently worked only because
    # that dir happened to be empty; it broke the moment real calibration
    # data existed there from live rig testing
    raw["calibration"]["dir"] = str(tmp_path / "calibration")
    raw["audio_trigger"]["pre_capture_delay_s"] = 0.1
    raw["audio_trigger"]["capture_duration_s"] = 0.2
    raw["cameras"]["buffer_margin_s"] = 0.1
    for dev in raw["cameras"]["devices"]:
        dev["width"], dev["height"], dev["fps"] = 8, 6, 30
    return Config.model_validate(raw)


class FakeProcessor:
    """Stands in for the pose->3D->metrics pipeline: records calls and writes
    a metrics.json so 'processed' state is observable through the API."""

    def __init__(self):
        self.calls = []
        self.finalizer = None

    def __call__(self, session_dir, config):
        self.calls.append(session_dir.name)
        (session_dir / "metrics.json").write_text(json.dumps({"metrics": [], "tips": []}))
        return self.finalizer


@pytest.fixture
def processor() -> FakeProcessor:
    return FakeProcessor()


def _make_client(config, config_path, processor):
    runtime = CaptureRuntime(
        config,
        camera_sources={
            dev.role: SyntheticCameraSource(fps=dev.fps, width=dev.width, height=dev.height)
            for dev in config.cameras.devices
        },
        audio_source=SyntheticAudioSource(amplitudes=[0.001] * 2000),
    )
    app = create_app(config=config, runtime=runtime, config_path=config_path, processor=processor)
    return TestClient(app), runtime


@pytest.fixture
def client(tmp_path, config, processor) -> TestClient:
    config_path = tmp_path / "config.yaml"
    config_path.write_text(yaml.safe_dump(json.loads(config.model_dump_json())))
    test_client, runtime = _make_client(config, config_path, processor)
    with test_client:
        yield test_client
    runtime.stop()


def _fake_session(config, session_id="20260101T000000Z-test0001", with_metrics=True):
    session_dir = __import__("pathlib").Path(config.storage.data_dir) / "sessions" / session_id
    session_dir.mkdir(parents=True)
    (session_dir / "camera_1.mp4").write_bytes(b"fake")
    (session_dir / "camera_2.mp4").write_bytes(b"fake")
    (session_dir / "metadata.json").write_text(
        json.dumps({"session_id": session_id, "created_at": "2026-01-01T00:00:00+00:00"})
    )
    if with_metrics:
        (session_dir / "metrics.json").write_text(json.dumps({"metrics": [], "tips": []}))
    return session_dir


def test_sessions_empty(client):
    assert client.get("/api/sessions").json() == []


def test_ground_reference_requires_confirmation_and_accepted_camera_geometry(client):
    assert client.post("/api/calibration/shot", json={"kind": "ground"}).status_code == 422
    assert (
        client.post(
            "/api/calibration/shot",
            json={"kind": "ground", "level_confirmed": True, "target_confirmed": True},
        ).status_code
        == 409
    )
    assert client.post("/api/calibration/ground", json={"session_ids": []}).status_code == 422
    info = client.get("/api/calibration/info").json()
    assert info["validation_status"] == "legacy-unverified"
    assert info["ground_status"] == "unavailable"


def test_corrupt_candidate_report_does_not_break_status(client, config):
    root = Path(config.calibration.dir)
    root.mkdir(parents=True)
    (root / "last-candidate.json").write_text("not valid JSON")
    response = client.get("/api/calibration/info")
    assert response.status_code == 200
    assert response.json()["last_candidate"]["status"] == "unverified"


def test_pose_out_of_memory_has_actionable_processing_status():
    from golf_sim.api.server import _describe

    message = _describe(RuntimeError("OpenCV Insufficient memory; paging file is too small"))
    assert "memory" in message.lower()
    assert "sequential" in message.lower()


def test_reconstruction_selection_checks_saved_observations_after_compatibility(client, config):
    from golf_sim.pose.calibration_bundle import camera_signatures, publish_bundle

    directory = _fake_session(config)
    metadata = json.loads((directory / "metadata.json").read_text())
    cameras = {}
    for camera in config.cameras.devices:
        camera.name = f"fixed-{camera.role}"
        camera.autofocus = False
        camera.focus = 0
        rotated = camera.rotation_deg in (90, 270)
        cameras[camera.role] = {
            "device_name": camera.name,
            "width": camera.height if rotated else camera.width,
            "height": camera.width if rotated else camera.height,
            "rotation_deg": camera.rotation_deg,
            "requested_fps": camera.fps,
            "geometry_controls": {"autofocus": {"readback": 0}, "focus": {"readback": 0}},
        }
    metadata["cameras"] = cameras
    (directory / "metadata.json").write_text(json.dumps(metadata))
    root = Path(config.calibration.dir)
    root.mkdir(parents=True)
    candidate = root / "candidate.toml"
    candidate.write_text("accepted test geometry")
    accepted = publish_bundle(
        root, candidate, {"status": "accepted"}, camera_signatures(config, metadata)
    )
    response = client.post(
        f"/api/sessions/{directory.name}/reconstruct", json={"bundle_id": accepted["bundle_id"]}
    )
    assert response.status_code == 409
    assert "saved 2D" in response.json()["detail"]
    assert not (directory / "reconstruction-history").exists()


def test_reanalysis_requires_saved_3d_without_modifying_legacy_results(client, config, processor):
    session_dir = _fake_session(config)
    before = (session_dir / "metrics.json").read_bytes()

    response = client.post(f"/api/sessions/{session_dir.name}/reanalyze")

    assert response.status_code == 409
    assert processor.calls == []
    assert (session_dir / "metrics.json").read_bytes() == before


def test_review_annotations_roundtrip_without_rewriting_session_evidence(client, config):
    session_dir = _fake_session(config, session_id="review-annotations-test")
    original_metrics = (session_dir / "metrics.json").read_bytes()
    original_metadata = (session_dir / "metadata.json").read_bytes()
    annotations = {
        "version": 1,
        "marker_annotations": [
            {
                "camera": "camera_1",
                "frame_index": 172,
                "marker": "RHip",
                "label": "occluded",
                "note": "Trail hip hidden behind lead hip in DTL view.",
            },
            {
                "camera": "camera_2",
                "frame_index": 172,
                "marker": "RHip",
                "label": "correct",
                "note": "Separate camera-specific observation.",
            },
        ],
        "metric_annotations": [
            {
                "metric": "hip_turn_deg",
                "definition_id": "hip_turn_deg:2",
                "label": "uncertain",
                "expected_value": None,
                "unit": "deg",
                "note": "Cannot judge until pelvis reconstruction is validated.",
            }
        ],
    }

    saved = client.put(f"/api/sessions/{session_dir.name}/review", json=annotations)

    assert saved.status_code == 200
    assert saved.json() == annotations
    assert client.get(f"/api/sessions/{session_dir.name}/review").json() == annotations
    assert json.loads((session_dir / "review_annotations.json").read_text()) == annotations
    assert (session_dir / "metrics.json").read_bytes() == original_metrics
    assert (session_dir / "metadata.json").read_bytes() == original_metadata


def test_review_annotations_reject_invalid_camera_and_frame(client, config):
    session_dir = _fake_session(config, session_id="invalid-review-annotations-test")
    response = client.put(
        f"/api/sessions/{session_dir.name}/review",
        json={
            "version": 1,
            "marker_annotations": [
                {
                    "camera": "camera_3",
                    "frame_index": -1,
                    "marker": "RHip",
                    "label": "occluded",
                }
            ],
            "metric_annotations": [],
        },
    )

    assert response.status_code == 422
    assert not (session_dir / "review_annotations.json").exists()


def test_session_pose_keypoint_returns_camera_frame_coordinate(client, config):
    session_dir = _fake_session(config, session_id="review-keypoint-coordinate-test")
    metadata_path = session_dir / "metadata.json"
    metadata = json.loads(metadata_path.read_text())
    metadata["cameras"] = {
        "camera_1": {"width": 1280, "height": 720},
        "camera_2": {"width": 720, "height": 1280},
    }
    metadata_path.write_text(json.dumps(metadata))
    pose_dir = session_dir / "pose2sim" / "pose-associated" / "camera_2_json"
    pose_dir.mkdir(parents=True)
    keypoints = [[0.0, 0.0, 0.0] for _ in range(26)]
    keypoints[12] = [357.09, 663.45, 0.64]
    (pose_dir / "camera_2_000172.json").write_text(
        json.dumps(
            {"people": [{"pose_keypoints_2d": [value for point in keypoints for value in point]}]}
        )
    )

    response = client.get(f"/api/sessions/{session_dir.name}/keypoint/camera_2/172/RHip")

    assert response.status_code == 200
    assert response.json() == {
        "camera": "camera_2",
        "frame_index": 172,
        "marker": "RHip",
        "x": 357.09,
        "y": 663.45,
        "confidence": 0.64,
        "width": 720,
        "height": 1280,
    }


def test_review_issues_endpoint_is_read_only_and_reports_missing_evidence(
    client, config, monkeypatch
):
    import golf_sim.analysis.cli as analysis

    directory = _fake_session(config, session_id="review-issues-test")
    before = {path.name: path.read_bytes() for path in directory.iterdir()}
    response = client.get(f"/api/sessions/{directory.name}/review/issues")
    assert response.status_code == 409
    assert client.get("/api/sessions/missing/review/issues").status_code == 404
    payload = {"diagnostic_only": True, "issues": [], "blockers": [], "metrics": []}
    monkeypatch.setattr(analysis, "session_review_issues", lambda *args: payload)
    assert client.get(f"/api/sessions/{directory.name}/review/issues").json() == payload
    assert {path.name: path.read_bytes() for path in directory.iterdir()} == before


def test_metric_review_annotation_rejects_nonfinite_expected_value():
    with pytest.raises(ValidationError):
        MetricReviewAnnotation.model_validate(
            {
                "metric": "hip_turn_deg",
                "definition_id": "hip_turn_deg:2",
                "label": "incorrect",
                "expected_value": float("nan"),
                "unit": "deg",
            }
        )


def test_review_what_if_requires_saved_annotation_and_preserves_original_metrics(
    client, config, monkeypatch
):
    session_dir = _fake_session(config, session_id="review-what-if-test")
    original_metrics = (session_dir / "metrics.json").read_bytes()
    client.put(
        f"/api/sessions/{session_dir.name}/review",
        json={
            "version": 1,
            "marker_annotations": [
                {
                    "camera": "camera_1",
                    "frame_index": 50,
                    "marker": "RHip",
                    "label": "occluded",
                }
            ],
            "metric_annotations": [],
        },
    )
    calls = []

    def diagnostic(directory, active_config, exclusions):
        calls.append((directory, exclusions))
        return {"diagnostic_only": True, "metrics": []}

    monkeypatch.setattr("golf_sim.analysis.cli.analyze_session_what_if", diagnostic)
    endpoint = f"/api/sessions/{session_dir.name}/review/what-if"
    unreviewed = client.post(
        endpoint,
        json={"exclusions": [{"camera": "camera_2", "frame_index": 50, "marker": "RHip"}]},
    )
    assert unreviewed.status_code == 422
    assert calls == []

    response = client.post(
        endpoint,
        json={"exclusions": [{"camera": "camera_1", "frame_index": 50, "marker": "RHip"}]},
    )

    assert response.status_code == 200
    assert response.json()["diagnostic_only"] is True
    assert len(calls) == 1
    assert calls[0][0] == session_dir
    assert calls[0][1][0]["marker"] == "RHip"
    assert (session_dir / "metrics.json").read_bytes() == original_metrics


def test_explicit_reanalysis_does_not_rerun_pose_pipeline(client, config, processor, monkeypatch):
    import threading

    session_dir = _fake_session(config)
    pose_dir = session_dir / "pose2sim" / "pose-3d"
    pose_dir.mkdir(parents=True)
    (pose_dir / "saved_filt_butterworth.trc").write_text("saved landmarks")
    finished = threading.Event()
    calls = []

    def analyze_saved(directory, active_config):
        calls.append(directory)
        finished.set()

    monkeypatch.setattr("golf_sim.analysis.cli.analyze_session", analyze_saved)
    before = (session_dir / "metrics.json").read_bytes()
    client.get(f"/api/sessions/{session_dir.name}")
    client.get("/api/stats")
    assert calls == []
    assert (session_dir / "metrics.json").read_bytes() == before

    response = client.post(f"/api/sessions/{session_dir.name}/reanalyze")

    assert response.status_code == 200
    assert finished.wait(2)
    assert calls == [session_dir]
    assert processor.calls == []


def test_startup_endpoints_expose_backend_and_setup_readiness(client):
    assert client.get("/api/health").json() == {"ready": True}
    startup = client.get("/api/startup").json()
    assert set(startup) == {
        "ready",
        "pose_ready",
        "models_ready",
        "calibration_ready",
        "audio_ready",
        "audio_device",
        "messages",
    }
    assert startup["calibration_ready"] is False
    assert any("Calibrate" in message for message in startup["messages"])


def test_club_must_be_selected_and_is_exposed_in_capture_status(client):
    assert client.post("/api/capture/trigger").status_code == 500
    clubs = client.get("/api/clubs").json()
    assert {"id": "driver", "label": "Driver"} in clubs

    response = client.put("/api/capture/club", json={"club": "7_iron"})
    assert response.json() == {"club": "7_iron"}
    assert client.get("/api/capture/status").json()["selected_club"] == "7_iron"


def test_club_can_change_while_armed_and_is_saved_on_next_capture(client):
    client.put("/api/capture/club", json={"club": "7_iron"})
    assert client.post("/api/capture/arm").status_code == 200

    response = client.put("/api/capture/club", json={"club": "driver"})

    assert response.status_code == 200
    status = client.get("/api/capture/status").json()
    assert status["armed"] is True
    assert status["selected_club"] == "driver"

    assert client.post("/api/capture/trigger").status_code == 200
    capture = _wait_for_capture(client)
    detail = client.get(f"/api/sessions/{capture['last_session']}").json()
    assert detail["metadata"]["club"] == "driver"


def test_sessions_listing_and_detail(client, config):
    _fake_session(config)

    listing = client.get("/api/sessions").json()
    assert len(listing) == 1
    assert listing[0]["id"] == "20260101T000000Z-test0001"
    assert listing[0]["cameras"] == ["camera_1", "camera_2"]
    assert listing[0]["has_metrics"] is True

    detail = client.get("/api/sessions/20260101T000000Z-test0001").json()
    assert detail["metadata"]["created_at"] == "2026-01-01T00:00:00+00:00"
    assert detail["metrics"] == {"metrics": [], "tips": []}


def test_session_defaults_to_my_swings_group(client, config):
    _fake_session(config)
    listing = client.get("/api/sessions").json()
    assert listing[0]["group"] == "My Swings"
    assert listing[0]["label"] is None


def test_patch_session_group_and_label(client, config):
    _fake_session(config)
    res = client.patch(
        "/api/sessions/20260101T000000Z-test0001",
        json={"group": "Professional Swings", "label": "Rory McIlroy Iron Swing"},
    )
    assert res.status_code == 200
    assert res.json() == {
        "id": "20260101T000000Z-test0001",
        "group": "Professional Swings",
        "label": "Rory McIlroy Iron Swing",
    }
    # persisted to metadata.json so it survives reprocessing and shows in listing
    listing = client.get("/api/sessions").json()
    assert listing[0]["group"] == "Professional Swings"
    assert listing[0]["label"] == "Rory McIlroy Iron Swing"
    detail = client.get("/api/sessions/20260101T000000Z-test0001").json()
    assert detail["metadata"]["label"] == "Rory McIlroy Iron Swing"


def test_patch_session_blank_label_clears_and_resets_group(client, config):
    _fake_session(config)
    client.patch(
        "/api/sessions/20260101T000000Z-test0001",
        json={"group": "Professional Swings", "label": "Temp"},
    )
    res = client.patch(
        "/api/sessions/20260101T000000Z-test0001",
        json={"group": "  ", "label": "  "},
    )
    assert res.json() == {
        "id": "20260101T000000Z-test0001",
        "group": "My Swings",
        "label": None,
    }


def test_patch_missing_session_404(client):
    assert client.patch("/api/sessions/nope", json={"label": "x"}).status_code == 404


def test_session_detail_survives_nan_metrics(client, config):
    # a metric derived from a keypoint the pose model lost in some frames can
    # be NaN; metrics.json stores it literally, and Starlette's JSON encoder
    # rejects NaN -- session detail must sanitize it to null rather than 500
    session_dir = _fake_session(config, with_metrics=False)
    (session_dir / "metrics.json").write_text(
        '{"metrics": [{"name": "hip_turn_deg", "value": NaN, "unit": "deg", '
        '"in_range": null, "range": null}], "tips": []}'
    )
    response = client.get("/api/sessions/20260101T000000Z-test0001")
    assert response.status_code == 200
    assert response.json()["metrics"]["metrics"][0]["value"] is None


def test_session_404(client):
    assert client.get("/api/sessions/nope").status_code == 404


def test_video_serving_and_traversal_guard(client, config):
    _fake_session(config)
    ok = client.get("/api/sessions/20260101T000000Z-test0001/video/camera_1")
    assert ok.status_code == 200
    assert ok.content == b"fake"

    bad = client.get("/api/sessions/20260101T000000Z-test0001/video/..%2Fmetadata")
    assert bad.status_code == 404


def test_overlay_video_serving_and_detail_flag(client, config):
    session_dir = _fake_session(config)

    # no overlay produced yet -> 404 and no overlay_cameras in detail
    detail = client.get("/api/sessions/20260101T000000Z-test0001").json()
    assert detail["overlay_cameras"] == []
    missing = client.get("/api/sessions/20260101T000000Z-test0001/video/camera_1?overlay=true")
    assert missing.status_code == 404

    pose_dir = session_dir / "pose2sim" / "pose"
    pose_dir.mkdir(parents=True)
    (pose_dir / "camera_1_pose.mp4").write_bytes(b"overlay")

    detail = client.get("/api/sessions/20260101T000000Z-test0001").json()
    assert detail["overlay_cameras"] == ["camera_1"]
    ok = client.get("/api/sessions/20260101T000000Z-test0001/video/camera_1?overlay=true")
    assert ok.status_code == 200
    assert ok.content == b"overlay"
    # raw clip still served without the flag
    raw = client.get("/api/sessions/20260101T000000Z-test0001/video/camera_1")
    assert raw.content == b"fake"


def test_delete_videos_keeps_stats(client, config):
    session_dir = _fake_session(config)
    (session_dir / "pose2sim" / "pose").mkdir(parents=True)
    (session_dir / "pose2sim" / "pose" / "camera_1_pose.mp4").write_bytes(b"overlay")

    resp = client.delete("/api/sessions/20260101T000000Z-test0001/media")
    assert resp.status_code == 200
    assert resp.json()["deleted"] == 3  # two raw clips + one overlay

    # clips gone, stats retained
    assert not (session_dir / "camera_1.mp4").exists()
    assert not (session_dir / "pose2sim" / "pose" / "camera_1_pose.mp4").exists()
    assert (session_dir / "metrics.json").exists()

    detail = client.get("/api/sessions/20260101T000000Z-test0001").json()
    assert detail["cameras"] == []
    assert detail["metrics"] == {"metrics": [], "tips": []}


def test_delete_videos_404(client):
    assert client.delete("/api/sessions/nope/media").status_code == 404


def test_delete_all_videos_across_sessions(client, config):
    a = _fake_session(config, session_id="20260101T000000Z-a")
    b = _fake_session(config, session_id="20260102T000000Z-b")
    (b / "pose2sim" / "pose").mkdir(parents=True)
    (b / "pose2sim" / "pose" / "camera_1_pose.mp4").write_bytes(b"overlay")

    resp = client.delete("/api/sessions/media")
    assert resp.status_code == 200
    body = resp.json()
    assert body["deleted"] == 5  # a: 2 clips, b: 2 clips + 1 overlay
    assert body["sessions_cleared"] == 2

    # every clip gone, stats retained for both
    assert not (a / "camera_1.mp4").exists()
    assert not (b / "pose2sim" / "pose" / "camera_1_pose.mp4").exists()
    assert (a / "metrics.json").exists()
    assert (b / "metrics.json").exists()


def test_delete_all_videos_empty_is_noop(client):
    resp = client.delete("/api/sessions/media")
    assert resp.status_code == 200
    assert resp.json() == {"deleted": 0, "bytes_freed": 0, "sessions_cleared": 0}


def test_stats_aggregates_metrics_oldest_first(client, config):
    _fake_session(config, session_id="20260101T000000Z-a", with_metrics=False)
    _fake_session(config, session_id="20260102T000000Z-b", with_metrics=False)
    root = Path(config.storage.data_dir) / "sessions"
    (root / "20260101T000000Z-a" / "metadata.json").write_text(
        json.dumps({"created_at": "2026-01-01T00:00:00+00:00"})
    )
    (root / "20260102T000000Z-b" / "metadata.json").write_text(
        json.dumps({"created_at": "2026-01-02T00:00:00+00:00"})
    )
    metric = {
        "name": "swing_plane_deg",
        "value": 72.0,
        "unit": "deg",
        "in_range": False,
        "range": {"min": 42, "max": 68},
    }
    tip = {
        "metric": "swing_plane_deg",
        "direction": "high",
        "severity": 0.154,
        "text": "Your body-pose hand-path estimate is steeper than the target.",
    }
    payload = {"metrics": [metric], "tips": [tip]}
    (root / "20260101T000000Z-a" / "metrics.json").write_text(json.dumps(payload))
    (root / "20260102T000000Z-b" / "metrics.json").write_text(json.dumps(payload))

    stats = client.get("/api/stats").json()
    assert [s["id"] for s in stats] == ["20260101T000000Z-a", "20260102T000000Z-b"]
    assert stats[0]["metrics"][0]["value"] == metric["value"]
    assert stats[0]["metrics"][0]["status"] == "legacy-unverified"
    assert stats[0]["metrics"][0]["in_range"] is None

    detail = client.get("/api/sessions/20260101T000000Z-a").json()
    assert detail["metrics"]["tips"] == []
    assert json.loads((root / "20260101T000000Z-a" / "metrics.json").read_text()) == payload


def test_config_roundtrip_and_validation(client, tmp_path):
    current = client.get("/api/config").json()
    assert "audio_trigger" in current

    # a comment planted in the on-disk file must survive a UI save
    config_file = tmp_path / "config.yaml"
    config_file.write_text("# precious comment\n" + config_file.read_text())

    current["audio_trigger"]["threshold_db"] = -25.0
    assert client.put("/api/config", json=current).status_code == 200
    assert client.get("/api/config").json()["audio_trigger"]["threshold_db"] == -25.0
    assert "# precious comment" in config_file.read_text()

    invalid = {"audio_trigger": {"nonsense": True}}
    assert client.put("/api/config", json=invalid).status_code == 422


@pytest.mark.parametrize(
    ("version", "expected_status"),
    [
        (None, "legacy"),
        (1, "unsupported"),
        (99, "unsupported"),
        (CURRENT_METRIC_RANGE_DEFINITION_VERSION, "current"),
    ],
)
def test_metric_range_status_identifies_legacy_and_unsupported_versions(
    tmp_path, config, processor, version, expected_status
):
    raw = json.loads(config.model_dump_json())
    if version is None:
        raw["metrics"].pop("range_definition_version", None)
    else:
        raw["metrics"]["range_definition_version"] = version
    config_path = tmp_path / "config.yaml"
    config_path.write_text(yaml.safe_dump(raw))
    test_client, runtime = _make_client(config, config_path, processor)

    with test_client:
        response = test_client.get("/api/config/metric-ranges/status")

    assert response.status_code == 200
    assert response.json()["status"] == expected_status
    assert response.json()["configured_version"] == version
    assert response.json()["current_version"] == CURRENT_METRIC_RANGE_DEFINITION_VERSION
    runtime.stop()


def test_accept_reviewed_metric_ranges_migration_backs_up_and_preserves_custom_values(
    tmp_path, config, processor
):
    raw = json.loads(config.model_dump_json())
    raw["metrics"].pop("range_definition_version", None)
    raw["metrics"]["reference_ranges"]["shoulder_turn_deg"] = {"min": 73, "max": 97}
    config_path = tmp_path / "config.yaml"
    original = "# user comment\n" + yaml.safe_dump(raw)
    config_path.write_text(original)
    test_client, runtime = _make_client(config, config_path, processor)

    with test_client:
        response = test_client.post(
            "/api/config/metric-ranges/migrate", json={"action": "accept_existing"}
        )

    assert response.status_code == 200
    migrated = yaml.safe_load(config_path.read_text())
    assert migrated["metrics"]["range_definition_version"] == (
        CURRENT_METRIC_RANGE_DEFINITION_VERSION
    )
    assert migrated["metrics"]["reference_ranges"]["shoulder_turn_deg"] == {
        "min": 73,
        "max": 97,
    }
    assert "# user comment" in config_path.read_text()
    backup_path = config_path.parent / response.json()["backup_file"]
    assert backup_path.read_text() == original
    assert test_client.get("/api/config/metric-ranges/status").json()["status"] == "current"
    runtime.stop()


def test_restore_defaults_metric_ranges_migration_replaces_unknown_version(
    tmp_path, config, processor
):
    raw = json.loads(config.model_dump_json())
    raw["metrics"]["range_definition_version"] = 99
    raw["metrics"]["reference_ranges"]["shoulder_turn_deg"] = {"min": 1, "max": 2}
    config_path = tmp_path / "config.yaml"
    config_path.write_text(yaml.safe_dump(raw))
    test_client, runtime = _make_client(config, config_path, processor)

    with test_client:
        response = test_client.post(
            "/api/config/metric-ranges/migrate", json={"action": "restore_defaults"}
        )

    assert response.status_code == 200
    migrated = yaml.safe_load(config_path.read_text())["metrics"]
    shipped = load_config().metrics
    assert migrated["range_definition_version"] == CURRENT_METRIC_RANGE_DEFINITION_VERSION
    assert migrated["reference_ranges"] == {
        name: values.model_dump() for name, values in shipped.reference_ranges.items()
    }
    assert config_path.with_name(response.json()["backup_file"]).exists()
    runtime.stop()


def test_config_save_preserves_launcher_storage_overrides(config, processor, tmp_path, monkeypatch):
    # The desktop launcher points storage at a writable per-user directory via
    # env vars, but config.yaml keeps the relative defaults. A settings save
    # used to hand the runtime the file's values back, silently repointing
    # captures inside the read-only install dir -- every later capture then
    # died with PermissionError until the app was relaunched.
    config_path = tmp_path / "config.yaml"
    config_path.write_text(yaml.safe_dump(json.loads(config.model_dump_json())))
    test_client, runtime = _make_client(config, config_path, processor)

    user_data = tmp_path / "userdata"
    user_calib = tmp_path / "usercalib"
    monkeypatch.setenv("GOLF_SIM_DATA_DIR", str(user_data))
    monkeypatch.setenv("GOLF_SIM_CALIBRATION_DIR", str(user_calib))

    with test_client as client:
        current = client.get("/api/config").json()
        current["storage"]["data_dir"] = "data"  # the relative default on disk
        current["storage"]["db_file"] = "data/sessions.db"
        current["calibration"]["dir"] = "config/calibration"
        assert client.put("/api/config", json=current).status_code == 200

    assert runtime.config.storage.data_dir == str(user_data)
    assert runtime.config.storage.db_file == str(user_data / "sessions.db")
    assert runtime.config.calibration.dir == str(user_calib)
    runtime.stop()


def test_relative_state_paths_never_resolve_into_a_frozen_install(monkeypatch, tmp_path):
    from golf_sim.config import resolve_state_path

    monkeypatch.setenv("APPDATA", str(tmp_path))
    monkeypatch.setattr("golf_sim.config.sys.frozen", True, raising=False)
    resolved = resolve_state_path("data")
    assert resolved == tmp_path / "golf-swing-analyzer" / "data"

    absolute = tmp_path / "explicit"
    assert resolve_state_path(absolute) == absolute


def _wait_for_capture(client, timeout_s=5.0):
    import time

    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        status = client.get("/api/capture/status").json()
        if status["last_session"] or status["last_error"]:
            return status
        time.sleep(0.05)
    return client.get("/api/capture/status").json()


def _wait_for_processing(client, session_id, timeout_s=5.0):
    import time

    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        status = client.get(f"/api/sessions/{session_id}/process").json()["status"]
        if status != "running":
            return status
        time.sleep(0.05)
    return "running"


def test_auto_process_runs_pipeline_after_capture(client, processor):
    client.put("/api/capture/club", json={"club": "7_iron"})
    client.post("/api/capture/trigger")
    status = _wait_for_capture(client)
    assert status["last_error"] is None
    session_id = status["last_session"]

    assert _wait_for_processing(client, session_id) == "done"
    assert processor.calls == [session_id]
    detail = client.get(f"/api/sessions/{session_id}").json()
    assert detail["metrics"] == {"metrics": [], "tips": []}


def test_results_are_ready_before_optional_media_finalization(client, config, processor):
    import threading

    finalizer_started = threading.Event()
    release_finalizer = threading.Event()

    def finalize():
        finalizer_started.set()
        release_finalizer.wait(timeout=5)

    processor.finalizer = finalize
    session_dir = _fake_session(config, with_metrics=False)
    session_id = session_dir.name

    client.post(f"/api/sessions/{session_id}/process")
    assert _wait_for_processing(client, session_id) == "done"
    assert finalizer_started.wait(timeout=1)
    assert not release_finalizer.is_set()
    release_finalizer.set()


def test_auto_process_off_leaves_session_unprocessed(tmp_path, config, processor):
    raw = json.loads(config.model_dump_json())
    raw["processing"]["auto_process"] = False
    off_config = type(config).model_validate(raw)
    config_path = tmp_path / "config.yaml"
    config_path.write_text(yaml.safe_dump(raw))

    test_client, runtime = _make_client(off_config, config_path, processor)
    with test_client:
        test_client.put("/api/capture/club", json={"club": "7_iron"})
        test_client.post("/api/capture/trigger")
        status = _wait_for_capture(test_client)
        session_id = status["last_session"]
        assert session_id is not None

        import time

        time.sleep(0.3)  # give any (wrong) auto-processing a chance to fire
        assert processor.calls == []
        assert test_client.get(f"/api/sessions/{session_id}/process").json()["status"] == "idle"
    runtime.stop()


def test_config_put_updates_live_runtime_and_disarm_fully_stops_capture(client):
    # disarm must fully tear down capture (not just stop listening), so a
    # subsequent arm() rebuilds CaptureService from the just-saved config --
    # otherwise camera edits (e.g. rotation) are silently ignored until the
    # whole app is relaunched, despite the API claiming disarm/arm applies them
    client.post("/api/capture/arm")
    assert client.get("/api/capture/status").json()["running"] is True

    current = client.get("/api/config").json()
    current["cameras"]["devices"][1]["rotation_deg"] = 90
    assert client.put("/api/config", json=current).status_code == 200

    client.post("/api/capture/disarm")
    assert client.get("/api/capture/status").json()["running"] is False

    client.post("/api/capture/arm")
    assert client.get("/api/capture/status").json()["running"] is True


def test_calibration_shot_capture_and_listing(client, processor):
    client.post("/api/capture/arm")
    shot = client.post(
        "/api/calibration/shot", json={"kind": "intrinsics", "camera": "camera_1"}
    ).json()
    assert set(shot) >= {"id", "kind", "for_camera", "board_frames_detected"}
    assert shot["kind"] == "intrinsics"
    assert shot["for_camera"] == "camera_1"
    # synthetic frames contain no checkerboard
    assert all(v == 0 for v in shot["board_frames_detected"].values())

    shots = client.get("/api/calibration/shots").json()
    assert [s["id"] for s in shots] == [shot["id"]]
    # the stage tag survives the round-trip to disk -- the wizard's per-step
    # "X / N" counter depends on it (steps 1 and 2 used to share one pooled
    # count, so step 2 opened already claiming all of step 1's captures)
    assert shots[0]["for_camera"] == "camera_1"

    # calibration shots stay out of the swing list and never auto-process
    assert client.get("/api/sessions").json() == []
    assert processor.calls == []

    assert client.post("/api/calibration/shot", json={"kind": "bogus"}).status_code == 422
    assert (
        client.post(
            "/api/calibration/shot", json={"kind": "intrinsics", "camera": "camera_9"}
        ).status_code
        == 422
    )


def test_calibration_shots_clear_removes_all_captures(client, config):
    client.post("/api/capture/arm")
    client.post("/api/calibration/shot", json={"kind": "intrinsics"})
    client.post("/api/calibration/shot", json={"kind": "extrinsics"})
    assert len(client.get("/api/calibration/shots").json()) == 2

    response = client.delete("/api/calibration/shots")
    assert response.status_code == 200
    assert response.json() == {"deleted": 2}
    assert client.get("/api/calibration/shots").json() == []

    # the underlying session directories are actually gone, not just
    # unmarked, so stale footage doesn't linger on disk either
    sessions_dir = Path(config.storage.data_dir) / "sessions"
    assert list(sessions_dir.iterdir()) == []


def test_calibration_board_image_matches_configured_corners(client, config):
    response = client.get("/api/calibration/board.png")
    assert response.status_code == 200
    assert response.headers["content-type"] == "image/png"

    import cv2
    import numpy as np

    array = cv2.imdecode(np.frombuffer(response.content, np.uint8), cv2.IMREAD_GRAYSCALE)
    corners = tuple(config.calibration.checkerboard_corners)
    found, _ = cv2.findChessboardCorners(array, corners)
    assert found


def test_diagnostics_system_check(client):
    response = client.get("/api/diagnostics/system")
    assert response.status_code == 200
    body = response.json()
    assert set(body) >= {"cpu_cores", "ram_gb", "free_disk_gb", "meets_minimum", "warnings"}
    assert body["cpu_cores"] > 0


def test_diagnostics_cameras_requires_disarmed(client):
    # the real camera-capability check needs exclusive access to the
    # hardware, so it must refuse to run while capture holds it open
    client.post("/api/capture/arm")
    response = client.get("/api/diagnostics/cameras")
    assert response.status_code == 409


def test_calibration_info_and_compute_guardrails(client):
    info = client.get("/api/calibration/info").json()
    assert info["exists"] is False

    assert (
        client.post("/api/calibration/compute", json={"camera_distance_m": 900}).status_code == 422
    )

    client.post("/api/capture/arm")
    client.post("/api/calibration/shot", json={"kind": "intrinsics"})
    # no extrinsics shot yet -> compute must fail with an actionable error
    client.post("/api/calibration/compute", json={"camera_distance_m": 2.5})
    import time

    deadline = time.monotonic() + 10
    status = {}
    while time.monotonic() < deadline:
        status = client.get("/api/calibration/compute").json()
        if status["state"] != "running":
            break
        time.sleep(0.1)
    assert status["state"] == "error"
    assert "shot" in status["error"]


def test_preview_requires_running_capture(client):
    assert client.get("/api/capture/preview/camera_1").status_code == 503
    client.post("/api/capture/arm")
    import time

    time.sleep(0.4)  # let the synthetic stream buffer a frame
    response = client.get("/api/capture/preview/camera_1")
    assert response.status_code == 200
    assert response.headers["content-type"] == "image/jpeg"


def test_calibration_preview_starts_cameras_without_arming_microphone(client):
    assert client.post("/api/capture/preview/start").json() == {"running": True}
    status = client.get("/api/capture/status").json()
    assert status["running"] is True
    assert status["armed"] is False

    import time

    time.sleep(0.4)
    assert client.get("/api/capture/preview/camera_1").status_code == 200
    assert client.post("/api/calibration/preview/stop").json() == {"running": False}
    assert client.get("/api/capture/status").json()["running"] is False


def test_capture_arm_disarm_and_manual_trigger(client):
    status = client.get("/api/capture/status").json()
    assert status["running"] is False and status["armed"] is False
    client.put("/api/capture/club", json={"club": "7_iron"})

    assert client.post("/api/capture/arm").json() == {"armed": True}
    assert client.get("/api/capture/status").json()["armed"] is True

    assert client.post("/api/capture/disarm").json() == {"armed": False}
    assert client.get("/api/capture/status").json()["armed"] is False

    import time

    client.post("/api/capture/trigger")
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        status = client.get("/api/capture/status").json()
        if status["last_session"] or status["last_error"]:
            break
        time.sleep(0.05)
    assert status["last_error"] is None
    assert status["last_session"] is not None

    sessions = client.get("/api/sessions").json()
    assert any(s["id"] == status["last_session"] for s in sessions)
    detail = client.get(f"/api/sessions/{status['last_session']}").json()
    assert detail["metadata"]["club"] == "7_iron"


def test_desktop_exit_stops_capture_and_gates_new_starts_until_next_launch(client):
    client.put("/api/capture/club", json={"club": "7_iron"})
    assert client.post("/api/capture/arm").status_code == 200
    assert client.get("/api/capture/status").json()["running"] is True

    assert client.post("/api/capture/session/open").json() == {"ready": True}
    reopened = client.get("/api/capture/status").json()
    assert reopened["running"] is False
    assert reopened["armed"] is False

    assert client.post("/api/capture/preview/start").status_code == 200
    preview_stop = client.post("/api/capture/disarm?immediate=true")
    assert preview_stop.status_code == 200, preview_stop.text
    preview_status = client.get("/api/capture/status").json()
    assert preview_status["running"] is False
    assert preview_status["armed"] is False
    assert preview_status["camera_health"] == {}

    assert client.post("/api/capture/session/open").json() == {"ready": True}
    assert client.post("/api/capture/arm").status_code == 200
    stopped = client.post("/api/capture/disarm?immediate=true")
    assert stopped.status_code == 200, stopped.text
    status = client.get("/api/capture/status").json()
    assert status["running"] is False
    assert status["armed"] is False
    assert status["mic_level_db"] is None
    assert status["camera_health"] == {}

    assert client.post("/api/capture/preview/start").status_code == 500
    assert client.post("/api/capture/trigger").status_code == 500

    assert client.post("/api/capture/session/open").json() == {"ready": True}
    assert client.get("/api/capture/status").json()["armed"] is False
    assert client.post("/api/capture/arm").status_code == 200
    assert client.get("/api/capture/status").json()["armed"] is True


def test_arming_works_after_the_calibration_wizard_started_the_cameras(tmp_path, config, processor):
    """Regression: the calibration wizard starts the cameras only, but
    `running` means "cameras up", so arm() skipped start() and left the mic
    uncreated. That surfaced as a message-less 'failed to arm: '."""
    config_path = tmp_path / "config.yaml"
    config_path.write_text(yaml.safe_dump(json.loads(config.model_dump_json())))
    test_client, runtime = _make_client(config, config_path, processor)
    with test_client as client:
        runtime.start_cameras()  # what the calibration wizard does
        assert runtime.running and runtime._audio is None

        response = client.post("/api/capture/arm")

        assert response.status_code == 200, response.text
        assert client.get("/api/capture/status").json()["armed"] is True
    runtime.stop()


def test_manual_capture_works_after_the_calibration_wizard(tmp_path, config, processor):
    """Same camera-only `running` trap on the manual capture path."""
    config_path = tmp_path / "config.yaml"
    config_path.write_text(yaml.safe_dump(json.loads(config.model_dump_json())))
    test_client, runtime = _make_client(config, config_path, processor)
    with test_client as client:
        runtime.start_cameras()
        client.put("/api/capture/club", json={"club": "7_iron"})

        response = client.post("/api/capture/trigger")

        assert response.status_code == 200, response.text
    runtime.stop()


def test_failures_without_a_message_still_explain_themselves(tmp_path, config, processor):
    """An AssertionError stringifies to '', which reached the UI as a bare
    'failed to arm: '. Any failure must name something."""
    config_path = tmp_path / "config.yaml"
    config_path.write_text(yaml.safe_dump(json.loads(config.model_dump_json())))
    test_client, runtime = _make_client(config, config_path, processor)

    def boom():
        raise AssertionError

    with test_client as client:
        runtime.arm = boom
        response = client.post("/api/capture/arm")

        assert response.status_code == 500
        detail = response.json()["detail"]
        assert detail.rstrip().rstrip(":") != "failed to arm"
        assert "AssertionError" in detail
    runtime.stop()
