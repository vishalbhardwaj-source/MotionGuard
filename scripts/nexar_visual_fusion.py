"""
Laptop-friendly visual + kinematic fusion experiment on the 400 cached Nexar clips.

Uses a FROZEN pretrained ResNet-18 (zero CNN fine-tuning, minimal VRAM) to extract
5-frame embeddings centered on each clip's annotated event window:
    [t-1.0s, t-0.5s, t, t+0.5s, t+1.0s]

Compares 5-fold stratified clip-grouped OOF ROC-AUC and F1 across:
    1. Tabular kinematics only (LightGBM, 11 MotionGuard features)
    2. Visual embeddings only (regularized LogisticRegression on ResNet-18 delta/mean)
    3. Fused (Visual + Tabular probability blend)

Embeddings are cached to outputs/nexar_visual_embeddings.npz so re-tuning is instant.

Usage:
    python scripts/nexar_visual_fusion.py
"""

import csv
import json
import sys
import time
from pathlib import Path
from typing import Any, Dict, List, Tuple

import cv2
import numpy as np

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from src.ml_classifier import FEATURE_NAMES

OFFSETS_S = [-1.0, -0.5, 0.0, 0.5, 1.0]
CACHE_PATH = ROOT / "outputs" / "nexar_visual_embeddings.npz"
METRICS_PATH = ROOT / "outputs" / "nexar_visual_fusion_metrics.json"


def _resolve_video_path(clip_id: str) -> Path:
    split, num = clip_id.split("_", 1)
    return ROOT / "data" / "nexar" / "videos" / "train" / split / f"{num}.mp4"


def _read_frames(video_path: Path, center_s: float) -> List[np.ndarray]:
    cap = cv2.VideoCapture(str(video_path))
    if not cap.isOpened():
        return []
    try:
        fps = cap.get(cv2.CAP_PROP_FPS) or 30.0
        total_frames = int(cap.get(cv2.CAP_PROP_FRAME_COUNT) or 0)
        frames: List[np.ndarray] = []
        for off in OFFSETS_S:
            t = max(0.0, center_s + off)
            idx = int(t * fps)
            if total_frames > 0:
                idx = min(max(0, idx), total_frames - 1)
            cap.set(cv2.CAP_PROP_POS_FRAMES, idx)
            ok, bgr = cap.read()
            if not ok or bgr is None:
                continue
            rgb = cv2.cvtColor(bgr, cv2.COLOR_BGR2RGB)
            frames.append(rgb)
        return frames
    finally:
        cap.release()


def _extract_or_load_embeddings(manifest: List[Dict[str, Any]]) -> Tuple[np.ndarray, np.ndarray, np.ndarray]:
    if CACHE_PATH.is_file():
        data = np.load(str(CACHE_PATH), allow_pickle=True)
        clip_ids = data["clip_ids"]
        labels = data["labels"]
        embs = data["embs"]  # (N, 5, 512)
        if len(clip_ids) == len(manifest):
            print(f"Loaded cached embeddings: {embs.shape} from {CACHE_PATH}")
            return clip_ids, labels, embs

    import torch
    import torchvision.models as models
    import torchvision.transforms as T

    device = torch.device("cuda" if torch.cuda.is_available() else "cpu")
    print(f"Extracting frozen ResNet-18 embeddings on device={device} for {len(manifest)} clips...")
    weights = models.ResNet18_Weights.DEFAULT
    backbone = models.resnet18(weights=weights)
    backbone.fc = torch.nn.Identity()
    backbone.eval().to(device)

    transform = T.Compose([
        T.ToPILImage(),
        T.Resize((224, 224)),
        T.ToTensor(),
        T.Normalize(mean=[0.485, 0.456, 0.406], std=[0.229, 0.224, 0.225]),
    ])

    clip_ids_list: List[str] = []
    labels_list: List[int] = []
    embs_list: List[np.ndarray] = []

    t0 = time.time()
    with torch.no_grad():
        for i, item in enumerate(manifest, 1):
            cid = item["clip_id"]
            lbl = int(item["label"])
            center_s = float(item["event_t"]) if (lbl == 1 and item.get("event_t") is not None) else 20.0
            vid_path = _resolve_video_path(cid)
            if not vid_path.is_file():
                continue
            frames = _read_frames(vid_path, center_s)
            if len(frames) < 3:
                continue
            # Pad if fewer than 5 frames
            while len(frames) < len(OFFSETS_S):
                frames.append(frames[-1])
            batch = torch.stack([transform(fr) for fr in frames[: len(OFFSETS_S)]]).to(device)
            feats = backbone(batch).cpu().numpy().astype(np.float32)  # (5, 512)
            clip_ids_list.append(cid)
            labels_list.append(lbl)
            embs_list.append(feats)
            if i % 50 == 0 or i == len(manifest):
                print(f"  [{i}/{len(manifest)}] extracted ({len(clip_ids_list)} valid, {time.time() - t0:.1f}s)")

    clip_ids = np.array(clip_ids_list)
    labels = np.array(labels_list, dtype=int)
    embs = np.stack(embs_list, axis=0)
    CACHE_PATH.parent.mkdir(parents=True, exist_ok=True)
    np.savez_compressed(str(CACHE_PATH), clip_ids=clip_ids, labels=labels, embs=embs)
    print(f"Saved embeddings cache {embs.shape} -> {CACHE_PATH}")
    return clip_ids, labels, embs


def _build_visual_features(embs: np.ndarray) -> np.ndarray:
    """Build temporal visual descriptors from (N, 5, 512) frame embeddings."""
    mean_emb = embs.mean(axis=1)  # (N, 512)
    delta_emb = embs[:, -1, :] - embs[:, 0, :]  # (N, 512): end minus start
    peak_delta = embs[:, 2, :] - embs[:, 0, :]  # (N, 512): event minus before
    # Frame-to-frame L2 disruption magnitudes (camera jolt / collision visual shock)
    diffs = np.linalg.norm(np.diff(embs, axis=1), axis=2)  # (N, 4)
    diff_stats = np.stack(
        [diffs.max(axis=1), diffs.mean(axis=1), diffs.std(axis=1)],
        axis=1,
    )
    return np.concatenate([mean_emb, delta_emb, peak_delta, diff_stats], axis=1)


def _compute_metrics(y_true: np.ndarray, probs: np.ndarray, thr: float = 0.5) -> Dict[str, Any]:
    from sklearn.metrics import f1_score, precision_score, recall_score, roc_auc_score

    auc = float(roc_auc_score(y_true, probs))
    preds = (probs >= thr).astype(int)
    best_t, best_f1 = thr, float(f1_score(y_true, preds, zero_division=0))
    for t in np.linspace(0.2, 0.8, 61):
        f1_t = float(f1_score(y_true, (probs >= t).astype(int), zero_division=0))
        if f1_t > best_f1:
            best_t, best_f1 = float(t), f1_t
    return {
        "roc_auc": round(auc, 4),
        "f1_at_0.5": round(float(f1_score(y_true, preds, zero_division=0)), 4),
        "precision_at_0.5": round(float(precision_score(y_true, preds, zero_division=0)), 4),
        "recall_at_0.5": round(float(recall_score(y_true, preds, zero_division=0)), 4),
        "best_f1": round(best_f1, 4),
        "best_thr": round(best_t, 2),
    }


def _compute_tabular_clip_oof(
    clip_ids: np.ndarray,
    clip_y: np.ndarray,
    folds: np.ndarray,
) -> np.ndarray:
    import lightgbm as lgb

    csv_path = ROOT / "outputs" / "nexar_trajectory_dataset.csv"
    with csv_path.open("r", encoding="utf-8", newline="") as f:
        rows = list(csv.DictReader(f))

    X_ep = np.array([[float(r[n]) for n in FEATURE_NAMES] for r in rows], dtype=float)
    y_ep = np.array([int(r["label"]) for r in rows], dtype=int)
    g_ep = np.array([r["clip_id"] for r in rows])

    fold_map = {cid: int(f) for cid, f in zip(clip_ids, folds)}
    ep_folds = np.array([fold_map.get(c, -1) for c in g_ep])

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
    oof_ep = np.zeros(len(rows), dtype=float)
    for k in range(5):
        tr = (ep_folds != k) & (ep_folds >= 0)
        va = ep_folds == k
        if tr.sum() == 0 or va.sum() == 0:
            continue
        dtrain = lgb.Dataset(X_ep[tr], label=y_ep[tr], feature_name=FEATURE_NAMES)
        bst = lgb.train(params, dtrain, num_boost_round=200)
        oof_ep[va] = bst.predict(X_ep[va])

    clip_probs = np.full(len(clip_ids), 0.5, dtype=float)
    for i, cid in enumerate(clip_ids):
        mask = g_ep == cid
        if mask.any():
            clip_probs[i] = float(np.max(oof_ep[mask]))
    return clip_probs


def main() -> int:
    from sklearn.linear_model import LogisticRegression
    from sklearn.model_selection import StratifiedKFold
    from sklearn.pipeline import make_pipeline
    from sklearn.preprocessing import StandardScaler

    manifest = json.loads((ROOT / "data" / "nexar" / "manifest.json").read_text(encoding="utf-8"))
    clip_ids, y_clip, embs = _extract_or_load_embeddings(manifest)
    X_vis = _build_visual_features(embs)

    print(f"\nRunning 5-fold stratified CV on {len(clip_ids)} clips ({int(y_clip.sum())} pos / {int((y_clip == 0).sum())} neg)...")
    skf = StratifiedKFold(n_splits=5, shuffle=True, random_state=42)
    folds = np.zeros(len(clip_ids), dtype=int)
    for k, (_tr, va) in enumerate(skf.split(X_vis, y_clip)):
        folds[va] = k

    # 1. Tabular kinematics only
    tab_oof = _compute_tabular_clip_oof(clip_ids, y_clip, folds)
    tab_metrics = _compute_metrics(y_clip, tab_oof)

    # 2. Visual only (pick best C across simple grid)
    best_vis_c, best_vis_oof, best_vis_metrics = None, None, None
    for c_val in [0.001, 0.005, 0.01, 0.05, 0.1]:
        oof = np.zeros(len(clip_ids), dtype=float)
        for k in range(5):
            tr, va = folds != k, folds == k
            pipe = make_pipeline(
                StandardScaler(),
                LogisticRegression(C=c_val, max_iter=1000, random_state=42),
            )
            pipe.fit(X_vis[tr], y_clip[tr])
            oof[va] = pipe.predict_proba(X_vis[va])[:, 1]
        m = _compute_metrics(y_clip, oof)
        if best_vis_metrics is None or m["roc_auc"] > best_vis_metrics["roc_auc"]:
            best_vis_c, best_vis_oof, best_vis_metrics = c_val, oof, m

    # 3. Late fusion (visual + tabular)
    best_w, best_fused_metrics = 0.5, None
    for w in np.linspace(0.0, 1.0, 21):
        fused = w * best_vis_oof + (1.0 - w) * tab_oof
        m = _compute_metrics(y_clip, fused)
        if best_fused_metrics is None or m["roc_auc"] > best_fused_metrics["roc_auc"]:
            best_w, best_fused_metrics = float(w), m

    results = {
        "clips_evaluated": int(len(clip_ids)),
        "positive_clips": int(y_clip.sum()),
        "negative_clips": int((y_clip == 0).sum()),
        "tabular_only_lgbm": tab_metrics,
        "visual_only_resnet18": {"best_C": best_vis_c, **best_vis_metrics},
        "fused_visual_plus_tabular": {"visual_weight": round(best_w, 2), **best_fused_metrics},
    }
    METRICS_PATH.write_text(json.dumps(results, indent=2), encoding="utf-8")
    print("\n=== 5-Fold Stratified Clip-Level Results ===")
    print(json.dumps(results, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
