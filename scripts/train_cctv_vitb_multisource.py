"""
Multi-source fixed-CCTV trainer comparing frozen DINOv2 ViT-B/14 (86M, 768-d)
against ConvNeXt-Tiny (768-d) and their late-fusion ensemble.

Training pools:
  - sherlockab/accident-detection-from-cctv-footage (train+val frames)
  - AllenXeon/ucf_crime RoadAccidents + Normal_Videos (individual fixed-CCTV MP4s)

Untouched final unseen CCTV evaluation:
  - pavitemple/Accident-Videos (45 .mov CCTV clips: 25 crash / 20 normal)
  - Local MotionGuard fixtures (normal.mp4, crash_demo.mp4, CCTV1.mp4, CCTV2.mp4)

Zero CNN/ViT fine-tuning; runs cleanly on a laptop GPU.

Usage:
    python scripts/train_cctv_vitb_multisource.py
"""

import json
import sys
import time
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

from src.risk_engine import evaluate_temporal_persistence

OUT_PATH = ROOT / "outputs" / "cctv_vitb_multisource_report.json"


def _load_sherlock_paths(splits: Tuple[str, ...]) -> Tuple[List[Path], np.ndarray]:
    paths, labels = [], []
    for sp in splits:
        base = ROOT / "data" / "cctv_dataset" / "extracted" / "data" / sp
        for cls_name, lbl in [("Accident", 1), ("Non Accident", 0)]:
            d = base / cls_name
            if not d.is_dir():
                continue
            for p in sorted(d.iterdir()):
                if p.is_file() and not p.name.startswith("._") and p.suffix.lower() in (".jpg", ".jpeg", ".png"):
                    paths.append(p)
                    labels.append(lbl)
    return paths, np.array(labels, dtype=int)


def _sample_video_frames(vid_path: Path, n_frames: int = 4) -> List[np.ndarray]:
    cap = cv2.VideoCapture(str(vid_path))
    if not cap.isOpened():
        return []
    try:
        total = int(cap.get(cv2.CAP_PROP_FRAME_COUNT) or 0)
        if total <= 0:
            return []
        idxs = np.linspace(int(total * 0.15), int(total * 0.85), min(n_frames, max(1, total)), dtype=int)
        frames = []
        for idx in idxs:
            cap.set(cv2.CAP_PROP_POS_FRAMES, min(max(0, int(idx)), total - 1))
            ok, bgr = cap.read()
            if ok and bgr is not None:
                frames.append(cv2.cvtColor(bgr, cv2.COLOR_BGR2RGB))
        return frames
    finally:
        cap.release()


def _sample_dense_frames(vid_path: Path, stride_s: float = 0.5) -> Tuple[List[np.ndarray], List[float]]:
    cap = cv2.VideoCapture(str(vid_path))
    if not cap.isOpened():
        return [], []
    try:
        fps = cap.get(cv2.CAP_PROP_FPS) or 30.0
        total = int(cap.get(cv2.CAP_PROP_FRAME_COUNT) or 0)
        dur = total / fps if fps > 0 else 0.0
        if total <= 0:
            return [], []
        times = np.arange(0.0, max(0.01, dur), stride_s).tolist()
        frames, vt = [], []
        for t in times:
            cap.set(cv2.CAP_PROP_POS_FRAMES, min(max(0, int(t * fps)), total - 1))
            ok, bgr = cap.read()
            if ok and bgr is not None:
                frames.append(cv2.cvtColor(bgr, cv2.COLOR_BGR2RGB))
                vt.append(round(float(t), 2))
        return frames, vt
    finally:
        cap.release()


def _embed_rgbs(rgbs: List[np.ndarray], convnext, c_tf, vitb, d_tf, device, bs: int = 32):
    if not rgbs:
        return np.zeros((0, 768), dtype=np.float32), np.zeros((0, 768), dtype=np.float32)
    c_out, v_out = [], []
    with torch.no_grad():
        for i in range(0, len(rgbs), bs):
            chunk = rgbs[i : i + bs]
            cb = torch.stack([c_tf(torch.from_numpy(r).permute(2, 0, 1)) for r in chunk]).to(device)
            db = torch.stack([d_tf(r) for r in chunk]).to(device)
            c_out.append(convnext(cb).cpu().numpy().astype(np.float32))
            v_out.append(vitb(db).cpu().numpy().astype(np.float32))
    return np.concatenate(c_out, axis=0), np.concatenate(v_out, axis=0)


def _summarize(y: np.ndarray, probs: np.ndarray, thr: float = 0.5) -> Dict[str, Any]:
    preds = (probs >= thr).astype(int)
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


def _eval_pavitemple(pav_items, pipe_c, pipe_v, label: str) -> Dict[str, Any]:
    vy, p_c_max, p_v_max, p_e_max, p_e_avg3, pred_2of3 = [], [], [], [], [], []
    for lbl, ce, ve in pav_items:
        pc = pipe_c.predict_proba(ce)[:, 1]
        pv = pipe_v.predict_proba(ve)[:, 1]
        pe = 0.5 * pc + 0.5 * pv
        pers = evaluate_temporal_persistence(pe.tolist(), threshold=0.5, min_k=2, window_n=3)
        vy.append(lbl)
        p_c_max.append(float(pc.max()))
        p_v_max.append(float(pv.max()))
        p_e_max.append(float(pe.max()))
        p_e_avg3.append(pers["max_moving_avg"])
        pred_2of3.append(1 if pers["persistent"] else 0)
    vy_a = np.array(vy)
    res = {
        "convnext_max": _summarize(vy_a, np.array(p_c_max)),
        "dinov2_vitb14_max": _summarize(vy_a, np.array(p_v_max)),
        "ensemble_max": _summarize(vy_a, np.array(p_e_max)),
        "ensemble_avg3_auc": round(float(roc_auc_score(vy_a, np.array(p_e_avg3))), 4),
        "ensemble_persist_2of3": {
            "accuracy": round(float(accuracy_score(vy_a, pred_2of3)), 4),
            "f1": round(float(f1_score(vy_a, pred_2of3, zero_division=0)), 4),
        },
    }
    print(f"\n=== UNSEEN pavitemple ({len(vy_a)} CCTV videos) — trained on {label} ===")
    for k in ["convnext_max", "dinov2_vitb14_max", "ensemble_max"]:
        v = res[k]
        print(f"  {k:<20} Acc={v['accuracy']*100:5.2f}%  AUC={v['roc_auc']:.4f}  F1={v['f1']:.4f}  (TP={v['tp']} TN={v['tn']} FP={v['fp']} FN={v['fn']})")
    print(f"  ensemble_avg3_auc    AUC={res['ensemble_avg3_auc']:.4f}  |  2-of-3 Acc={res['ensemble_persist_2of3']['accuracy']*100:5.2f}%  F1={res['ensemble_persist_2of3']['f1']:.4f}")
    return res


def main() -> int:
    import torchvision.models as models
    import torchvision.transforms as T

    t0 = time.time()
    device = torch.device("cuda" if torch.cuda.is_available() else "cpu")
    print(f"Loading frozen ConvNeXt-Tiny + DINOv2 ViT-B/14 on {device}...")

    cw = models.ConvNeXt_Tiny_Weights.DEFAULT
    convnext = models.convnext_tiny(weights=cw)
    convnext.classifier[2] = torch.nn.Identity()
    convnext.eval().to(device)
    c_tf = cw.transforms()

    vitb = torch.hub.load("facebookresearch/dinov2", "dinov2_vitb14")
    vitb.eval().to(device)
    d_tf = T.Compose([
        T.ToPILImage(),
        T.Resize((224, 224)),
        T.ToTensor(),
        T.Normalize(mean=[0.485, 0.456, 0.406], std=[0.229, 0.224, 0.225]),
    ])

    # 1. Extract sherlockab train+val frames
    s_paths, y_s = _load_sherlock_paths(("train", "val"))
    s_rgbs = []
    for p in s_paths:
        bgr = cv2.imread(str(p))
        s_rgbs.append(np.zeros((224, 224, 3), dtype=np.uint8) if bgr is None else cv2.cvtColor(bgr, cv2.COLOR_BGR2RGB))
    print(f"Embedding sherlockab train+val: {len(s_rgbs)} frames...")
    Xc_s, Xv_s = _embed_rgbs(s_rgbs, convnext, c_tf, vitb, d_tf, device)

    # 2. Extract UCF-Crime RoadAccidents + Normal_Videos (4 frames per distinct camera/video)
    ucf_rgbs, y_u_list = [], []
    ra_dir = ROOT / "data" / "ucf_crime" / "Anomaly-Videos-Part-3" / "RoadAccidents"
    n_dir = ROOT / "data" / "ucf_crime" / "Normal_Videos_for_Event_Recognition"
    n_ra = n_norm = 0
    for d, lbl, tag, cap_n in [(ra_dir, 1, "ra", 60), (n_dir, 0, "norm", 60)]:
        if not d.is_dir():
            continue
        for vf in sorted(d.glob("*.mp4"))[:cap_n]:
            frames = _sample_video_frames(vf, n_frames=4)
            if not frames:
                continue
            ucf_rgbs.extend(frames)
            y_u_list.extend([lbl] * len(frames))
            if tag == "ra":
                n_ra += 1
            else:
                n_norm += 1
    y_u = np.array(y_u_list, dtype=int)
    print(f"Embedding UCF-Crime ({n_ra} RoadAccidents + {n_norm} Normal = {len(ucf_rgbs)} frames)...")
    Xc_u, Xv_u = _embed_rgbs(ucf_rgbs, convnext, c_tf, vitb, d_tf, device)

    # 3. Extract UNSEEN pavitemple dense 0.5s embeddings (once!)
    vdir = ROOT / "data" / "cctv_videos" / "extracted" / "Accident-Videos" / "videos"
    pav_items = []
    for cls_dir in sorted(vdir.iterdir()):
        if not cls_dir.is_dir() or cls_dir.name.startswith("._"):
            continue
        lbl = 0 if cls_dir.name == "TrafficVideo" else 1
        for vf in sorted(cls_dir.iterdir()):
            if vf.is_file() and not vf.name.startswith("._") and vf.suffix.lower() in (".mov", ".mp4", ".avi"):
                frames, _vt = _sample_dense_frames(vf, stride_s=0.5)
                if not frames:
                    continue
                ce, ve = _embed_rgbs(frames, convnext, c_tf, vitb, d_tf, device)
                pav_items.append((lbl, ce, ve))
    print(f"Embedded {len(pav_items)} UNSEEN pavitemple CCTV videos (dense 0.5s).")

    # Compare (A) sherlockab-only vs (B) sherlockab + UCF-Crime RoadAccidents/Normal
    def fit_lr(X, y, c=0.01):
        return make_pipeline(
            StandardScaler(),
            LogisticRegression(C=c, class_weight="balanced", max_iter=1000, random_state=42),
        ).fit(X, y)

    pc_s, pv_s = fit_lr(Xc_s, y_s), fit_lr(Xv_s, y_s)
    res_s = _eval_pavitemple(pav_items, pc_s, pv_s, "sherlockab_only (889 frames)")

    Xc_all = np.concatenate([Xc_s, Xc_u], axis=0) if len(y_u) else Xc_s
    Xv_all = np.concatenate([Xv_s, Xv_u], axis=0) if len(y_u) else Xv_s
    y_all = np.concatenate([y_s, y_u], axis=0) if len(y_u) else y_s
    pc_a, pv_a = fit_lr(Xc_all, y_all), fit_lr(Xv_all, y_all)
    res_a = _eval_pavitemple(pav_items, pc_a, pv_a, f"sherlockab + UCF-Crime ({len(y_all)} frames)")

    # Save trained linear heads for zero-retrain inference
    import joblib
    models_dir = ROOT / "models"
    models_dir.mkdir(parents=True, exist_ok=True)
    joblib.dump(pc_a, str(models_dir / "cctv_convnext_head.joblib"))
    joblib.dump(pv_a, str(models_dir / "cctv_vitb_head.joblib"))
    print(f"Saved trained CCTV heads -> {models_dir / 'cctv_convnext_head.joblib'}, {models_dir / 'cctv_vitb_head.joblib'}")

    # 4. Local MotionGuard fixtures with the multi-source model
    local = {}
    print("\n=== Local Fixtures (Multi-source ConvNeXt + DINOv2 ViT-B/14) ===")
    for fn in ["normal.mp4", "crash_demo.mp4", "CCTV1.mp4", "CCTV2.mp4"]:
        vp = ROOT / "data" / "videos" / fn
        if not vp.is_file():
            continue
        frames, vt = _sample_dense_frames(vp, stride_s=0.5)
        ce, ve = _embed_rgbs(frames, convnext, c_tf, vitb, d_tf, device)
        pe = 0.5 * pc_a.predict_proba(ce)[:, 1] + 0.5 * pv_a.predict_proba(ve)[:, 1]
        pers = evaluate_temporal_persistence(pe.tolist(), threshold=0.5, min_k=2, window_n=3)
        local[fn] = {
            "max_prob": round(float(pe.max()), 4),
            "mean_prob": round(float(pe.mean()), 4),
            "max_avg3": pers["max_moving_avg"],
            "persistent_2of3": pers["persistent"],
            "peak_time_s": vt[int(np.argmax(pe))],
        }
        print(f"  {fn:<16} max={local[fn]['max_prob']:.3f}  mean={local[fn]['mean_prob']:.3f}  avg3={local[fn]['max_avg3']:.3f}  2of3={local[fn]['persistent_2of3']}  peak_t={local[fn]['peak_time_s']}s")

    report = {
        "dinov2_backbone": "dinov2_vitb14 (86M frozen, 768-d)",
        "train_sherlock_frames": int(len(y_s)),
        "train_ucf_videos": {"road_accidents": n_ra, "normal_videos": n_norm, "frames": int(len(y_u))},
        "pavitemple_sherlock_only": res_s,
        "pavitemple_sherlock_plus_ucf": res_a,
        "local_fixtures_multisource": local,
        "elapsed_seconds": round(time.time() - t0, 1),
    }
    OUT_PATH.write_text(json.dumps(report, indent=2), encoding="utf-8")
    print(f"\nSaved -> {OUT_PATH} ({report['elapsed_seconds']}s)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
