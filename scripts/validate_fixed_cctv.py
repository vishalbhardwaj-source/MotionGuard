"""
Cross-domain sliding-window validation on MotionGuard's local fixed-CCTV & demo videos.

Evaluates:
  1. Visual Late-Fusion Ensemble (ConvNeXt-Tiny + DINOv2, trained strictly on 800 Nexar dashcam clips)
  2. Tabular LightGBM (models/collision_lgbm.txt) on cached benchmark trajectories
  3. Deterministic Physics Gate (is_emergency_dispatch_eligible) on cached benchmark trajectories

Slides a 3.0s window (13 frames every 0.25s) in 1.0s strides — matching real deployment
where event times are unknown.

Usage:
    python scripts/validate_fixed_cctv.py
"""

import json
import sys
from pathlib import Path
from typing import Any, Dict, List

import cv2
import numpy as np
import torch
from sklearn.linear_model import LogisticRegression
from sklearn.pipeline import make_pipeline
from sklearn.preprocessing import StandardScaler

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from src.event_aggregation import aggregate_interaction_events
from src.interaction_analysis import analyze_interactions
from src.ml_classifier import predict_collision_probability
from src.risk_engine import is_emergency_dispatch_eligible
from src.trajectory_analysis import analyze_trajectories

OFFSETS_S = [-1.5, -1.25, -1.0, -0.75, -0.5, -0.25, 0.0, 0.25, 0.5, 0.75, 1.0, 1.25, 1.5]
OUT_PATH = ROOT / "outputs" / "fixed_cctv_validation.json"

VIDEO_SPECS = [
    ("normal.mp4", "normal_trajectories.jsonl", "SAFE_HIGHWAY_CCTV"),
    ("crash_demo.mp4", "crash_trajectories.jsonl", "COLLISION_5.20_6.50S"),
    ("CCTV1.mp4", "cctv1_trajectories.jsonl", "UNLABELED_FIXED_CCTV"),
    ("CCTV2.mp4", "cctv2_trajectories.jsonl", "UNLABELED_FIXED_CCTV"),
]


def _seq_features(embs: np.ndarray) -> np.ndarray:
    vel = np.linalg.norm(np.diff(embs, n=1, axis=1), axis=2)
    acc = np.linalg.norm(np.diff(embs, n=2, axis=1), axis=2)
    ks = np.stack(
        [
            vel.max(axis=1),
            vel.mean(axis=1),
            vel.std(axis=1),
            vel.argmax(axis=1) / 11.0,
            acc.max(axis=1),
            acc.mean(axis=1),
            acc.std(axis=1),
            acc.argmax(axis=1) / 10.0,
        ],
        axis=1,
    )
    return np.concatenate(
        [
            embs.mean(axis=1),
            embs.max(axis=1),
            embs.std(axis=1),
            embs[:, -1, :] - embs[:, 0, :],
            embs[:, 6, :] - embs[:, 2, :],
            embs[:, 7, :] - embs[:, 5, :],
            ks,
        ],
        axis=1,
    )


def _fit_nexar_heads():
    c_d = np.load(str(ROOT / "outputs" / "nexar_convnext_13f_800.npz"), allow_pickle=True)
    d_d = np.load(str(ROOT / "outputs" / "nexar_dinov2_13f_800.npz"), allow_pickle=True)
    c_map = {cid: i for i, cid in enumerate(c_d["clip_ids"])}
    d_map = {cid: i for i, cid in enumerate(d_d["clip_ids"])}
    common = sorted(set(c_map) & set(d_map))
    ci = [c_map[k] for k in common]
    di = [d_map[k] for k in common]
    y = c_d["labels"][ci]

    Xc = _seq_features(c_d["embs"][ci])
    Xd = _seq_features(d_d["embs"][di])

    pipe_c = make_pipeline(StandardScaler(), LogisticRegression(C=0.001, max_iter=1000, random_state=42)).fit(Xc, y)
    pipe_d = make_pipeline(StandardScaler(), LogisticRegression(C=0.001, max_iter=1000, random_state=42)).fit(Xd, y)
    return pipe_c, pipe_d


def _read_window_frames(cap: cv2.VideoCapture, fps: float, total: int, center_s: float) -> List[np.ndarray]:
    frames: List[np.ndarray] = []
    for off in OFFSETS_S:
        idx = min(max(0, int((center_s + off) * fps)), max(0, total - 1))
        cap.set(cv2.CAP_PROP_POS_FRAMES, idx)
        ok, bgr = cap.read()
        if ok and bgr is not None:
            frames.append(cv2.cvtColor(bgr, cv2.COLOR_BGR2RGB))
    while frames and len(frames) < len(OFFSETS_S):
        frames.append(frames[-1])
    return frames[: len(OFFSETS_S)]


def main() -> int:
    import torchvision.models as models
    import torchvision.transforms as T

    device = torch.device("cuda" if torch.cuda.is_available() else "cpu")
    print(f"Fitting Nexar-only heads (800 clips) and loading frozen backbones on {device}...")
    pipe_c, pipe_d = _fit_nexar_heads()

    c_weights = models.ConvNeXt_Tiny_Weights.DEFAULT
    convnext = models.convnext_tiny(weights=c_weights)
    convnext.classifier[2] = torch.nn.Identity()
    convnext.eval().to(device)
    c_tf = c_weights.transforms()

    dinov2 = torch.hub.load("facebookresearch/dinov2", "dinov2_vits14")
    dinov2.eval().to(device)
    d_tf = T.Compose([
        T.ToPILImage(),
        T.Resize((224, 224)),
        T.ToTensor(),
        T.Normalize(mean=[0.485, 0.456, 0.406], std=[0.229, 0.224, 0.225]),
    ])

    report: Dict[str, Any] = {}

    for vid_name, traj_name, label_desc in VIDEO_SPECS:
        vid_path = ROOT / "data" / "videos" / vid_name
        traj_path = ROOT / "data" / "benchmarks" / traj_name

        # 1. Trajectory-based LightGBM + Deterministic Physics Gate
        traj_summary: Dict[str, Any] = {"episodes": 0, "lgbm_max_prob": 0.0, "physics_dispatches": 0}
        if traj_path.is_file():
            recs = [json.loads(l) for l in traj_path.read_text(encoding="utf-8").splitlines() if l.strip()]
            traj = analyze_trajectories(recs)
            inter = analyze_interactions(traj, proximity_threshold_px=220.0, min_closing_speed_px_s=5.0, min_consecutive_matches=2)
            eps = aggregate_interaction_events(inter)
            probs = [predict_collision_probability(e)["collision_probability"] for e in eps]
            disp = [e for e in eps if is_emergency_dispatch_eligible(e)]
            traj_summary = {
                "episodes": len(eps),
                "lgbm_max_prob": round(max(probs), 4) if probs else 0.0,
                "lgbm_ge_0.5": sum(1 for p in probs if p >= 0.5),
                "physics_dispatches": len(disp),
                "physics_dispatch_times_s": [round(float(e.get("evidence_timestamp_seconds", 0)), 2) for e in disp],
            }

        # 2. Visual sliding-window scoring (stride 1.0s)
        cap = cv2.VideoCapture(str(vid_path))
        fps = cap.get(cv2.CAP_PROP_FPS) or 30.0
        total = int(cap.get(cv2.CAP_PROP_FRAME_COUNT) or 0)
        duration = total / fps if fps > 0 else 0.0
        centers = np.arange(1.5, max(1.6, duration - 1.49), 1.0).tolist()
        if not centers:
            centers = [duration / 2.0]

        windows = []
        with torch.no_grad():
            for cs in centers:
                frames = _read_window_frames(cap, fps, total, float(cs))
                if not frames:
                    continue
                cb = torch.stack([c_tf(torch.from_numpy(fr).permute(2, 0, 1)) for fr in frames]).to(device)
                db = torch.stack([d_tf(fr) for fr in frames]).to(device)
                ce = convnext(cb).cpu().numpy()[None, :, :]
                de = dinov2(db).cpu().numpy()[None, :, :]
                pc = float(pipe_c.predict_proba(_seq_features(ce))[0, 1])
                pd = float(pipe_d.predict_proba(_seq_features(de))[0, 1])
                pe = 0.5 * pc + 0.5 * pd
                windows.append({
                    "center_s": round(float(cs), 2),
                    "convnext": round(pc, 4),
                    "dinov2": round(pd, 4),
                    "ensemble": round(pe, 4),
                })
        cap.release()

        n_flagged_05 = sum(1 for w in windows if w["ensemble"] >= 0.5)
        n_consec_2 = sum(
            1 for i in range(1, len(windows))
            if windows[i]["ensemble"] >= 0.5 and windows[i - 1]["ensemble"] >= 0.5
        )
        max_ens = max((w["ensemble"] for w in windows), default=0.0)
        fa_hr = (n_flagged_05 / max(1e-6, duration)) * 3600.0 if label_desc == "SAFE_HIGHWAY_CCTV" else None

        report[vid_name] = {
            "label": label_desc,
            "duration_s": round(duration, 2),
            "trajectory": traj_summary,
            "visual_windows_count": len(windows),
            "visual_max_prob": round(max_ens, 4),
            "visual_flagged_at_0.5": n_flagged_05,
            "visual_consec_2_at_0.5": n_consec_2,
            "naive_fa_per_hour": round(fa_hr, 1) if fa_hr is not None else None,
            "windows": windows,
        }

        print(f"\n=== {vid_name} ({label_desc}, {duration:.2f}s) ===")
        print(f"  Physics Gate: dispatches={traj_summary['physics_dispatches']} times={traj_summary.get('physics_dispatch_times_s', [])}")
        print(f"  LightGBM:     max_prob={traj_summary['lgbm_max_prob']:.4f}  flagged>=0.5: {traj_summary.get('lgbm_ge_0.5', 0)}/{traj_summary['episodes']} eps")
        print(f"  Nexar Visual: max_prob={max_ens:.4f}  flagged>=0.5: {n_flagged_05}/{len(windows)} win  consec_2: {n_consec_2}")
        for w in windows:
            flag = " <-- FLAG" if w["ensemble"] >= 0.5 else ""
            print(f"    t={w['center_s']:5.2f}s  C={w['convnext']:.3f}  D={w['dinov2']:.3f}  Ens={w['ensemble']:.3f}{flag}")

    OUT_PATH.write_text(json.dumps(report, indent=2), encoding="utf-8")
    print(f"\nSaved full fixed-CCTV validation report -> {OUT_PATH}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
