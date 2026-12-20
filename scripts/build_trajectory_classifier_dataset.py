"""
Build a tabular trajectory-episode dataset from MotionGuard benchmark trajectories
for training the LightGBM collision classifier (`models/collision_lgbm.txt`).

Uses MotionGuard's real pipeline:
  analyze_trajectories -> analyze_interactions -> aggregate_interaction_events -> extract_event_features

Labels come strictly from `data/benchmarks/ground_truth.json` (clips without ground-truth
entries are exported with `label=""` as unlabeled so you never silently mislabel them).

Usage:
    python scripts/build_trajectory_classifier_dataset.py
    python scripts/build_trajectory_classifier_dataset.py --train   # requires >= 10 positives + lightgbm
"""

import argparse
import csv
import json
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from src.event_aggregation import aggregate_interaction_events
from src.interaction_analysis import analyze_interactions
from src.ml_classifier import DEFAULT_MODEL_PATH, FEATURE_NAMES, extract_event_features
from src.trajectory_analysis import analyze_trajectories


def _load_jsonl(path: Path) -> List[Dict[str, Any]]:
    return [
        json.loads(line)
        for line in path.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]


def _is_in_crash_interval(
    timestamp_s: float,
    crashes: List[Dict[str, Any]],
    margin_s: float = 0.25,
) -> bool:
    for c in crashes:
        start_s = float(c.get("start_s", 0.0)) - margin_s
        end_s = float(c.get("end_s", 0.0)) + margin_s
        if start_s <= timestamp_s <= end_s:
            return True
    return False


def build_dataset(
    gt_path: Path,
    benchmarks_dir: Path,
    proximity_px: float = 250.0,
    min_closing_speed: float = 5.0,
    min_consecutive: int = 2,
) -> Tuple[List[Dict[str, Any]], Dict[str, int]]:
    gt: Dict[str, Any] = json.loads(gt_path.read_text(encoding="utf-8")) if gt_path.is_file() else {}
    gt_by_traj: Dict[str, Dict[str, Any]] = {}
    for clip_name, meta in gt.items():
        traj_rel = meta.get("trajectory_path")
        if traj_rel:
            gt_by_traj[Path(traj_rel).name] = {"clip_name": clip_name, **meta}

    rows: List[Dict[str, Any]] = []
    stats = {"positive": 0, "negative": 0, "unlabeled": 0}

    for traj_file in sorted(benchmarks_dir.glob("*_trajectories.jsonl")):
        records = _load_jsonl(traj_file)
        traj = analyze_trajectories(records)
        interactions = analyze_interactions(
            traj,
            proximity_threshold_px=proximity_px,
            min_closing_speed_px_s=min_closing_speed,
            min_consecutive_matches=min_consecutive,
        )
        events = aggregate_interaction_events(interactions)

        meta = gt_by_traj.get(traj_file.name)
        for ev in events:
            extracted = extract_event_features(ev)
            ts = float(ev.get("evidence_timestamp_seconds") or ev.get("timestamp_seconds") or 0.0)
            label: Optional[int]
            if meta is None:
                label = None
                stats["unlabeled"] += 1
            elif _is_in_crash_interval(ts, meta.get("crashes") or []):
                label = 1
                stats["positive"] += 1
            else:
                label = 0
                stats["negative"] += 1

            row: Dict[str, Any] = {
                "source_file": traj_file.name,
                "event_id": ev.get("event_id", ""),
                "timestamp_seconds": round(ts, 3),
                "label": "" if label is None else label,
            }
            row.update(extracted["features"])
            rows.append(row)

    return rows, stats


def export_csv(rows: List[Dict[str, Any]], output_path: Path) -> Path:
    output_path.parent.mkdir(parents=True, exist_ok=True)
    fieldnames = ["source_file", "event_id", "timestamp_seconds"] + FEATURE_NAMES + ["label"]
    with output_path.open("w", encoding="utf-8", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=fieldnames)
        writer.writeheader()
        writer.writerows(rows)
    return output_path


def maybe_train_lgbm(rows: List[Dict[str, Any]], model_path: Path) -> int:
    labeled = [r for r in rows if r["label"] in (0, 1)]
    pos = sum(1 for r in labeled if r["label"] == 1)
    neg = sum(1 for r in labeled if r["label"] == 0)

    if pos < 10 or neg < 10:
        print(
            f"[SKIP TRAIN] Only {pos} positive and {neg} negative labeled episodes found. "
            "Need at least 10 of each from real annotated videos (e.g., DoTA / CCD / Nexar) "
            "to avoid severe overfitting."
        )
        return 1

    try:
        import lightgbm as lgb
        import numpy as np
    except ImportError:
        print("[SKIP TRAIN] lightgbm is not installed. Run: pip install lightgbm")
        return 1

    X = np.array([[float(r[name]) for name in FEATURE_NAMES] for r in labeled], dtype=float)
    y = np.array([int(r["label"]) for r in labeled], dtype=int)

    dataset = lgb.Dataset(X, label=y, feature_name=FEATURE_NAMES)
    params = {
        "objective": "binary",
        "metric": "binary_logloss",
        "learning_rate": 0.05,
        "num_leaves": 15,
        "min_data_in_leaf": 5,
        "is_unbalance": True,
        "verbose": -1,
    }
    booster = lgb.train(params, dataset, num_boost_round=100)
    model_path.parent.mkdir(parents=True, exist_ok=True)
    booster.save_model(str(model_path))
    print(f"[TRAINED] Saved LightGBM model ({len(labeled)} rows: {pos} pos / {neg} neg) -> {model_path}")
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description="Build MotionGuard trajectory classifier dataset")
    parser.add_argument("--gt", default=str(ROOT / "data" / "benchmarks" / "ground_truth.json"))
    parser.add_argument("--benchmarks", default=str(ROOT / "data" / "benchmarks"))
    parser.add_argument("--output", default=str(ROOT / "outputs" / "trajectory_classifier_dataset.csv"))
    parser.add_argument("--model-out", default=str(ROOT / DEFAULT_MODEL_PATH))
    parser.add_argument("--train", action="store_true", help="Train LightGBM if enough labeled rows exist")
    args = parser.parse_args()

    rows, stats = build_dataset(Path(args.gt), Path(args.benchmarks))
    out = export_csv(rows, Path(args.output))
    print(
        f"Exported {len(rows)} episodes -> {out}\n"
        f"  Labeled positive (crash): {stats['positive']}\n"
        f"  Labeled negative (normal): {stats['negative']}\n"
        f"  Unlabeled (cctv1/cctv2): {stats['unlabeled']}"
    )
    if args.train:
        return maybe_train_lgbm(rows, Path(args.model_out))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
