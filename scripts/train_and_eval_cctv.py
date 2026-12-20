"""
Train & evaluate a lightweight dual-backbone (frozen ConvNeXt-Tiny + DINOv2)
classifier on REAL fixed-CCTV crash data:

  1. Training/Val/Test: sherlockab/accident-detection-from-cctv-footage (990 frames)
     Respects the official train (369/422), val (46/52), test (47/54) splits.
  2. External Cross-Domain Video Eval (UNSEEN during training!):
     - pavitemple/Accident-Videos (45 real .mov clips: 25 crash / 20 normal TrafficVideo)
     - Local MotionGuard fixtures (normal.mp4, crash_demo.mp4, CCTV1.mp4, CCTV2.mp4)

Zero CNN fine-tuning; fast on laptop GPU.

Usage:
    python scripts/train_and_eval_cctv.py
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
OUT_PATH = ROOT / "outputs" / "cctv_convnext_dinov2_report.json"


def _load_image_split(split: str) -> Tuple[List[Path], np.ndarray]:
    base = ROOT / "data" / "cctv_dataset" / "extracted" / "data" / split
    paths: List[Path] = []
    labels: List[int] = []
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
            chunk = paths[i : i + bs]
            cb, db = [], []
            for p in chunk:
                bgr = cv2.imread(str(p))
                if bgr is None:
                    rgb = np.zeros((224, 224, 3), dtype=np.uint8)
                else:
                    rgb = cv2.cvtColor(bgr, cv2.COLOR_BGR2RGB)
                cb.append(c_tf(torch.from_numpy(rgb).permute(2, 0, 1)))
                db.append(d_tf(rgb))
            ce = convnext(torch.stack(cb).to(device)).cpu().numpy()
            de = dinov2(torch.stack(db).to(device)).cpu().numpy()
            c_list.append(ce)
            d_list.append(de)
    return np.concatenate(c_list, axis=0), np.concatenate(d_list, axis=0)


def _score_video_frames(
    vid_path: Path,
    convnext,
    c_tf,
    dinov2,
    d_tf,
    pipe_c,
    pipe_d,
    device,
    n_samples: int = 9,
) -> Dict[str, Any]:
    cap = cv2.VideoCapture(str(vid_path))
    if not cap.isOpened():
        return {"ok": False}
    try:
        total = int(cap.get(cv2.CAP_PROP_FRAME_COUNT) or 0)
        fps = cap.get(cv2.CAP_PROP_FPS) or 30.0
        dur = total / fps if fps > 0 else 0.0
        if total <= 0:
            return {"ok": False}
        idxs = np.linspace(0, total - 1, min(n_samples, total), dtype=int)
        cb, db, times = [], [], []
        for idx in idxs:
            cap.set(cv2.CAP_PROP_POS_FRAMES, int(idx))
            ok, bgr = cap.read()
            if not ok or bgr is None:
                continue
            rgb = cv2.cvtColor(bgr, cv2.COLOR_BGR2RGB)
            cb.append(c_tf(torch.from_numpy(rgb).permute(2, 0, 1)))
            db.append(d_tf(rgb))
            times.append(round(float(idx) / fps, 2))
        if not cb:
            return {"ok": False}
        with torch.no_grad():
            ce = convnext(torch.stack(cb).to(device)).cpu().numpy()
            de = dinov2(torch.stack(db).to(device)).cpu().numpy()
        pc = pipe_c.predict_proba(ce)[:, 1]
        pd = pipe_d.predict_proba(de)[:, 1]
        pe = 0.5 * pc + 0.5 * pd
        max_idx = int(np.argmax(pe))
        return {
            "ok": True,
            "duration_s": round(dur, 2),
            "frames_scored": len(pe),
            "max_prob": round(float(pe.max()), 4),
            "mean_prob": round(float(pe.mean()), 4),
            "p90_prob": round(float(np.percentile(pe, 90)), 4),
            "peak_time_s": times[max_idx],
            "frac_ge_0.5": round(float(np.mean(pe >= 0.5)), 3),
        }
    finally:
        cap.release()


def _summarize(y: np.ndarray, probs: np.ndarray, thr: float = 0.5) -> Dict[str, Any]:
    pred = (probs >= thr).astype(int)
    tn, fp, fn, tp = confusion_matrix(y, pred, labels=[0, 1]).ravel()
    return {
        "accuracy": round(float(accuracy_score(y, pred)), 4),
        "roc_auc": round(float(roc_auc_score(y, probs)), 4),
        "f1": round(float(f1_score(y, pred, zero_division=0)), 4),
        "precision": round(float(precision_score(y, pred, zero_division=0)), 4),
        "recall": round(float(recall_score(y, pred, zero_division=0)), 4),
        "tp": int(tp),
        "tn": int(tn),
        "fp": int(fp),
        "fn": int(fn),
    }


def main() -> int:
    import torchvision.models as models
    import torchvision.transforms as T

    device = torch.device("cuda" if torch.cuda.is_available() else "cpu")
    print(f"Loading frozen ConvNeXt-Tiny + DINOv2 on {device}...")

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

    # 1. Extract sherlockab CCTV frame splits
    tr_p, y_tr = _load_image_split("train")
    va_p, y_va = _load_image_split("val")
    te_p, y_te = _load_image_split("test")
    print(f"sherlockab CCTV frames: train={len(y_tr)}, val={len(y_va)}, test={len(y_te)}")

    Xc_tr, Xd_tr = _extract_images(tr_p, convnext, c_tf, dinov2, d_tf, device)
    Xc_va, Xd_va = _extract_images(va_p, convnext, c_tf, dinov2, d_tf, device)
    Xc_te, Xd_te = _extract_images(te_p, convnext, c_tf, dinov2, d_tf, device)

    # Pick C on official val split
    def fit_best(Xtr, ytr, Xva, yva):
        best_c, best_auc = 0.01, -1.0
        for c in [0.001, 0.005, 0.01, 0.05, 0.1, 0.5]:
            p = make_pipeline(StandardScaler(), LogisticRegression(C=c, max_iter=1000, random_state=42)).fit(Xtr, ytr)
            auc = float(roc_auc_score(yva, p.predict_proba(Xva)[:, 1]))
            if auc > best_auc:
                best_auc, best_c = auc, c
        final = make_pipeline(StandardScaler(), LogisticRegression(C=best_c, max_iter=1000, random_state=42)).fit(Xtr, ytr)
        return best_c, final

    cc, pipe_c = fit_best(Xc_tr, y_tr, Xc_va, y_va)
    dc, pipe_d = fit_best(Xd_tr, y_tr, Xd_va, y_va)

    pc_te, pd_te = pipe_c.predict_proba(Xc_te)[:, 1], pipe_d.predict_proba(Xd_te)[:, 1]
    pe_te = 0.5 * pc_te + 0.5 * pd_te

    sherlock_report = {
        "convnext_tiny": {"best_C": cc, **_summarize(y_te, pc_te)},
        "dinov2_vits14": {"best_C": dc, **_summarize(y_te, pd_te)},
        "ensemble_50_50": _summarize(y_te, pe_te),
    }
    print("\n=== sherlockab CCTV Official Test Set (47 Accident / 54 Non-Accident) ===")
    for k, v in sherlock_report.items():
        print(f"  {k:<16} Acc={v['accuracy']*100:5.2f}%  AUC={v['roc_auc']:.4f}  F1={v['f1']:.4f}  (TP={v['tp']} TN={v['tn']} FP={v['fp']} FN={v['fn']})")

    # 2. External Cross-Domain Eval on pavitemple/Accident-Videos (45 UNSEEN .mov CCTV clips)
    vdir = ROOT / "data" / "cctv_videos" / "extracted" / "Accident-Videos" / "videos"
    vy, vp_max, vp_mean, vp_p90 = [], [], [], []
    by_class: Dict[str, List[float]] = {}
    for cls_dir in sorted(vdir.iterdir()):
        if not cls_dir.is_dir() or cls_dir.name.startswith("._"):
            continue
        lbl = 0 if cls_dir.name == "TrafficVideo" else 1
        by_class[cls_dir.name] = []
        for vf in sorted(cls_dir.iterdir()):
            if vf.is_file() and not vf.name.startswith("._") and vf.suffix.lower() in (".mov", ".mp4", ".avi"):
                res = _score_video_frames(vf, convnext, c_tf, dinov2, d_tf, pipe_c, pipe_d, device, n_samples=9)
                if not res.get("ok"):
                    continue
                vy.append(lbl)
                vp_max.append(res["max_prob"])
                vp_mean.append(res["mean_prob"])
                vp_p90.append(res["p90_prob"])
                by_class[cls_dir.name].append(res["max_prob"])

    vy_a = np.array(vy)
    ext_report = {
        "n_videos": int(len(vy_a)),
        "pos": int(vy_a.sum()),
        "neg": int((vy_a == 0).sum()),
        "using_max_frame": _summarize(vy_a, np.array(vp_max)),
        "using_mean_frame": _summarize(vy_a, np.array(vp_mean)),
        "using_p90_frame": _summarize(vy_a, np.array(vp_p90)),
        "mean_max_prob_by_class": {k: round(float(np.mean(v)), 4) for k, v in by_class.items() if v},
    }
    print(f"\n=== UNSEEN pavitemple/Accident-Videos ({ext_report['pos']} crash / {ext_report['neg']} normal) ===")
    for agg in ["using_max_frame", "using_mean_frame", "using_p90_frame"]:
        v = ext_report[agg]
        print(f"  {agg:<18} Acc={v['accuracy']*100:5.2f}%  AUC={v['roc_auc']:.4f}  F1={v['f1']:.4f}  (TP={v['tp']} TN={v['tn']} FP={v['fp']} FN={v['fn']})")

    # 3. Local MotionGuard Fixtures (UNSEEN during training!)
    local_report = {}
    print("\n=== Local MotionGuard Clips (UNSEEN during training) ===")
    for fn in ["normal.mp4", "crash_demo.mp4", "CCTV1.mp4", "CCTV2.mp4"]:
        vp = ROOT / "data" / "videos" / fn
        if vp.is_file():
            res = _score_video_frames(vp, convnext, c_tf, dinov2, d_tf, pipe_c, pipe_d, device, n_samples=12)
            local_report[fn] = res
            print(f"  {fn:<16} max={res['max_prob']:.3f}  mean={res['mean_prob']:.3f}  peak_t={res['peak_time_s']}s  frac>=0.5={res['frac_ge_0.5']}")

    full_report = {
        "sherlockab_test": sherlock_report,
        "pavitemple_unseen_videos": ext_report,
        "local_unseen_clips": local_report,
    }
    OUT_PATH.write_text(json.dumps(full_report, indent=2), encoding="utf-8")
    print(f"\nSaved full CCTV report -> {OUT_PATH}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
