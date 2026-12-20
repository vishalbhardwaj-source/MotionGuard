"""
Unified 13-frame dense visual scaling & locked-test-set evaluation for MotionGuard.

Implements:
  1. Two strong frozen modern vision backbones (zero fine-tuning):
       - ConvNeXt-Tiny (torchvision, 768-d)
       - DINOv2 ViT-S/14 (torch.hub, 384-d)
  2. Denser 13-frame event window every 0.25s across [-1.5s, +1.5s]:
       - mean, std, max, start->end delta, pre->event delta, impact delta
       - peak velocity & peak acceleration (2nd-order embedding diff) stats
  3. Scales from 400 -> 800 Nexar clips (skips YOLO for speed; reuses cached MP4s).
  4. Locks a true untouched 100-clip held-out test split (50 pos / 50 neg).
     All hyperparameter tuning (C, ensemble weights) happens strictly on the
     remaining 700 clips via 5-fold stratified CV.
  5. Reports BOTH `motion_only` (zero static scene mean) AND `full` results.

Usage:
    python scripts/nexar_visual_scale_eval.py --total-per-class 400 --test-per-class 50
"""

import argparse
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

REPO_ID = "akhil0790/nexar_collision_prediction"
OFFSETS_S = [-1.5, -1.25, -1.0, -0.75, -0.5, -0.25, 0.0, 0.25, 0.5, 0.75, 1.0, 1.25, 1.5]
OUT_DIR = ROOT / "outputs"
METRICS_PATH = OUT_DIR / "nexar_scale800_metrics.json"
LOCKED_IDS_PATH = OUT_DIR / "nexar_locked_test_ids.json"


def _load_meta(total_per_class: int) -> List[Dict[str, Any]]:
    from huggingface_hub import hf_hub_download

    meta_dir = ROOT / "data" / "nexar_meta"
    meta_dir.mkdir(parents=True, exist_ok=True)
    items: List[Dict[str, Any]] = []
    for label, split in [(1, "positive"), (0, "negative")]:
        p = hf_hub_download(
            repo_id=REPO_ID,
            filename=f"train/{split}/metadata.csv",
            repo_type="dataset",
            local_dir=str(meta_dir),
        )
        with Path(p).open("r", encoding="utf-8", newline="") as f:
            rows = list(csv.DictReader(f))
        if label == 1:
            rows = [r for r in rows if r.get("file_name") and r.get("time_of_event")]
        else:
            rows = [r for r in rows if r.get("file_name")]
        for r in rows[:total_per_class]:
            fname = r["file_name"]
            items.append(
                {
                    "clip_id": f"{split}_{Path(fname).stem}",
                    "rel_path": f"train/{split}/{fname}",
                    "label": label,
                    "event_t": float(r["time_of_event"]) if label == 1 else 20.0,
                }
            )
    return items


def _ensure_videos(items: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    from huggingface_hub import hf_hub_download

    videos_dir = ROOT / "data" / "nexar" / "videos"
    videos_dir.mkdir(parents=True, exist_ok=True)
    ready: List[Dict[str, Any]] = []
    downloaded = 0
    for i, item in enumerate(items, 1):
        target = videos_dir / item["rel_path"]
        if not target.is_file():
            try:
                hf_hub_download(
                    repo_id=REPO_ID,
                    filename=item["rel_path"],
                    repo_type="dataset",
                    local_dir=str(videos_dir),
                )
                downloaded += 1
            except Exception as exc:
                print(f"  [SKIP] download failed {item['rel_path']}: {exc}")
                continue
        if target.is_file():
            ready.append({**item, "video_path": str(target)})
        if i % 100 == 0 or i == len(items):
            print(f"  videos ready: {len(ready)}/{i} (newly downloaded: {downloaded})")
    return ready


def _read_frames(video_path: str, center_s: float) -> List[np.ndarray]:
    cap = cv2.VideoCapture(video_path)
    if not cap.isOpened():
        return []
    try:
        fps = cap.get(cv2.CAP_PROP_FPS) or 30.0
        total = int(cap.get(cv2.CAP_PROP_FRAME_COUNT) or 0)
        frames: List[np.ndarray] = []
        for off in OFFSETS_S:
            t = max(0.0, center_s + off)
            idx = int(t * fps)
            if total > 0:
                idx = min(max(0, idx), total - 1)
            cap.set(cv2.CAP_PROP_POS_FRAMES, idx)
            ok, bgr = cap.read()
            if ok and bgr is not None:
                frames.append(cv2.cvtColor(bgr, cv2.COLOR_BGR2RGB))
        return frames
    finally:
        cap.release()


def _extract_backbone(
    name: str,
    ready_items: List[Dict[str, Any]],
    cache_path: Path,
) -> Tuple[np.ndarray, np.ndarray, np.ndarray]:
    if cache_path.is_file():
        d = np.load(str(cache_path), allow_pickle=True)
        if len(d["clip_ids"]) == len(ready_items) and d["embs"].shape[1] == len(OFFSETS_S):
            print(f"[{name}] Loaded cached embeddings {d['embs'].shape} from {cache_path}")
            return d["clip_ids"], d["labels"], d["embs"]

    import torch
    import torchvision.transforms as T

    device = torch.device("cuda" if torch.cuda.is_available() else "cpu")
    print(f"[{name}] Loading frozen backbone on device={device}...")
    if name == "convnext_tiny":
        import torchvision.models as models

        weights = models.ConvNeXt_Tiny_Weights.DEFAULT
        backbone = models.convnext_tiny(weights=weights)
        backbone.classifier[2] = torch.nn.Identity()
        transform = weights.transforms()
        is_tensor_tf = True
    elif name == "dinov2_vits14":
        backbone = torch.hub.load("facebookresearch/dinov2", "dinov2_vits14")
        transform = T.Compose([
            T.ToPILImage(),
            T.Resize((224, 224)),
            T.ToTensor(),
            T.Normalize(mean=[0.485, 0.456, 0.406], std=[0.229, 0.224, 0.225]),
        ])
        is_tensor_tf = False
    else:
        raise ValueError(f"Unknown backbone: {name}")

    backbone.eval().to(device)
    clip_ids_list: List[str] = []
    labels_list: List[int] = []
    embs_list: List[np.ndarray] = []
    t0 = time.time()
    with torch.no_grad():
        for i, item in enumerate(ready_items, 1):
            frames = _read_frames(item["video_path"], item["event_t"])
            if len(frames) < 4:
                continue
            while len(frames) < len(OFFSETS_S):
                frames.append(frames[-1])
            if is_tensor_tf:
                batch = torch.stack(
                    [transform(torch.from_numpy(fr).permute(2, 0, 1)) for fr in frames[: len(OFFSETS_S)]]
                ).to(device)
            else:
                batch = torch.stack([transform(fr) for fr in frames[: len(OFFSETS_S)]]).to(device)
            feats = backbone(batch).cpu().numpy().astype(np.float32)
            clip_ids_list.append(item["clip_id"])
            labels_list.append(int(item["label"]))
            embs_list.append(feats)
            if i % 100 == 0 or i == len(ready_items):
                print(f"  [{name}] {i}/{len(ready_items)} ({len(clip_ids_list)} valid, {time.time() - t0:.1f}s)")

    clip_ids = np.array(clip_ids_list)
    labels = np.array(labels_list, dtype=int)
    embs = np.stack(embs_list, axis=0)
    cache_path.parent.mkdir(parents=True, exist_ok=True)
    np.savez_compressed(str(cache_path), clip_ids=clip_ids, labels=labels, embs=embs)
    print(f"[{name}] Saved {embs.shape} -> {cache_path}")
    return clip_ids, labels, embs


def _build_features(embs: np.ndarray) -> Tuple[np.ndarray, np.ndarray]:
    """Return (X_motion_only, X_full) from (N, 13, D) embeddings."""
    mean_emb = embs.mean(axis=1)
    std_emb = embs.std(axis=1)
    max_emb = embs.max(axis=1)
    delta_end_start = embs[:, -1, :] - embs[:, 0, :]
    # Event frame idx 6 (t=0.0) minus pre-event idx 2 (t=-1.0)
    pre_to_event = embs[:, 6, :] - embs[:, 2, :]
    # Sharp impact delta idx 7 (t=+0.25) minus idx 5 (t=-0.25)
    impact_delta = embs[:, 7, :] - embs[:, 5, :]

    # First-order velocity & second-order acceleration norms
    vel = np.linalg.norm(np.diff(embs, n=1, axis=1), axis=2)  # (N, 12)
    acc = np.linalg.norm(np.diff(embs, n=2, axis=1), axis=2)  # (N, 11)
    kin_stats = np.stack(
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
    X_motion = np.concatenate([std_emb, delta_end_start, pre_to_event, impact_delta, kin_stats], axis=1)
    X_full = np.concatenate([mean_emb, max_emb, X_motion], axis=1)
    return X_motion, X_full


def _summarize(y: np.ndarray, probs: np.ndarray) -> Dict[str, Any]:
    from sklearn.metrics import accuracy_score, confusion_matrix, f1_score, precision_score, recall_score, roc_auc_score

    preds = (probs >= 0.5).astype(int)
    tn, fp, fn, tp = confusion_matrix(y, preds).ravel()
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


def _tune_and_predict(
    X_tr: np.ndarray,
    y_tr: np.ndarray,
    X_te: np.ndarray,
    c_grid: List[float],
) -> Tuple[float, np.ndarray, np.ndarray]:
    from sklearn.linear_model import LogisticRegression
    from sklearn.metrics import roc_auc_score
    from sklearn.model_selection import StratifiedKFold
    from sklearn.pipeline import make_pipeline
    from sklearn.preprocessing import StandardScaler

    skf = StratifiedKFold(n_splits=5, shuffle=True, random_state=42)
    best_c, best_auc, best_oof = c_grid[0], -1.0, None
    for c in c_grid:
        oof = np.zeros(len(y_tr), dtype=float)
        for itr, iva in skf.split(X_tr, y_tr):
            p = make_pipeline(StandardScaler(), LogisticRegression(C=c, max_iter=1000, random_state=42))
            p.fit(X_tr[itr], y_tr[itr])
            oof[iva] = p.predict_proba(X_tr[iva])[:, 1]
        auc = float(roc_auc_score(y_tr, oof))
        if auc > best_auc:
            best_auc, best_c, best_oof = auc, c, oof

    final_pipe = make_pipeline(StandardScaler(), LogisticRegression(C=best_c, max_iter=1000, random_state=42))
    final_pipe.fit(X_tr, y_tr)
    test_probs = final_pipe.predict_proba(X_te)[:, 1]
    return best_c, best_oof, test_probs


def main() -> int:
    from sklearn.metrics import roc_auc_score

    parser = argparse.ArgumentParser(description="Scale Nexar to 800 clips with ConvNeXt-Tiny + DINOv2 + locked test set")
    parser.add_argument("--total-per-class", type=int, default=400)
    parser.add_argument("--test-per-class", type=int, default=50)
    args = parser.parse_args()

    OUT_DIR.mkdir(parents=True, exist_ok=True)
    items = _load_meta(args.total_per_class)
    print(f"Ensuring {len(items)} clips ({args.total_per_class}/class) are downloaded...")
    ready = _ensure_videos(items)
    print(f"Ready clips: {len(ready)}")

    c_ids, c_y, c_embs = _extract_backbone(
        "convnext_tiny",
        ready,
        OUT_DIR / f"nexar_convnext_13f_{len(ready)}.npz",
    )
    d_ids, d_y, d_embs = _extract_backbone(
        "dinov2_vits14",
        ready,
        OUT_DIR / f"nexar_dinov2_13f_{len(ready)}.npz",
    )

    # Align clip IDs across both backbones
    c_map = {cid: i for i, cid in enumerate(c_ids)}
    d_map = {cid: i for i, cid in enumerate(d_ids)}
    common = sorted(set(c_map) & set(d_map))
    ci = [c_map[k] for k in common]
    di = [d_map[k] for k in common]
    y = c_y[ci]
    c_embs = c_embs[ci]
    d_embs = d_embs[di]
    clip_ids = np.array(common)

    # Locked untouched held-out test split (fixed seed=42)
    rng = np.random.default_rng(42)
    pos_idx = np.where(y == 1)[0].copy()
    neg_idx = np.where(y == 0)[0].copy()
    rng.shuffle(pos_idx)
    rng.shuffle(neg_idx)
    test_idx = np.concatenate([pos_idx[: args.test_per_class], neg_idx[: args.test_per_class]])
    train_idx = np.concatenate([pos_idx[args.test_per_class :], neg_idx[args.test_per_class :]])
    LOCKED_IDS_PATH.write_text(json.dumps(clip_ids[test_idx].tolist(), indent=2), encoding="utf-8")

    y_tr, y_te = y[train_idx], y[test_idx]
    print(f"\nSplit: train={len(train_idx)} ({int(y_tr.sum())} pos / {int((y_tr == 0).sum())} neg), "
          f"LOCKED TEST={len(test_idx)} ({int(y_te.sum())} pos / {int((y_te == 0).sum())} neg)")

    c_mot, c_full = _build_features(c_embs)
    d_mot, d_full = _build_features(d_embs)
    c_grid = [0.0002, 0.0005, 0.001, 0.005, 0.01]

    report: Dict[str, Any] = {
        "total_clips": int(len(clip_ids)),
        "train_clips": int(len(train_idx)),
        "locked_test_clips": int(len(test_idx)),
        "frames_per_clip": len(OFFSETS_S),
        "offsets_s": OFFSETS_S,
        "modes": {},
    }

    for mode_name, (Xc, Xd) in [("motion_only_no_static", (c_mot, d_mot)), ("full", (c_full, d_full))]:
        cc, c_oof, c_test = _tune_and_predict(Xc[train_idx], y_tr, Xc[test_idx], c_grid)
        dc, d_oof, d_test = _tune_and_predict(Xd[train_idx], y_tr, Xd[test_idx], c_grid)

        # Tune ensemble weight strictly on train 5-fold OOF
        best_w, best_auc = 0.5, -1.0
        for w in np.linspace(0.0, 1.0, 21):
            a = float(roc_auc_score(y_tr, w * c_oof + (1.0 - w) * d_oof))
            if a > best_auc:
                best_auc, best_w = a, float(w)
        ens_oof = best_w * c_oof + (1.0 - best_w) * d_oof
        ens_test = best_w * c_test + (1.0 - best_w) * d_test

        report["modes"][mode_name] = {
            "convnext_tiny": {"best_C": cc, "cv_train": _summarize(y_tr, c_oof), "locked_test": _summarize(y_te, c_test)},
            "dinov2_vits14": {"best_C": dc, "cv_train": _summarize(y_tr, d_oof), "locked_test": _summarize(y_te, d_test)},
            "ensemble": {"convnext_weight": round(best_w, 2), "cv_train": _summarize(y_tr, ens_oof), "locked_test": _summarize(y_te, ens_test)},
        }

    METRICS_PATH.write_text(json.dumps(report, indent=2), encoding="utf-8")
    print("\n=== FINAL 800-CLIP & LOCKED 100-CLIP TEST RESULTS ===")
    print(json.dumps(report, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
