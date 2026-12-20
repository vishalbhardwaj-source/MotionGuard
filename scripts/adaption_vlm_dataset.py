"""
Build a multimodal JSONL manifest pairing MotionGuard evidence keyframe images
with incident telemetry prompts and adapted forensic completions.

Ready for future fine-tuning of Vision-Language models (e.g., google/gemma-4-31B-it-VLM)
in Adaption Labs once enough image-paired incidents are collected.

Usage:
    python scripts/adaption_vlm_dataset.py
"""

import argparse
import base64
import csv
import json
import sys
from pathlib import Path
from typing import Dict, List, Optional

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from src.adaption_service import build_event_prompt, _build_offline_summary
from src.db import DEFAULT_DB_PATH, get_connection


def _encode_image_data_uri(image_path: Path) -> Optional[str]:
    if not image_path.is_file():
        return None
    suffix = image_path.suffix.lower().lstrip(".")
    mime = "jpeg" if suffix in ("jpg", "jpeg") else suffix
    b64 = base64.b64encode(image_path.read_bytes()).decode("ascii")
    return f"data:image/{mime};base64,{b64}"


def _load_adapted_completions(adapted_csv: Path) -> Dict[str, str]:
    if not adapted_csv.is_file():
        return {}
    mapping: Dict[str, str] = {}
    with adapted_csv.open("r", encoding="utf-8", newline="") as f:
        for row in csv.DictReader(f):
            ev_id = (row.get("event_id") or "").strip()
            comp = (row.get("enhanced_completion") or row.get("response") or "").strip()
            if ev_id and comp:
                mapping[ev_id] = comp
    return mapping


def build_vlm_manifest(
    db_path: Path,
    adapted_csv: Path,
    output_path: Path,
    embed_base64: bool = False,
) -> int:
    completions = _load_adapted_completions(adapted_csv)
    rows: List[Dict[str, object]] = []

    if db_path.is_file():
        conn = get_connection(db_path)
        try:
            cur = conn.execute("SELECT * FROM incidents ORDER BY created_at_utc DESC")
            for rec in cur.fetchall():
                d = dict(rec)
                img_raw = d.get("evidence_image")
                if not img_raw:
                    continue
                img_path = Path(img_raw)
                if not img_path.is_absolute():
                    img_path = ROOT / img_path
                if not img_path.is_file():
                    continue

                ev_id = str(d.get("incident_id") or "")
                reasons = []
                if d.get("reasons_json"):
                    try:
                        reasons = json.loads(d["reasons_json"])
                    except json.JSONDecodeError:
                        reasons = []

                event = {
                    "event_id": ev_id,
                    "timestamp_seconds": d.get("timestamp_seconds"),
                    "vehicle_class": d.get("vehicle_class"),
                    "threat_score": d.get("threat_score"),
                    "threat_level": d.get("threat_level"),
                    "event_status": d.get("event_status"),
                    "reasons": reasons,
                }
                risk = {
                    "threat_score": d.get("threat_score"),
                    "threat_level": d.get("threat_level"),
                    "event_status": d.get("event_status"),
                    "reasons": reasons,
                }
                image_value = (
                    _encode_image_data_uri(img_path)
                    if embed_base64
                    else str(img_path.relative_to(ROOT) if img_path.is_relative_to(ROOT) else img_path)
                )
                rows.append(
                    {
                        "event_id": ev_id,
                        "image": image_value,
                        "prompt": build_event_prompt(event, risk),
                        "response": completions.get(ev_id) or _build_offline_summary(event, risk),
                    }
                )
        finally:
            conn.close()

    output_path.parent.mkdir(parents=True, exist_ok=True)
    with output_path.open("w", encoding="utf-8") as f:
        for row in rows:
            f.write(json.dumps(row) + "\n")
    return len(rows)


def main() -> int:
    parser = argparse.ArgumentParser(description="Build MotionGuard multimodal VLM dataset JSONL")
    parser.add_argument("--db", default=str(ROOT / DEFAULT_DB_PATH))
    parser.add_argument(
        "--adapted-csv",
        default=str(ROOT / "outputs" / "motionguard_forensic_summaries_adapted.csv"),
    )
    parser.add_argument(
        "--output",
        default=str(ROOT / "outputs" / "motionguard_vlm_dataset.jsonl"),
    )
    parser.add_argument(
        "--embed-base64",
        action="store_true",
        help="Embed images as base64 data URIs instead of file paths",
    )
    args = parser.parse_args()

    count = build_vlm_manifest(
        db_path=Path(args.db),
        adapted_csv=Path(args.adapted_csv),
        output_path=Path(args.output),
        embed_base64=args.embed_base64,
    )
    print(f"Built VLM dataset with {count} image-paired incident(s) -> {args.output}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
