"""
Lightweight PyTorch temporal heads (BiGRU + 1D-CNN) + per-scene bias audit +
worst FP/FN error analysis + target-recall threshold calibration.

Operates directly on the cached 800-clip 13-frame embeddings:
  - outputs/nexar_convnext_13f_800.npz
  - outputs/nexar_dinov2_13f_800.npz
Evaluates strictly on the exact same locked 100-clip held-out test set:
  - outputs/nexar_locked_test_ids.json

Usage:
    python scripts/nexar_temporal_head_and_audit.py
"""

import csv
import json
import sys
from collections import defaultdict
from pathlib import Path
from typing import Any, Dict, List, Tuple

import numpy as np
import torch
import torch.nn as nn
from sklearn.linear_model import LogisticRegression
from sklearn.metrics import accuracy_score, confusion_matrix, f1_score, precision_score, recall_score, roc_auc_score
from sklearn.model_selection import StratifiedKFold
from sklearn.pipeline import make_pipeline
from sklearn.preprocessing import StandardScaler

ROOT = Path(__file__).resolve().parent.parent
OUT_DIR = ROOT / "outputs"
REPORT_PATH = OUT_DIR / "nexar_temporal_head_report.json"


def _load_metadata_map() -> Dict[str, Dict[str, str]]:
    meta: Dict[str, Dict[str, str]] = {}
    for split in ("positive", "negative"):
        p = ROOT / "data" / "nexar_meta" / "train" / split / "metadata.csv"
        if not p.is_file():
            continue
        with p.open("r", encoding="utf-8", newline="") as f:
            for r in csv.DictReader(f):
                fn = r.get("file_name", "")
                if fn:
                    meta[f"{split}_{Path(fn).stem}"] = r
    return meta


def _summarize(y: np.ndarray, probs: np.ndarray, thr: float = 0.5) -> Dict[str, Any]:
    preds = (probs >= thr).astype(int)
    tn, fp, fn, tp = confusion_matrix(y, preds, labels=[0, 1]).ravel()
    auc = float(roc_auc_score(y, probs)) if len(np.unique(y)) == 2 else None
    return {
        "threshold": round(thr, 3),
        "accuracy": round(float(accuracy_score(y, preds)), 4),
        "roc_auc": round(auc, 4) if auc is not None else None,
        "f1": round(float(f1_score(y, preds, zero_division=0)), 4),
        "precision": round(float(precision_score(y, preds, zero_division=0)), 4),
        "recall": round(float(recall_score(y, preds, zero_division=0)), 4),
        "tp": int(tp),
        "tn": int(tn),
        "fp": int(fp),
        "fn": int(fn),
    }


def _find_threshold_for_recall(y: np.ndarray, probs: np.ndarray, target_recall: float) -> float:
    best_thr = 0.5
    for thr in np.linspace(0.95, 0.05, 181):
        rec = recall_score(y, (probs >= thr).astype(int), zero_division=0)
        if rec >= target_recall:
            best_thr = float(thr)
            break
    return best_thr


class TemporalBiGRU(nn.Module):
    def __init__(self, in_dim: int, proj_dim: int = 128, hidden_dim: int = 64, dropout: float = 0.45):
        super().__init__()
        self.proj = nn.Sequential(
            nn.LayerNorm(in_dim),
            nn.Dropout(dropout),
            nn.Linear(in_dim, proj_dim),
            nn.GELU(),
        )
        self.gru = nn.GRU(
            input_size=proj_dim,
            hidden_size=hidden_dim,
            num_layers=1,
            batch_first=True,
            bidirectional=True,
        )
        self.attn = nn.Linear(hidden_dim * 2, 1)
        self.head = nn.Sequential(
            nn.Dropout(dropout),
            nn.Linear(hidden_dim * 2, 1),
        )

    def forward(self, x: torch.Tensor) -> torch.Tensor:
        h = self.proj(x)  # (B, T, P)
        out, _ = self.gru(h)  # (B, T, 2H)
        w = torch.softmax(self.attn(out), dim=1)  # (B, T, 1)
        pooled = (out * w).sum(dim=1)  # (B, 2H)
        return self.head(pooled).squeeze(-1)


class TemporalConv1D(nn.Module):
    def __init__(self, in_dim: int, hidden_dim: int = 96, dropout: float = 0.45):
        super().__init__()
        self.norm = nn.LayerNorm(in_dim)
        self.drop_in = nn.Dropout(dropout)
        self.net = nn.Sequential(
            nn.Conv1d(in_dim, hidden_dim, kernel_size=3, padding=1),
            nn.BatchNorm1d(hidden_dim),
            nn.GELU(),
            nn.Dropout(dropout),
            nn.Conv1d(hidden_dim, hidden_dim, kernel_size=3, padding=1),
            nn.BatchNorm1d(hidden_dim),
            nn.GELU(),
        )
        self.head = nn.Sequential(
            nn.Dropout(dropout),
            nn.Linear(hidden_dim * 2, 1),
        )

    def forward(self, x: torch.Tensor) -> torch.Tensor:
        h = self.drop_in(self.norm(x)).transpose(1, 2)  # (B, D, T)
        out = self.net(h)  # (B, H, T)
        pooled = torch.cat([out.mean(dim=2), out.max(dim=2).values], dim=1)  # (B, 2H)
        return self.head(pooled).squeeze(-1)


def _train_temporal_cv(
    model_cls,
    X_seq: np.ndarray,
    y: np.ndarray,
    train_idx: np.ndarray,
    test_idx: np.ndarray,
    device: torch.device,
    epochs: int = 35,
    lr: float = 6e-4,
    weight_decay: float = 2e-2,
) -> Tuple[np.ndarray, np.ndarray]:
    """5-fold CV on train_idx; averages all 5 fold models for locked test_idx predictions."""
    torch.manual_seed(42)
    X_tr_all = X_seq[train_idx]
    y_tr_all = y[train_idx]
    X_te_t = torch.from_numpy(X_seq[test_idx]).to(device)

    skf = StratifiedKFold(n_splits=5, shuffle=True, random_state=42)
    oof = np.zeros(len(train_idx), dtype=float)
    test_preds = np.zeros((5, len(test_idx)), dtype=float)

    for fold, (itr, iva) in enumerate(skf.split(X_tr_all, y_tr_all)):
        torch.manual_seed(100 + fold)
        model = model_cls(in_dim=X_seq.shape[2]).to(device)
        opt = torch.optim.AdamW(model.parameters(), lr=lr, weight_decay=weight_decay)
        sched = torch.optim.lr_scheduler.CosineAnnealingLR(opt, T_max=epochs)
        loss_fn = nn.BCEWithLogitsLoss()

        Xt = torch.from_numpy(X_tr_all[itr]).to(device)
        yt = torch.from_numpy(y_tr_all[itr].astype(np.float32)).to(device)
        Xv = torch.from_numpy(X_tr_all[iva]).to(device)
        yv = y_tr_all[iva]

        best_auc = -1.0
        best_state = None
        best_val_p = None
        bs = 64

        for _ep in range(epochs):
            model.train()
            perm = torch.randperm(Xt.size(0), device=device)
            for s in range(0, Xt.size(0), bs):
                b = perm[s : s + bs]
                xb = Xt[b]
                # Mild Gaussian noise augmentation in embedding space
                xb = xb + 0.02 * torch.randn_like(xb)
                yb = yt[b]
                opt.zero_grad()
                logits = model(xb)
                loss = loss_fn(logits, yb)
                loss.backward()
                torch.nn.utils.clip_grad_norm_(model.parameters(), 1.0)
                opt.step()
            sched.step()

            model.eval()
            with torch.no_grad():
                vp = torch.sigmoid(model(Xv)).cpu().numpy()
                auc = float(roc_auc_score(yv, vp))
                if auc > best_auc:
                    best_auc = auc
                    best_val_p = vp
                    best_state = {k: v.cpu().clone() for k, v in model.state_dict().items()}

        oof[iva] = best_val_p
        model.load_state_dict({k: v.to(device) for k, v in best_state.items()})
        model.eval()
        with torch.no_grad():
            test_preds[fold] = torch.sigmoid(model(X_te_t)).cpu().numpy()

    return oof, test_preds.mean(axis=0)


def _linear_pool_baseline(
    X_seq: np.ndarray,
    y: np.ndarray,
    train_idx: np.ndarray,
    test_idx: np.ndarray,
) -> Tuple[np.ndarray, np.ndarray]:
    """Mean + std + start/end + event deltas with regularized LogisticRegression."""
    X_flat = np.concatenate(
        [
            X_seq.mean(axis=1),
            X_seq.std(axis=1),
            X_seq[:, -1, :] - X_seq[:, 0, :],
            X_seq[:, 6, :] - X_seq[:, 2, :],
        ],
        axis=1,
    )
    X_tr, y_tr, X_te = X_flat[train_idx], y[train_idx], X_flat[test_idx]
    skf = StratifiedKFold(n_splits=5, shuffle=True, random_state=42)
    best_c, best_auc, best_oof = 0.001, -1.0, None
    for c in [0.0002, 0.0005, 0.001, 0.005, 0.01]:
        oof = np.zeros(len(y_tr), dtype=float)
        for itr, iva in skf.split(X_tr, y_tr):
            p = make_pipeline(StandardScaler(), LogisticRegression(C=c, max_iter=1000, random_state=42))
            p.fit(X_tr[itr], y_tr[itr])
            oof[iva] = p.predict_proba(X_tr[iva])[:, 1]
        auc = float(roc_auc_score(y_tr, oof))
        if auc > best_auc:
            best_auc, best_c, best_oof = auc, c, oof
    pipe = make_pipeline(StandardScaler(), LogisticRegression(C=best_c, max_iter=1000, random_state=42))
    pipe.fit(X_tr, y_tr)
    return best_oof, pipe.predict_proba(X_te)[:, 1]


def _l2_norm(arr: np.ndarray) -> np.ndarray:
    norms = np.linalg.norm(arr, axis=-1, keepdims=True)
    return arr / np.clip(norms, 1e-6, None)


def main() -> int:
    device = torch.device("cuda" if torch.cuda.is_available() else "cpu")
    print(f"Running temporal heads & scene audit on device={device}")

    c_d = np.load(str(OUT_DIR / "nexar_convnext_13f_800.npz"), allow_pickle=True)
    d_d = np.load(str(OUT_DIR / "nexar_dinov2_13f_800.npz"), allow_pickle=True)
    locked_ids = set(json.loads((OUT_DIR / "nexar_locked_test_ids.json").read_text(encoding="utf-8")))
    meta = _load_metadata_map()

    c_map = {cid: i for i, cid in enumerate(c_d["clip_ids"])}
    d_map = {cid: i for i, cid in enumerate(d_d["clip_ids"])}
    common = sorted(set(c_map) & set(d_map))
    ci = [c_map[k] for k in common]
    di = [d_map[k] for k in common]
    clip_ids = np.array(common)
    y = c_d["labels"][ci]

    # L2-normalize each backbone per frame so ConvNeXt & DINOv2 contribute equally
    c_seq = _l2_norm(c_d["embs"][ci]).astype(np.float32)  # (N, 13, 768)
    d_seq = _l2_norm(d_d["embs"][di]).astype(np.float32)  # (N, 13, 384)
    X_seq = np.concatenate([c_seq, d_seq], axis=2)  # (N, 13, 1152)

    test_mask = np.array([cid in locked_ids for cid in clip_ids])
    test_idx = np.where(test_mask)[0]
    train_idx = np.where(~test_mask)[0]
    y_tr, y_te = y[train_idx], y[test_idx]

    # 1. Scene distribution audit (Step 1)
    scene_counts: Dict[str, Dict[int, int]] = defaultdict(lambda: {0: 0, 1: 0})
    light_counts: Dict[str, Dict[int, int]] = defaultdict(lambda: {0: 0, 1: 0})
    for cid, lbl in zip(clip_ids, y):
        m = meta.get(cid, {})
        scene_counts[m.get("scene") or "Unknown"][int(lbl)] += 1
        light_counts[m.get("light_conditions") or "Unknown"][int(lbl)] += 1

    print("\n=== Scene Mix (800 clips: 400 pos / 400 neg) ===")
    for sc, cnts in sorted(scene_counts.items()):
        print(f"  {sc:<12} pos={cnts[1]:>3} ({cnts[1]/4:.1f}%)  neg={cnts[0]:>3} ({cnts[0]/4:.1f}%)")
    print("\n=== Lighting Mix (800 clips) ===")
    for lt, cnts in sorted(light_counts.items()):
        print(f"  {lt:<12} pos={cnts[1]:>3} ({cnts[1]/4:.1f}%)  neg={cnts[0]:>3} ({cnts[0]/4:.1f}%)")

    # 2. Train Linear baseline + BiGRU + 1D-CNN on exact same 700 train clips
    lin_oof, lin_test = _linear_pool_baseline(X_seq, y, train_idx, test_idx)
    gru_oof, gru_test = _train_temporal_cv(TemporalBiGRU, X_seq, y, train_idx, test_idx, device)
    cnn_oof, cnn_test = _train_temporal_cv(TemporalConv1D, X_seq, y, train_idx, test_idx, device)

    ens_oof = (lin_oof + gru_oof + cnn_oof) / 3.0
    ens_test = (lin_test + gru_test + cnn_test) / 3.0
    temp_oof = 0.5 * gru_oof + 0.5 * cnn_oof
    temp_test = 0.5 * gru_test + 0.5 * cnn_test

    # Target-recall threshold calibration (picked strictly on 700-clip OOF!)
    thr_r85 = _find_threshold_for_recall(y_tr, ens_oof, 0.85)
    thr_r90 = _find_threshold_for_recall(y_tr, ens_oof, 0.90)

    results = {
        "train_clips": int(len(train_idx)),
        "locked_test_clips": int(len(test_idx)),
        "scene_mix": {k: dict(v) for k, v in scene_counts.items()},
        "light_mix": {k: dict(v) for k, v in light_counts.items()},
        "models": {
            "linear_pool_both": {"cv_train": _summarize(y_tr, lin_oof), "locked_test": _summarize(y_te, lin_test)},
            "temporal_bigru_attn": {"cv_train": _summarize(y_tr, gru_oof), "locked_test": _summarize(y_te, gru_test)},
            "temporal_conv1d": {"cv_train": _summarize(y_tr, cnn_oof), "locked_test": _summarize(y_te, cnn_test)},
            "temporal_avg_gru_cnn": {"cv_train": _summarize(y_tr, temp_oof), "locked_test": _summarize(y_te, temp_test)},
            "ensemble_lin_gru_cnn": {
                "cv_train": _summarize(y_tr, ens_oof),
                "locked_test_at_0.50": _summarize(y_te, ens_test, 0.50),
                "locked_test_target_R85": _summarize(y_te, ens_test, thr_r85),
                "locked_test_target_R90": _summarize(y_te, ens_test, thr_r90),
            },
        },
    }

    # 3. Per-scene breakdown on 700-clip OOF (reliable sample size per scene)
    per_scene = {}
    for sc in sorted(scene_counts.keys()):
        mask = np.array([(meta.get(clip_ids[i], {}).get("scene") or "Unknown") == sc for i in train_idx])
        if mask.sum() >= 20:
            per_scene[sc] = _summarize(y_tr[mask], ens_oof[mask], 0.50)
    results["oof_per_scene_ensemble"] = per_scene

    # 4. Worst FP & FN on locked 100-clip test set (error analysis)
    te_ids = clip_ids[test_idx]
    errors_fp = []
    errors_fn = []
    for cid, yt, pr in zip(te_ids, y_te, ens_test):
        m = meta.get(cid, {})
        rec = {
            "clip_id": cid,
            "prob": round(float(pr), 3),
            "scene": m.get("scene"),
            "light": m.get("light_conditions"),
            "weather": m.get("weather"),
            "event_t": m.get("time_of_event"),
        }
        if yt == 0 and pr >= 0.5:
            errors_fp.append(rec)
        elif yt == 1 and pr < 0.5:
            errors_fn.append(rec)
    errors_fp.sort(key=lambda r: r["prob"], reverse=True)
    errors_fn.sort(key=lambda r: r["prob"])
    results["locked_test_worst_fp"] = errors_fp[:8]
    results["locked_test_worst_fn"] = errors_fn[:8]

    REPORT_PATH.write_text(json.dumps(results, indent=2), encoding="utf-8")

    print("\n=== Locked 100-Clip Test Comparison (Zero Leakage) ===")
    for name, m in [
        ("Linear pool (both)", results["models"]["linear_pool_both"]["locked_test"]),
        ("Temporal BiGRU+Attn", results["models"]["temporal_bigru_attn"]["locked_test"]),
        ("Temporal Conv1D", results["models"]["temporal_conv1d"]["locked_test"]),
        ("Temporal Avg (GRU+CNN)", results["models"]["temporal_avg_gru_cnn"]["locked_test"]),
        ("Ensemble (Lin+GRU+CNN)", results["models"]["ensemble_lin_gru_cnn"]["locked_test_at_0.50"]),
        (f"Ensemble @R85 (thr={thr_r85:.2f})", results["models"]["ensemble_lin_gru_cnn"]["locked_test_target_R85"]),
        (f"Ensemble @R90 (thr={thr_r90:.2f})", results["models"]["ensemble_lin_gru_cnn"]["locked_test_target_R90"]),
    ]:
        print(f"  {name:<28} Acc={m['accuracy']*100:5.2f}%  AUC={m['roc_auc']:.4f}  F1={m['f1']:.4f}  P={m['precision']:.4f}  R={m['recall']:.4f}  (TP={m['tp']} TN={m['tn']} FP={m['fp']} FN={m['fn']})")

    print("\n=== Per-Scene 700-Clip OOF Breakdown (Ensemble) ===")
    for sc, m in per_scene.items():
        print(f"  {sc:<12} n={m['tp']+m['tn']+m['fp']+m['fn']:>3}  Acc={m['accuracy']*100:5.2f}%  AUC={m['roc_auc']}  F1={m['f1']:.4f}")

    print(f"\nSaved full report (incl. worst FP/FN) -> {REPORT_PATH}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
