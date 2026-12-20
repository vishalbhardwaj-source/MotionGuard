"""
Trajectory-Episode Feature Extraction & LightGBM Inference Hook for MotionGuard.

Provides:
  - Fixed-schema tabular feature extraction from aggregated interaction episodes
  - Dataset export (JSONL / CSV) for training on held-out DoTA / CCD / CCTV splits
  - Optional LightGBM model inference with deterministic rule-based fallback
    when no trained model artifact is present
"""

import csv
import json
import math
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence

from src.homography import compute_ground_distance_m
from src.risk_engine import _resolution_scale_factor, is_emergency_dispatch_eligible

DEFAULT_MODEL_PATH = Path("models") / "collision_lgbm.txt"

FEATURE_NAMES: List[str] = [
    "peak_bbox_iou",
    "contact_frame_count",
    "detection_count",
    "duration_seconds",
    "minimum_distance_norm_1280px",
    "peak_closing_speed_norm_1280px_s",
    "minimum_normalized_distance",
    "minimum_ttc_seconds_capped",
    "optical_tau_ttc_seconds_capped",
    "has_sudden_deceleration",
    "ground_distance_m",
]


def _safe_float(val: Any, default: float = 0.0, cap: Optional[float] = None) -> float:
    try:
        f = float(val)
        if not math.isfinite(f):
            return cap if cap is not None else default
        if cap is not None:
            return min(cap, max(0.0, f))
        return f
    except (TypeError, ValueError):
        return default


def extract_event_features(
    event: Dict[str, Any],
    homography_matrix: Optional[Sequence[Sequence[float]]] = None,
) -> Dict[str, Any]:
    """
    Extract a normalized tabular feature dict and ordered vector from an
    interaction event dictionary.
    """
    scale = _resolution_scale_factor(event)

    min_dist_raw = _safe_float(event.get("minimum_distance_px"), default=999.0)
    closing_raw = _safe_float(event.get("peak_closing_speed_px_per_second"), default=0.0)

    ground_dist_m = event.get("ground_distance_m")
    if ground_dist_m is None and homography_matrix is not None:
        box_a = event.get("bbox_1") or event.get("bbox_a")
        box_b = event.get("bbox_2") or event.get("bbox_b")
        if box_a and box_b:
            ground_dist_m = compute_ground_distance_m(box_a, box_b, homography_matrix)

    post_signals = event.get("post_impact_signals") or []
    contact_frames = event.get("contact_frame_count")
    if contact_frames is None:
        contact_frames = event.get("detection_count", 0) if _safe_float(event.get("peak_bbox_iou")) >= 0.05 else 0

    feature_dict = {
        "peak_bbox_iou": _safe_float(event.get("peak_bbox_iou"), default=0.0),
        "contact_frame_count": _safe_float(contact_frames, default=0.0),
        "detection_count": _safe_float(event.get("detection_count"), default=0.0),
        "duration_seconds": _safe_float(event.get("duration_seconds"), default=0.0),
        "minimum_distance_norm_1280px": round(min_dist_raw / scale, 4),
        "peak_closing_speed_norm_1280px_s": round(closing_raw / scale, 4),
        "minimum_normalized_distance": _safe_float(event.get("minimum_normalized_distance"), default=5.0, cap=10.0),
        "minimum_ttc_seconds_capped": _safe_float(event.get("minimum_ttc_seconds"), default=10.0, cap=10.0),
        "optical_tau_ttc_seconds_capped": _safe_float(event.get("optical_tau_ttc_seconds"), default=10.0, cap=10.0),
        "has_sudden_deceleration": 1.0 if "SUDDEN_DECELERATION" in post_signals else 0.0,
        "ground_distance_m": _safe_float(ground_dist_m, default=-1.0),
    }

    vector = [feature_dict[name] for name in FEATURE_NAMES]
    return {
        "feature_names": list(FEATURE_NAMES),
        "features": feature_dict,
        "vector": vector,
    }


def export_events_feature_dataset(
    events: Sequence[Dict[str, Any]],
    output_path: str | Path,
    labels: Optional[Sequence[int]] = None,
    homography_matrix: Optional[Sequence[Sequence[float]]] = None,
) -> Path:
    """
    Export episode feature vectors to JSONL or CSV for LightGBM training/evaluation.
    """
    if labels is not None and len(labels) != len(events):
        raise ValueError("labels length must match events length.")

    out = Path(output_path)
    out.parent.mkdir(parents=True, exist_ok=True)

    rows = []
    for idx, ev in enumerate(events):
        extracted = extract_event_features(ev, homography_matrix=homography_matrix)
        row = {"event_id": ev.get("event_id", f"EVT-{idx}")}
        row.update(extracted["features"])
        if labels is not None:
            row["label"] = int(labels[idx])
        rows.append(row)

    if out.suffix.lower() == ".csv":
        fieldnames = ["event_id"] + FEATURE_NAMES + (["label"] if labels is not None else [])
        with out.open("w", encoding="utf-8", newline="") as f:
            writer = csv.DictWriter(f, fieldnames=fieldnames)
            writer.writeheader()
            writer.writerows(rows)
    else:
        with out.open("w", encoding="utf-8") as f:
            for row in rows:
                f.write(json.dumps(row) + "\n")

    return out


def predict_collision_probability(
    event: Dict[str, Any],
    model_path: Optional[str | Path] = None,
    homography_matrix: Optional[Sequence[Sequence[float]]] = None,
    threshold: float = 0.5,
) -> Dict[str, Any]:
    """
    Predict collision probability for an interaction event.
    Uses a trained LightGBM Booster if `model_path` exists and `lightgbm` is installed;
    otherwise falls back to a deterministic kinematic heuristic score.
    """
    extracted = extract_event_features(event, homography_matrix=homography_matrix)
    target_model = Path(model_path) if model_path else DEFAULT_MODEL_PATH

    if target_model.is_file():
        try:
            import lightgbm as lgb

            booster = lgb.Booster(model_file=str(target_model))
            preds = booster.predict([extracted["vector"]])
            prob = float(preds[0])
            prob = min(1.0, max(0.0, prob))
            return {
                "mode": "LIGHTGBM",
                "model_path": str(target_model),
                "collision_probability": round(prob, 4),
                "predicted_collision": prob >= threshold,
                "features": extracted["features"],
            }
        except Exception:
            pass

    # Deterministic rule-based fallback when no trained LightGBM model is available
    f = extracted["features"]
    eligible = is_emergency_dispatch_eligible(event)
    iou_term = min(1.0, f["peak_bbox_iou"] / 0.25) * 0.40
    speed_term = min(1.0, f["peak_closing_speed_norm_1280px_s"] / 60.0) * 0.35
    dist_term = max(0.0, 1.0 - f["minimum_distance_norm_1280px"] / 80.0) * 0.15
    decel_term = 0.10 if f["has_sudden_deceleration"] > 0 else 0.0
    prob = min(0.99, max(0.01, iou_term + speed_term + dist_term + decel_term))
    if eligible and prob < 0.75:
        prob = 0.75

    return {
        "mode": "RULE_FALLBACK",
        "model_path": None,
        "collision_probability": round(prob, 4),
        "predicted_collision": bool(eligible or prob >= threshold),
        "features": extracted["features"],
    }
