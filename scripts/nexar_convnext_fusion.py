"""
Strict Nested-CV comparison using frozen ConvNeXt-Tiny on a 9-frame dense window
across the 400 cached Nexar clips.

Window offsets (s): [-1.5, -1.0, -0.5, -0.25, 0.0, 0.25, 0.5, 1.0, 1.5]
Uses inner 3-fold CV inside each outer 5-fold split to select C and fusion weight
with ZERO test-fold leakage.

Usage:
    python scripts/nexar_convnext_fusion.py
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

OFFSETS_S = [-1.5, -1.0, -0.5, -0.25, 0.0, 0.25, 0.5, 1.0, 1.5]
CACHE_PATH = ROOT / "outputs" / "nexar_convnext_embeddings_9f.npz"
METRICS_PATH = ROOT / "outputs" / "nexar_convnext_fusion_metrics.json"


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
            frames.append(cv2.cvtColor(bgr, cv2.COLOR_BGR2RGB))
        return frames
    finally:
        cap.release()


def _extract_or_load_embeddings(manifest: List[Dict[str, Any]]) -> Tuple[np.ndarray, np.ndarray, np.ndarray]:
    if CACHE_PATH.is_file():
        data = np.load(str(CACHE_PATH), allow_pickle=True)
        clip_ids, labels, embs = data["clip_ids"], data["labels"], data["embs"]
        if len(clip_ids) == len(manifest) and embs.shape[1] == len(OFFSETS_S):
            print(f"Loaded cached ConvNeXt-Tiny embeddings: {embs.shape}")
            return clip_ids, labels, embs

    import torch
    import torchvision.models as models

    device = torch.device("cuda" if torch.cuda.is_available() else "cpu")
    print(f"Extracting frozen ConvNeXt-Tiny 9-frame embeddings on device={device} for {len(manifest)} clips...")
    weights = models.ConvNeXt_Tiny_Weights.DEFAULT
    backbone = models.convnext_tiny(weights=weights)
    backbone.classifier[2] = torch.nn.Identity()
    backbone.eval().to(device)
    transform = weights.transforms()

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
            while len(frames) < len(OFFSETS_S):
                frames.append(frames[-1])
            batch = torch.stack(
                [transform(torch.from_numpy(fr).permute(2, 0, 1)) for fr in frames[: len(OFFSETS_S)]]
            ).to(device)
            feats = backbone(batch).cpu().numpy().astype(np.float32)  # (9, 768)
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


def _build_features(embs: np.ndarray) -> Tuple[np.ndarray, np.ndarray]:
    """Return (X_motion_only, X_full) from (N, 9, 768) embeddings."""
    mean_emb = embs.mean(axis=1)
    std_emb = embs.std(axis=1)
    delta_end_start = embs[:, -1, :] - embs[:, 0, :]
    # Event frame (idx 4, t=0.0) minus pre-event frame (idx 1, t=-1.0)
    peak_delta = embs[:, 4, :] - embs[:, 1, :]
    # Sharp post-impact delta (idx 5, t=+0.25) minus pre-impact (idx 3, t=-0.25)
    impact_delta = embs[:, 5, :] - embs[:, 3, :]
    diffs = np.linalg.norm(np.diff(embs, axis=1), axis=2)  # (N, 8)
    shock = np.stack(
        [diffs.max(axis=1), diffs.mean(axis=1), diffs.std(axis=1), diffs.argmax(axis=1) / 7.0],
        axis=1,
    )
    X_motion = np.concatenate([std_emb, delta_end_start, peak_delta, impact_delta, shock], axis=1)
    X_full = np.concatenate([mean_emb, X_motion], axis=1)
    return X_motion, X_full


def _compute_tabular_clip_oof(clip_ids: np.ndarray, folds: np.ndarray) -> np.ndarray:
    import lightgbm as lgb

    with (ROOT / "outputs" / "nexar_trajectory_dataset.csv").open("r", encoding="utf-8", newline="") as f:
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
        tr, va = (ep_folds != k) & (ep_folds >= 0), ep_folds == k
        if tr.sum() == 0 or va.sum() == 0:
            continue
        bst = lgb.train(params, lgb.Dataset(X_ep[tr], label=y_ep[tr], feature_name=FEATURE_NAMES), num_boost_round=200)
        oof_ep[va] = bst.predict(X_ep[va])

    clip_probs = np.full(len(clip_ids), 0.5, dtype=float)
    for i, cid in enumerate(clip_ids):
        m = g_ep == cid
        if m.any():
            clip_probs[i] = float(np.max(oof_ep[m]))
    return clip_probs


def _nested_cv_logreg(X: np.ndarray, y: np.ndarray, folds: np.ndarray, c_grid: List[float]) -> Tuple[np.ndarray, List[float]]:
    from sklearn.linear_model import LogisticRegression
    from sklearn.metrics import roc_auc_score
    from sklearn.model_selection import StratifiedKFold
    from sklearn.pipeline import make_pipeline
    from sklearn.preprocessing import StandardScaler

    oof = np.zeros(len(y), dtype=float)
    chosen_cs: List[float] = []
    for k in range(5):
        tr, va = folds != k, folds == k
        inner = StratifiedKFold(n_splits=3, shuffle=True, random_state=42 + k)
        best_c, best_auc = c_grid[0], -1.0
        for c in c_grid:
            inner_oof = np.zeros(int(tr.sum()), dtype=float)
            X_tr, y_tr = X[tr], y[tr]
            for itr, iva in inner.split(X_tr, y_tr):
                pipe = make_pipeline(
                    StandardScaler(),
                    LogisticRegression(C=c, max_iter=1000, random_state=42),
                )
                pipe.fit(X_tr[itr], y_tr[itr])
                inner_oof[iva] = pipe.predict_proba(X_tr[iva])[:, 1]
            auc = float(roc_auc_score(y_tr, inner_oof))
            if auc > best_auc:
                best_auc, best_c = auc, c
        chosen_cs.append(best_c)
        final_pipe = make_pipeline(
            StandardScaler(),
            LogisticRegression(C=best_c, max_iter=1000, random_state=42),
        )
        final_pipe.fit(X[tr], y[tr])
        oof[va] = final_pipe.predict_proba(X[va])[:, 1]
    return oof, chosen_cs


def _summarize(y: np.ndarray, probs: np.ndarray) -> Dict[str, Any]:
    from sklearn.metrics import accuracy_score, confusion_matrix, f1_score, precision_score, recall_score, roc_auc_score

    preds = (probs >= 0.5).astype(int)
    tn, fp, fn, tp = confusion_matrix(y, preds).ravel()
    return {
        "accuracy": round(float(accuracy_score(y, preds)), 4),
        "roc_auc": round(float(roc_auc_score(y, probs)), 4),
        "f1_at_0.5": round(float(f1_score(y, preds, zero_division=0)), 4),
        "precision": round(float(precision_score(y, preds, zero_division=0)), 4),
        "recall": round(float(recall_score(y, preds, zero_division=0)), 4),
        "tp": int(tp),
        "tn": int(tn),
        "fp": int(fp),
        "fn": int(fn),
    }


def main() -> int:
    from sklearn.metrics import roc_auc_score
    from sklearn.model_selection import StratifiedKFold

    manifest = json.loads((ROOT / "data" / "nexar" / "manifest.json").read_text(encoding="utf-8"))
    clip_ids, y, embs = _extract_or_load_embeddings(manifest)
    X_motion, X_full = _build_features(embs)

    skf = StratifiedKFold(n_splits=5, shuffle=True, random_state=42)
    folds = np.zeros(len(clip_ids), dtype=int)
    for k, (_tr, va) in enumerate(skf.split(X_full, y)):
        folds[va] = k

    c_grid = [0.0005, 0.001, 0.005, 0.01, 0.05]
    print("\nRunning strict NESTED 5-fold CV (inner 3-fold selects C and fusion weight)...")
    tab_oof = _compute_tabular_clip_oof(clip_ids, folds)
    motion_oof, motion_cs = _nested_cv_logreg(X_motion, y, folds, c_grid)
    full_oof, full_cs = _nested_cv_logreg(X_full, y, folds, c_grid)

    # Nested fusion weight selection (fit weight ONLY on outer train fold!)
    fused_oof = np.zeros(len(y), dtype=float)
    chosen_ws: List[float] = []
    for k in range(5):
        tr, va = folds != k, folds == k
        best_w, best_auc = 0.5, -1.0
        for w in np.linspace(0.0, 1.0, 21):
            auc = float(roc_auc_score(y[tr], w * full_oof[tr] + (1.0 - w) * tab_oof[tr]))
            if auc > best_auc:
                best_auc, best_w = auc, float(w)
        chosen_ws.append(round(best_w, 2))
        fused_oof[va] = best_w * full_oof[va] + (1.0 - best_w) * tab_oof[va]

    results = {
        "backbone": "convnext_tiny (frozen)",
        "frames_per_clip": len(OFFSETS_S),
        "offsets_s": OFFSETS_S,
        "clips_evaluated": int(len(clip_ids)),
        "tabular_only_lgbm": _summarize(y, tab_oof),
        "convnext_motion_only_no_static": {"chosen_C_per_fold": motion_cs, **_summarize(y, motion_oof)},
        "convnext_full_nested_cv": {"chosen_C_per_fold": full_cs, **_summarize(y, full_oof)},
        "fused_convnext_plus_tabular_nested_cv": {"chosen_w_per_fold": chosen_ws, **_summarize(y, fused_oof)},
    }
    METRICS_PATH.write_text(json.dumps(results, indent=2), encoding="utf-8")
    print("\n=== Strict Nested 5-Fold CV Results (400 Clips) ===")
    print(json.dumps(results, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
