"""
Production-config fixed-CCTV validation script for MotionGuard.

Applies:
  - #6 Exact `config.yaml` kinematic thresholds (loaded via src.config)
  - #2 Dense 0.5s visual scoring across entire video duration + k-of-n persistence
  - #4 Temporal embedding delta magnitude `||e(t) - e(t-1.0s)||` per window
  - #5 Clean fused policy via `assess_fused_dispatch_and_rank` (Physics Gate AND visual persistence)

Trains visual heads strictly on `sherlockab` official train/val splits and evaluates
zero-shot on UNSEEN `pavitemple` (45 .mov CCTV clips) + local MotionGuard fixtures.
Does NOT tune thresholds on `pavitemple` or `normal.mp4`.

Usage:
    python scripts/validate_fixed_cctv_prod.py
"""

import json
import sys
from pathlib import Path
from typing import Any, Dict, List, Tuple

import cv2
import numpy as np
import torch
from sklearn.linear_model import LogisticRegression
from sklearn.metrics import accuracy_score, confusion_matrix, f1_score, precision_score, recall_score, roc_auc_score
from sklearn.pipeline import make_pipeline
from sklearn.preprocessing import StandardScaler

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from src.config import load_config
from src.event_aggregation import aggregate_interaction_events
from src.interaction_analysis import analyze_interactions
from src.risk_engine import (
    assess_fused_dispatch_and_rank,
    evaluate_temporal_persistence,
    is_emergency_dispatch_eligible,
)
from src.trajectory_analysis import analyze_trajectories

OUT_PATH = ROOT / "outputs" / "fixed_cctv_prod_validation.json"
STRIDE_S = 0.5


def _load_image_split(split: str) -> Tuple[List[Path], np.ndarray]:
    base = ROOT / "data" / "cctv_dataset" / "extracted" / "data" / split
    paths, labels = [], []
    for cls_name, lbl in [("Accident", 1), ("Non Accident", 0)]:
        d = base / cls_name
        if not d.is_dir():
            continue
        for p in sorted(d.iterdir()):
            if p.is_file() and not p.name.startswith("._") and p.suffix.lower() in (".jpg", ".jpeg", ".png"):
                paths.append(p)
                labels.append(lbl)
    return paths, np.array(labels, dtype=int)


def _extract_images(paths: List[Path], convnext, c_tf, dinov2, d_tf, device, bs: int = 32):
    c_list, d_list = [], []
    with torch.no_grad():
        for i in range(0, len(paths), bs):
            cb, db = [], []
            for p in paths[i : i + bs]:
                bgr = cv2.imread(str(p))
                rgb = np.zeros((224, 224, 3), dtype=np.uint8) if bgr is None else cv2.cvtColor(bgr, cv2.COLOR_BGR2RGB)
                cb.append(c_tf(torch.from_numpy(rgb).permute(2, 0, 1)))
                db.append(d_tf(rgb))
            c_list.append(convnext(torch.stack(cb).to(device)).cpu().numpy())
            d_list.append(dinov2(torch.stack(db).to(device)).cpu().numpy())
    return np.concatenate(c_list, axis=0), np.concatenate(d_list, axis=0)


def _score_dense_video(
    vid_path: Path,
    convnext,
    c_tf,
    dinov2,
    d_tf,
    pipe_c,
    pipe_d,
    device,
    stride_s: float = STRIDE_S,
) -> Dict[str, Any]:
    cap = cv2.VideoCapture(str(vid_path))
    if not cap.isOpened():
        return {"ok": False}
    try:
        fps = cap.get(cv2.CAP_PROP_FPS) or 30.0
        total = int(cap.get(cv2.CAP_PROP_FRAME_COUNT) or 0)
        dur = total / fps if fps > 0 else 0.0
        if total <= 0:
            return {"ok": False}

        times = np.arange(0.0, max(0.01, dur), stride_s).tolist()
        if not times:
            times = [0.0]

        cb, db, valid_t = [], [], []
        for t in times:
            idx = min(max(0, int(t * fps)), total - 1)
            cap.set(cv2.CAP_PROP_POS_FRAMES, idx)
            ok, bgr = cap.read()
            if not ok or bgr is None:
                continue
            rgb = cv2.cvtColor(bgr, cv2.COLOR_BGR2RGB)
            cb.append(c_tf(torch.from_numpy(rgb).permute(2, 0, 1)))
            db.append(d_tf(rgb))
            valid_t.append(round(float(t), 2))
        if not cb:
            return {"ok": False}

        with torch.no_grad():
            ce = np.concatenate(
                [convnext(torch.stack(cb[i : i + 32]).to(device)).cpu().numpy() for i in range(0, len(cb), 32)],
                axis=0,
            )
            de = np.concatenate(
                [dinov2(torch.stack(db[i : i + 32]).to(device)).cpu().numpy() for i in range(0, len(db), 32)],
                axis=0,
            )

        pc = pipe_c.predict_proba(ce)[:, 1]
        pd = pipe_d.predict_proba(de)[:, 1]
        pe = 0.5 * pc + 0.5 * pd

        # Motion delta over 1.0s (= 2 steps at 0.5s stride) using L2-normalized embeddings
        ce_n = ce / np.clip(np.linalg.norm(ce, axis=1, keepdims=True), 1e-6, None)
        step = max(1, int(round(1.0 / stride_s)))
        deltas = [0.0] * len(ce_n)
        for i in range(step, len(ce_n)):
            deltas[i] = float(np.linalg.norm(ce_n[i] - ce_n[i - step]))

        scores = [float(x) for x in pe]
        p_2of3 = evaluate_temporal_persistence(scores, threshold=0.5, min_k=2, window_n=3)
        p_3of4 = evaluate_temporal_persistence(scores, threshold=0.5, min_k=3, window_n=4)
        peak_i = int(np.argmax(pe))

        return {
            "ok": True,
            "duration_s": round(dur, 2),
            "frames_scored": len(pe),
            "scores": [round(s, 4) for s in scores],
            "times_s": valid_t,
            "motion_delta_1s": [round(d, 4) for d in deltas],
            "max_prob": round(float(pe.max()), 4),
            "mean_prob": round(float(pe.mean()), 4),
            "max_avg3": p_2of3["max_moving_avg"],
            "peak_time_s": valid_t[peak_i],
            "peak_motion_delta_1s": round(float(max(deltas)), 4),
            "persistent_2of3": p_2of3["persistent"],
            "persistent_3of4": p_3of4["persistent"],
        }
    finally:
        cap.release()


def _summarize_bin(y: np.ndarray, probs: np.ndarray, preds: np.ndarray) -> Dict[str, Any]:
    tn, fp, fn, tp = confusion_matrix(y, preds, labels=[0, 1]).ravel()
    return {
        "accuracy": round(float(accuracy_score(y, preds)), 4),
        "roc_auc": round(float(roc_auc_score(y, probs)), 4),
        "f1": round(float(f1_score(y, preds, zero_division=0)), 4),
        "precision": round(float(precision_score(y, preds, zero_division=0)), 4),
        "recall": round(float(recall_score(y, preds, zero_division=0)), 4),
        "tp": int(tp),
        "tn": int(tn),
        "fp": int(fp),
        "fn": int(fn),
    }


def _run_prod_physics(traj_path: Path, kin_cfg: Dict[str, Any]) -> Dict[str, Any]:
    if not traj_path.is_file():
        return {"episodes": 0, "dispatches": 0, "times_s": []}
    recs = [json.loads(l) for l in traj_path.read_text(encoding="utf-8").splitlines() if l.strip()]
    traj = analyze_trajectories(
        recs,
        max_gap_seconds=float(kin_cfg.get("max_gap_seconds", 0.2)),
    )
    inter = analyze_interactions(
        traj,
        proximity_threshold_px=float(kin_cfg.get("proximity_threshold_px", 80.0)),
        min_closing_speed_px_s=float(kin_cfg.get("min_closing_speed_px_s", 5.0)),
        max_gap_seconds=float(kin_cfg.get("max_gap_seconds", 0.2)),
        min_consecutive_matches=int(kin_cfg.get("min_consecutive_matches", 3)),
        max_ttc_seconds=kin_cfg.get("max_ttc_seconds"),
        max_normalized_distance=kin_cfg.get("max_normalized_distance"),
        min_iou_contact=kin_cfg.get("min_iou_contact"),
        deceleration_post_impact_threshold=kin_cfg.get("deceleration_post_impact_threshold"),
    )
    eps = aggregate_interaction_events(inter)
    dispatches = [e for e in eps if is_emergency_dispatch_eligible(e)]
    return {
        "episodes": len(eps),
        "dispatches": len(dispatches),
        "times_s": [round(float(e.get("evidence_timestamp_seconds", 0.0)), 2) for e in dispatches],
        "events": eps,
    }


def main() -> int:
    import torchvision.models as models
    import torchvision.transforms as T

    cfg = load_config()
    kin_cfg = cfg.get("kinematics", {})
    print("Using production config.yaml kinematics:", json.dumps(kin_cfg))

    device = torch.device("cuda" if torch.cuda.is_available() else "cpu")
    cw = models.ConvNeXt_Tiny_Weights.DEFAULT
    convnext = models.convnext_tiny(weights=cw)
    convnext.classifier[2] = torch.nn.Identity()
    convnext.eval().to(device)
    c_tf = cw.transforms()

    dinov2 = torch.hub.load("facebookresearch/dinov2", "dinov2_vits14")
    dinov2.eval().to(device)
    d_tf = T.Compose([
        T.ToPILImage(),
        T.Resize((224, 224)),
        T.ToTensor(),
        T.Normalize(mean=[0.485, 0.456, 0.406], std=[0.229, 0.224, 0.225]),
    ])

    # Fit strictly on sherlockab train/val splits
    tr_p, y_tr = _load_image_split("train")
    va_p, y_va = _load_image_split("val")
    Xc_tr, Xd_tr = _extract_images(tr_p, convnext, c_tf, dinov2, d_tf, device)
    Xc_va, Xd_va = _extract_images(va_p, convnext, c_tf, dinov2, d_tf, device)

    def fit_best(Xtr, ytr, Xva, yva):
        best_c, best_auc = 0.01, -1.0
        for c in [0.001, 0.005, 0.01, 0.05, 0.1, 0.5]:
            p = make_pipeline(StandardScaler(), LogisticRegression(C=c, max_iter=1000, random_state=42)).fit(Xtr, ytr)
            a = float(roc_auc_score(yva, p.predict_proba(Xva)[:, 1]))
            if a > best_auc:
                best_auc, best_c = a, c
        return best_c, make_pipeline(StandardScaler(), LogisticRegression(C=best_c, max_iter=1000, random_state=42)).fit(Xtr, ytr)

    _, pipe_c = fit_best(Xc_tr, y_tr, Xc_va, y_va)
    _, pipe_d = fit_best(Xd_tr, y_tr, Xd_va, y_va)

    # 1. Local fixtures with EXACT production config.yaml physics + dense 0.5s visual + fused gate
    local_report: Dict[str, Any] = {}
    print("\n=== Local Fixtures (Production config.yaml + Dense 0.5s Visual + k-of-n) ===")
    for vid, traj in [
        ("normal.mp4", "normal_trajectories.jsonl"),
        ("crash_demo.mp4", "crash_trajectories.jsonl"),
        ("CCTV1.mp4", "cctv1_trajectories.jsonl"),
        ("CCTV2.mp4", "cctv2_trajectories.jsonl"),
    ]:
        phys = _run_prod_physics(ROOT / "data" / "benchmarks" / traj, kin_cfg)
        vis = _score_dense_video(ROOT / "data" / "videos" / vid, convnext, c_tf, dinov2, d_tf, pipe_c, pipe_d, device)
        fused_dispatches = sum(
            1
            for e in phys["events"]
            if assess_fused_dispatch_and_rank(e, visual_scores=vis.get("scores"), visual_threshold=0.5, min_k=2, window_n=3)["dispatch_eligible"]
        )
        local_report[vid] = {
            "physics_episodes": phys["episodes"],
            "physics_dispatches": phys["dispatches"],
            "physics_times_s": phys["times_s"],
            "visual_frames": vis.get("frames_scored"),
            "visual_max": vis.get("max_prob"),
            "visual_mean": vis.get("mean_prob"),
            "visual_max_avg3": vis.get("max_avg3"),
            "peak_time_s": vis.get("peak_time_s"),
            "peak_motion_delta_1s": vis.get("peak_motion_delta_1s"),
            "persistent_2of3": vis.get("persistent_2of3"),
            "persistent_3of4": vis.get("persistent_3of4"),
            "fused_dispatches_2of3": fused_dispatches,
        }
        print(
            f"  {vid:<15} phys={phys['dispatches']} {phys['times_s']} | "
            f"vis_max={vis.get('max_prob'):.3f} avg3={vis.get('max_avg3'):.3f} delta1s={vis.get('peak_motion_delta_1s'):.3f} "
            f"2of3={vis.get('persistent_2of3')} 3of4={vis.get('persistent_3of4')} | fused={fused_dispatches}"
        )

    # 2. UNSEEN pavitemple dense 0.5s scoring (compare peak vs 2-of-3 vs 3-of-4 vs moving_avg_3)
    vdir = ROOT / "data" / "cctv_videos" / "extracted" / "Accident-Videos" / "videos"
    vy, p_max, p_avg3, pred_max, pred_2of3, pred_3of4 = [], [], [], [], [], []
    for cls_dir in sorted(vdir.iterdir()):
        if not cls_dir.is_dir() or cls_dir.name.startswith("._"):
            continue
        lbl = 0 if cls_dir.name == "TrafficVideo" else 1
        for vf in sorted(cls_dir.iterdir()):
            if vf.is_file() and not vf.name.startswith("._") and vf.suffix.lower() in (".mov", ".mp4", ".avi"):
                vis = _score_dense_video(vf, convnext, c_tf, dinov2, d_tf, pipe_c, pipe_d, device)
                if not vis.get("ok"):
                    continue
                vy.append(lbl)
                p_max.append(vis["max_prob"])
                p_avg3.append(vis["max_avg3"])
                pred_max.append(1 if vis["max_prob"] >= 0.5 else 0)
                pred_2of3.append(1 if vis["persistent_2of3"] else 0)
                pred_3of4.append(1 if vis["persistent_3of4"] else 0)

    vy_a = np.array(vy)
    pav_report = {
        "n_videos": int(len(vy_a)),
        "peak_frame": _summarize_bin(vy_a, np.array(p_max), np.array(pred_max)),
        "persist_2of3": _summarize_bin(vy_a, np.array(p_avg3), np.array(pred_2of3)),
        "persist_3of4": _summarize_bin(vy_a, np.array(p_avg3), np.array(pred_3of4)),
    }
    print(f"\n=== UNSEEN pavitemple Dense 0.5s (45 CCTV videos: no tuning!) ===")
    for k, v in pav_report.items():
        if isinstance(v, dict):
            print(f"  {k:<14} Acc={v['accuracy']*100:5.2f}%  AUC={v['roc_auc']:.4f}  F1={v['f1']:.4f}  (TP={v['tp']} TN={v['tn']} FP={v['fp']} FN={v['fn']})")

    OUT_PATH.write_text(
        json.dumps({"config_kinematics": kin_cfg, "local_fixtures": local_report, "pavitemple_dense_0.5s": pav_report}, indent=2),
        encoding="utf-8",
    )
    print(f"\nSaved -> {OUT_PATH}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
