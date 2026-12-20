"""
Incremental batch downloader, YOLO11n+ByteTrack extractor, and LightGBM trainer
using the ungated Nexar Collision Prediction mirror on Hugging Face.

Caches downloaded videos and extracted trajectories so you can pull and train
in batches (`--offset 0 --batch-size 20`, then `--offset 20 --batch-size 20`, ...).

Usage:
    python scripts/nexar_batch_train.py --batch-size 20 --offset 0
"""

import argparse
import csv
import json
import sys
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from src.event_aggregation import aggregate_interaction_events
from src.interaction_analysis import analyze_interactions
from src.ml_classifier import DEFAULT_MODEL_PATH, FEATURE_NAMES, extract_event_features
from src.trajectory_analysis import analyze_trajectories

REPO_ID = "akhil0790/nexar_collision_prediction"
VEHICLE_CLASSES = [2, 3, 5, 7]  # car, motorcycle, bus, truck


def _load_metadata(meta_path: Path) -> List[Dict[str, str]]:
    with meta_path.open("r", encoding="utf-8", newline="") as f:
        return list(csv.DictReader(f))


def _ensure_metadata(meta_dir: Path) -> Tuple[List[Dict[str, str]], List[Dict[str, str]]]:
    from huggingface_hub import hf_hub_download

    meta_dir.mkdir(parents=True, exist_ok=True)
    pos_path = hf_hub_download(
        repo_id=REPO_ID,
        filename="train/positive/metadata.csv",
        repo_type="dataset",
        local_dir=str(meta_dir),
    )
    neg_path = hf_hub_download(
        repo_id=REPO_ID,
        filename="train/negative/metadata.csv",
        repo_type="dataset",
        local_dir=str(meta_dir),
    )
    pos_rows = [
        r for r in _load_metadata(Path(pos_path))
        if r.get("file_name") and r.get("time_of_event")
    ]
    neg_rows = [r for r in _load_metadata(Path(neg_path)) if r.get("file_name")]
    return pos_rows, neg_rows


def _download_clip(rel_path: str, videos_dir: Path) -> Path:
    from huggingface_hub import hf_hub_download

    target = videos_dir / rel_path
    if target.is_file():
        return target
    local = hf_hub_download(
        repo_id=REPO_ID,
        filename=rel_path,
        repo_type="dataset",
        local_dir=str(videos_dir),
    )
    return Path(local)


def _extract_window_trajectories(
    video_path: Path,
    model: Any,
    start_s: float,
    end_s: float,
    device: str = "0",
) -> List[Dict[str, Any]]:
    import cv2

    cap = cv2.VideoCapture(str(video_path))
    if not cap.isOpened():
        return []
    try:
        fps = cap.get(cv2.CAP_PROP_FPS) or 30.0
        total_frames = int(cap.get(cv2.CAP_PROP_FRAME_COUNT) or 0)
        width = int(cap.get(cv2.CAP_PROP_FRAME_WIDTH) or 1280)
        height = int(cap.get(cv2.CAP_PROP_FRAME_HEIGHT) or 720)
        start_frame = max(0, int(start_s * fps))
        end_frame = min(total_frames, int(end_s * fps)) if total_frames > 0 else int(end_s * fps)
        if start_frame > 0:
            cap.set(cv2.CAP_PROP_POS_FRAMES, start_frame)

        # Reset tracker state between clips
        if hasattr(model, "predictor") and model.predictor is not None:
            model.predictor.trackers = []

        records: List[Dict[str, Any]] = []
        frame_idx = start_frame
        while frame_idx < end_frame:
            ok, frame = cap.read()
            if not ok:
                break
            results = model.track(
                frame,
                persist=True,
                tracker="bytetrack.yaml",
                classes=VEHICLE_CLASSES,
                conf=0.25,
                device=device,
                verbose=False,
            )
            ts = frame_idx / fps
            res = results[0]
            if res.boxes is not None and res.boxes.id is not None:
                ids = res.boxes.id.int().cpu().tolist()
                cls_ids = res.boxes.cls.int().cpu().tolist()
                confs = res.boxes.conf.float().cpu().tolist()
                xyxy = res.boxes.xyxy.float().cpu().tolist()
                names = res.names
                for tid, cid, conf, box in zip(ids, cls_ids, confs, xyxy):
                    x1, y1, x2, y2 = box
                    cx = (x1 + x2) / 2.0
                    cy = (y1 + y2) / 2.0
                    records.append(
                        {
                            "frame_index": frame_idx,
                            "timestamp_seconds": round(ts, 4),
                            "track_id": int(tid),
                            "class_name": str(names.get(cid, cid)),
                            "confidence": round(float(conf), 4),
                            "bbox_xyxy": [round(x1, 2), round(y1, 2), round(x2, 2), round(y2, 2)],
                            "centroid": [round(cx, 2), round(cy, 2)],
                            "frame_width": width,
                            "frame_height": height,
                        }
                    )
            frame_idx += 1
        return records
    finally:
        cap.release()


def _extract_episodes_from_records(
    records: List[Dict[str, Any]],
) -> List[Dict[str, Any]]:
    if not records:
        return []
    normalized = []
    for r in records:
        if "bbox_xyxy" not in r and "bbox" in r:
            r = {**r, "bbox_xyxy": r["bbox"]}
        normalized.append(r)
    traj = analyze_trajectories(normalized)
    interactions = analyze_interactions(
        traj,
        proximity_threshold_px=220.0,
        min_closing_speed_px_s=5.0,
        min_consecutive_matches=2,
    )
    return aggregate_interaction_events(interactions)


def _train_and_evaluate(
    rows: List[Dict[str, Any]],
    model_path: Path,
) -> Dict[str, Any]:
    import lightgbm as lgb
    import numpy as np

    X = np.array([[float(r[n]) for n in FEATURE_NAMES] for r in rows], dtype=float)
    y = np.array([int(r["label"]) for r in rows], dtype=int)
    groups = np.array([r["clip_id"] for r in rows])

    # Manual stratified group split (keep all episodes from the same clip together)
    unique_clips = []
    seen = set()
    for cid, lbl in zip(groups, y):
        if cid not in seen:
            seen.add(cid)
            unique_clips.append((cid, 1 if np.any((groups == cid) & (y == 1)) else 0))

    pos_clips = [c for c, l in unique_clips if l == 1]
    neg_clips = [c for c, l in unique_clips if l == 0]
    n_folds = min(5, max(2, min(len(pos_clips), len(neg_clips))))

    params = {
        "objective": "binary",
        "metric": "binary_logloss",
        "learning_rate": 0.03,
        "num_leaves": 3,
        "min_data_in_leaf": 30,
        "lambda_l2": 15.0,
        "feature_fraction": 0.9,
        "is_unbalance": True,
        "verbose": -1,
    }
    num_boost_round = 200

    oof_probs = np.zeros(len(rows), dtype=float)
    for fold in range(n_folds):
        val_clips = set(pos_clips[fold::n_folds] + neg_clips[fold::n_folds])
        val_mask = np.array([g in val_clips for g in groups])
        tr_mask = ~val_mask
        if tr_mask.sum() == 0 or val_mask.sum() == 0:
            continue
        dtrain = lgb.Dataset(X[tr_mask], label=y[tr_mask], feature_name=FEATURE_NAMES)
        booster = lgb.train(params, dtrain, num_boost_round=num_boost_round)
        oof_probs[val_mask] = booster.predict(X[val_mask])

    preds = (oof_probs >= 0.5).astype(int)
    tp = int(np.sum((preds == 1) & (y == 1)))
    fp = int(np.sum((preds == 1) & (y == 0)))
    fn = int(np.sum((preds == 0) & (y == 1)))
    tn = int(np.sum((preds == 0) & (y == 0)))
    precision = tp / (tp + fp) if (tp + fp) else 0.0
    recall = tp / (tp + fn) if (tp + fn) else 0.0
    f1 = (2 * precision * recall / (precision + recall)) if (precision + recall) else 0.0

    # Clip-level aggregation using TRUE clip labels from manifest (never silently relabel positives!)
    true_clip_labels: Dict[str, int] = {}
    for r in rows:
        cid = r["clip_id"]
        if cid not in true_clip_labels:
            true_clip_labels[cid] = int(r.get("clip_label", r["label"]))
    clip_y: List[int] = []
    clip_prob: List[float] = []
    for cid, _lbl in unique_clips:
        mask = groups == cid
        clip_y.append(true_clip_labels[cid])
        clip_prob.append(float(np.max(oof_probs[mask])))
    clip_y_arr = np.array(clip_y, dtype=int)
    clip_p_arr = np.array(clip_prob, dtype=float)
    clip_pred = (clip_p_arr >= 0.5).astype(int)
    c_tp = int(np.sum((clip_pred == 1) & (clip_y_arr == 1)))
    c_fp = int(np.sum((clip_pred == 1) & (clip_y_arr == 0)))
    c_fn = int(np.sum((clip_pred == 0) & (clip_y_arr == 1)))
    c_tn = int(np.sum((clip_pred == 0) & (clip_y_arr == 0)))
    c_prec = c_tp / (c_tp + c_fp) if (c_tp + c_fp) else 0.0
    c_rec = c_tp / (c_tp + c_fn) if (c_tp + c_fn) else 0.0
    c_f1 = (2 * c_prec * c_rec / (c_prec + c_rec)) if (c_prec + c_rec) else 0.0

    # Simple rank-based ROC-AUC (no sklearn dependency required)
    pos_scores = clip_p_arr[clip_y_arr == 1]
    neg_scores = clip_p_arr[clip_y_arr == 0]
    if len(pos_scores) > 0 and len(neg_scores) > 0:
        wins = 0.0
        for ps in pos_scores:
            wins += float(np.sum(ps > neg_scores)) + 0.5 * float(np.sum(ps == neg_scores))
        clip_auc = wins / (len(pos_scores) * len(neg_scores))
    else:
        clip_auc = 0.0

    # Fit final model on all rows
    full_train = lgb.Dataset(X, label=y, feature_name=FEATURE_NAMES)
    final_booster = lgb.train(params, full_train, num_boost_round=num_boost_round)
    model_path.parent.mkdir(parents=True, exist_ok=True)
    final_booster.save_model(str(model_path))

    importances = dict(
        sorted(
            zip(FEATURE_NAMES, [int(v) for v in final_booster.feature_importance()]),
            key=lambda kv: kv[1],
            reverse=True,
        )
    )
    return {
        "total_episodes": len(rows),
        "positive_episodes": int(y.sum()),
        "negative_episodes": int((y == 0).sum()),
        "positive_clips": len(pos_clips),
        "negative_clips": len(neg_clips),
        "cv_folds": n_folds,
        "episode_oof": {
            "tp": tp,
            "fp": fp,
            "fn": fn,
            "tn": tn,
            "precision": round(precision, 4),
            "recall": round(recall, 4),
            "f1": round(f1, 4),
        },
        "clip_oof": {
            "tp": c_tp,
            "fp": c_fp,
            "fn": c_fn,
            "tn": c_tn,
            "precision": round(c_prec, 4),
            "recall": round(c_rec, 4),
            "f1": round(c_f1, 4),
            "roc_auc": round(clip_auc, 4),
        },
        "model_path": str(model_path),
        "feature_importance": importances,
    }


def main() -> int:
    parser = argparse.ArgumentParser(description="Batch Nexar -> YOLO11n -> LightGBM pipeline")
    parser.add_argument("--batch-size", type=int, default=20, help="Clips per class per batch")
    parser.add_argument("--offset", type=int, default=0, help="Start offset inside metadata")
    parser.add_argument("--model-weights", default=str(ROOT / "yolo11n.pt"))
    parser.add_argument("--data-dir", default=str(ROOT / "data" / "nexar"))
    parser.add_argument("--output-csv", default=str(ROOT / "outputs" / "nexar_trajectory_dataset.csv"))
    parser.add_argument("--model-out", default=str(ROOT / DEFAULT_MODEL_PATH))
    args = parser.parse_args()

    import torch
    from ultralytics import YOLO

    t0 = time.time()
    data_dir = Path(args.data_dir)
    meta_dir = ROOT / "data" / "nexar_meta"
    videos_dir = data_dir / "videos"
    traj_dir = data_dir / "trajectories"
    traj_dir.mkdir(parents=True, exist_ok=True)

    pos_meta, neg_meta = _ensure_metadata(meta_dir)
    pos_batch = pos_meta[args.offset : args.offset + args.batch_size]
    neg_batch = neg_meta[args.offset : args.offset + args.batch_size]
    print(f"Batch offset={args.offset}, size={args.batch_size}/class -> {len(pos_batch)} pos + {len(neg_batch)} neg")

    device = "0" if torch.cuda.is_available() else "cpu"
    print(f"Loading YOLO11n on device={device}...")
    yolo = YOLO(args.model_weights)

    manifest: List[Dict[str, Any]] = []
    for label, split, batch in [(1, "positive", pos_batch), (0, "negative", neg_batch)]:
        for idx, meta in enumerate(batch, 1):
            fname = meta["file_name"]
            rel = f"train/{split}/{fname}"
            clip_id = f"{split}_{Path(fname).stem}"
            traj_file = traj_dir / f"{clip_id}.jsonl"

            try:
                event_t = float(meta["time_of_event"]) if label == 1 else 20.0
            except (TypeError, ValueError):
                continue

            if not traj_file.is_file():
                try:
                    vid_path = _download_clip(rel, videos_dir)
                except Exception as exc:
                    print(f"  [SKIP] download failed {rel}: {exc}")
                    continue
                start_s = max(0.0, event_t - 3.5)
                end_s = event_t + 2.5
                records = _extract_window_trajectories(vid_path, yolo, start_s, end_s, device=device)
                traj_file.write_text(
                    "\n".join(json.dumps(r) for r in records) + ("\n" if records else ""),
                    encoding="utf-8",
                )
                print(f"  [{split} {idx}/{len(batch)}] {fname}: {len(records)} detections cached")
            else:
                print(f"  [{split} {idx}/{len(batch)}] {fname}: cached")

            manifest.append(
                {
                    "clip_id": clip_id,
                    "label": label,
                    "event_t": event_t if label == 1 else None,
                    "traj_file": str(traj_file),
                }
            )

    # Save/merge manifest so future batches accumulate automatically
    manifest_path = data_dir / "manifest.json"
    existing: Dict[str, Dict[str, Any]] = {}
    if manifest_path.is_file():
        for item in json.loads(manifest_path.read_text(encoding="utf-8")):
            existing[item["clip_id"]] = item
    for item in manifest:
        existing[item["clip_id"]] = item
    all_manifest = list(existing.values())
    manifest_path.write_text(json.dumps(all_manifest, indent=2), encoding="utf-8")

    # Build full dataset from all cached trajectories in manifest
    all_rows: List[Dict[str, Any]] = []
    for item in all_manifest:
        tp = Path(item["traj_file"])
        if not tp.is_file():
            continue
        text = tp.read_text(encoding="utf-8").strip()
        if not text:
            continue
        records = [json.loads(line) for line in text.splitlines() if line.strip()]
        episodes = _extract_episodes_from_records(records)
        event_t = item.get("event_t")
        clip_label = int(item["label"])
        # Weak-supervision labeling: in a positive clip window, only pick the single
        # strongest collision-candidate episode (highest IoU, closest distance, highest closing speed)
        # instead of labeling every passing bystander vehicle pair as a crash.
        extracted_eps = []
        for idx_ep, ev in enumerate(episodes):
            ts = float(ev.get("evidence_timestamp_seconds") or ev.get("timestamp_seconds") or 0.0)
            extracted = extract_event_features(ev)
            extracted_eps.append((idx_ep, ev, ts, extracted))

        best_pos_idx: Optional[int] = None
        if clip_label == 1 and event_t is not None:
            in_window = [
                (idx_ep, extracted["features"])
                for idx_ep, _ev, ts, extracted in extracted_eps
                if (event_t - 1.0 <= ts <= event_t + 1.5)
            ]
            if in_window:
                best_pos_idx = max(
                    in_window,
                    key=lambda pair: (
                        float(pair[1]["peak_bbox_iou"]),
                        -float(pair[1]["minimum_normalized_distance"]),
                        float(pair[1]["peak_closing_speed_norm_1280px_s"]),
                    ),
                )[0]

        for idx_ep, ev, ts, extracted in extracted_eps:
            ep_label = 1 if (best_pos_idx is not None and idx_ep == best_pos_idx) else 0
            row: Dict[str, Any] = {
                "clip_id": item["clip_id"],
                "clip_label": clip_label,
                "event_id": ev.get("event_id", ""),
                "timestamp_seconds": round(ts, 3),
                "label": ep_label,
            }
            row.update(extracted["features"])
            all_rows.append(row)

    out_csv = Path(args.output_csv)
    out_csv.parent.mkdir(parents=True, exist_ok=True)
    fieldnames = ["clip_id", "clip_label", "event_id", "timestamp_seconds"] + FEATURE_NAMES + ["label"]
    with out_csv.open("w", encoding="utf-8", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=fieldnames)
        writer.writeheader()
        writer.writerows(all_rows)

    print(f"\nExported {len(all_rows)} episodes from {len(all_manifest)} clips -> {out_csv}")
    metrics = _train_and_evaluate(all_rows, Path(args.model_out))
    metrics["elapsed_seconds"] = round(time.time() - t0, 1)
    print(json.dumps(metrics, indent=2))
    (ROOT / "outputs" / "nexar_lgbm_metrics.json").write_text(json.dumps(metrics, indent=2), encoding="utf-8")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
