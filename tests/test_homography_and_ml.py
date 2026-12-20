import json
import sys
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from src.homography import (
    bbox_ground_point,
    compute_ground_distance_m,
    compute_homography,
    load_camera_homography,
    project_point,
)
from src.ml_classifier import (
    FEATURE_NAMES,
    export_events_feature_dataset,
    extract_event_features,
    predict_collision_probability,
)


def test_homography_projection_and_ground_distance():
    # Simple scaled 10 px -> 1 m mapping on a flat plane
    img_pts = [(0, 0), (100, 0), (100, 100), (0, 100)]
    world_pts = [(0.0, 0.0), (10.0, 0.0), (10.0, 10.0), (0.0, 10.0)]
    h_mat = compute_homography(img_pts, world_pts)

    gx, gy = project_point((50, 50), h_mat)
    assert gx == pytest.approx(5.0, abs=1e-3)
    assert gy == pytest.approx(5.0, abs=1e-3)

    # Bottom-center of box A is (20, 40) -> (2.0, 4.0) m
    # Bottom-center of box B is (50, 80) -> (5.0, 8.0) m -> distance = 5.0 m
    box_a = [10, 20, 30, 40]
    box_b = [40, 60, 60, 80]
    assert bbox_ground_point(box_a) == (20.0, 40.0)
    dist_m = compute_ground_distance_m(box_a, box_b, h_mat)
    assert dist_m == pytest.approx(5.0, abs=1e-3)


def test_load_camera_homography_from_config():
    cfg = {
        "cameras": {
            "CAM-01": {
                "src_points": [(0, 0), (100, 0), (100, 100), (0, 100)],
                "dst_points_m": [(0, 0), (10, 0), (10, 10), (0, 10)],
            }
        }
    }
    mat = load_camera_homography("CAM-01", config=cfg)
    assert mat is not None and len(mat) == 3
    assert load_camera_homography("CAM-UNKNOWN", config=cfg) is None


def test_feature_extraction_and_dataset_export(tmp_path):
    ev = {
        "event_id": "EVT-1",
        "peak_bbox_iou": 0.15,
        "contact_frame_count": 3,
        "detection_count": 5,
        "duration_seconds": 0.4,
        "minimum_distance_px": 60.0,
        "peak_closing_speed_px_per_second": 90.0,
        "minimum_normalized_distance": 0.8,
        "minimum_ttc_seconds": float("inf"),
        "optical_tau_ttc_seconds": 1.2,
        "post_impact_signals": ["SUDDEN_DECELERATION"],
        "frame_width": 3840,
    }
    extracted = extract_event_features(ev)
    assert extracted["feature_names"] == FEATURE_NAMES
    assert len(extracted["vector"]) == len(FEATURE_NAMES)
    assert extracted["features"]["minimum_distance_norm_1280px"] == pytest.approx(20.0)
    assert extracted["features"]["peak_closing_speed_norm_1280px_s"] == pytest.approx(30.0)
    assert extracted["features"]["minimum_ttc_seconds_capped"] == 10.0
    assert extracted["features"]["has_sudden_deceleration"] == 1.0

    jsonl_out = export_events_feature_dataset([ev], tmp_path / "features.jsonl", labels=[1])
    rows = [json.loads(line) for line in jsonl_out.read_text(encoding="utf-8").splitlines() if line.strip()]
    assert len(rows) == 1 and rows[0]["label"] == 1

    csv_out = export_events_feature_dataset([ev], tmp_path / "features.csv", labels=[0])
    assert csv_out.is_file()


def test_predict_collision_probability_fallback_and_mock_lgbm(tmp_path, monkeypatch):
    ev = {
        "peak_bbox_iou": 0.18,
        "contact_frame_count": 4,
        "detection_count": 5,
        "duration_seconds": 0.3,
        "minimum_distance_px": 15.0,
        "peak_closing_speed_px_per_second": 45.0,
        "post_impact_signals": ["SUDDEN_DECELERATION"],
    }

    fallback = predict_collision_probability(ev, model_path=tmp_path / "nonexistent.txt")
    assert fallback["mode"] == "RULE_FALLBACK"
    assert fallback["predicted_collision"] is True
    assert 0.5 <= fallback["collision_probability"] <= 1.0

    # Mock lightgbm Booster when a model file exists
    model_file = tmp_path / "collision_lgbm.txt"
    model_file.write_text("dummy-lgbm", encoding="utf-8")
    mock_booster = MagicMock()
    mock_booster.predict.return_value = [0.91]
    mock_lgb = SimpleNamespace(Booster=MagicMock(return_value=mock_booster))
    monkeypatch.setitem(sys.modules, "lightgbm", mock_lgb)

    live = predict_collision_probability(ev, model_path=model_file)
    assert live["mode"] == "LIGHTGBM"
    assert live["collision_probability"] == pytest.approx(0.91)
    assert live["predicted_collision"] is True
