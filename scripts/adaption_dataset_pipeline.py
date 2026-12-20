"""
Export MotionGuard incidents into an Adaption Labs-ready CSV dataset,
and optionally test connectivity or upload the dataset.

Usage:
    python scripts/adaption_dataset_pipeline.py
    python scripts/adaption_dataset_pipeline.py --check
    python scripts/adaption_dataset_pipeline.py --upload
"""

import argparse
import json
import sys
from pathlib import Path
from typing import Dict, List

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from src.adaption_service import (
    build_forensic_training_row,
    export_incidents_csv_for_adaption,
    test_adaption_connection,
    upload_dataset_for_adaption,
)
from src.db import DEFAULT_DB_PATH, get_connection


def _seed_sample_rows() -> List[Dict[str, str]]:
    """Representative seed episodes when outputs/motionguard.db has no logged incidents yet."""
    samples = [
        (
            {
                "event_id": "SEED-CRASH-001",
                "timestamp_seconds": 5.50,
                "vehicle_classes": ["car", "car"],
                "minimum_distance_px": 14.2,
                "peak_closing_speed_px_per_second": 68.4,
                "optical_tau_ttc_seconds": 0.42,
                "peak_bbox_iou": 0.21,
                "contact_frame_count": 6,
                "post_impact_signals": ["SUDDEN_DECELERATION"],
                "zone": "REGULAR_LANE",
            },
            {
                "threat_score": 92,
                "threat_level": "CRITICAL",
                "event_status": "CONFIRMED_COLLISION",
                "reasons": ["Persistent bbox IoU >= 0.05", "Post-impact deceleration detected"],
            },
            "RESOLVED",
            "Verified rear-end contact sequence in dashcam demo.",
        ),
        (
            {
                "event_id": "SEED-MERGE-002",
                "timestamp_seconds": 6.60,
                "vehicle_classes": ["car", "truck"],
                "minimum_distance_px": 54.0,
                "peak_closing_speed_px_per_second": 18.5,
                "optical_tau_ttc_seconds": 2.90,
                "peak_bbox_iou": 0.0,
                "contact_frame_count": 0,
                "post_impact_signals": [],
                "zone": "MERGE_ZONE",
            },
            {
                "threat_score": 32,
                "threat_level": "LOW",
                "event_status": "CANDIDATE_MONITORING",
                "reasons": ["Routine close merge without overlap"],
            },
            "RESOLVED",
            "False positive triage note: routine lane merge, no physical contact.",
        ),
        (
            {
                "event_id": "SEED-NEARMISS-003",
                "timestamp_seconds": 15.40,
                "vehicle_classes": ["motorcycle", "car"],
                "minimum_distance_px": 26.8,
                "peak_closing_speed_px_per_second": 41.2,
                "optical_tau_ttc_seconds": 0.88,
                "peak_bbox_iou": 0.02,
                "contact_frame_count": 0,
                "post_impact_signals": [],
                "zone": "REGULAR_LANE",
            },
            {
                "threat_score": 58,
                "threat_level": "MODERATE",
                "event_status": "NEAR_MISS",
                "reasons": ["Low optical TTC closure without sustained contact"],
            },
            "UNDER REVIEW",
            "Close passing maneuver; retain for safety heatmap telemetry.",
        ),
    ]
    return [
        build_forensic_training_row(ev, risk, review_status=status, notes=notes)
        for ev, risk, status, notes in samples
    ]


def load_rows_from_db(db_path: Path) -> List[Dict[str, str]]:
    """Read incidents from MotionGuard's SQLite DB and format them for Adaption."""
    if not db_path.is_file():
        return []
    conn = get_connection(db_path)
    try:
        cur = conn.execute("SELECT * FROM incidents ORDER BY created_at_utc DESC")
        rows = []
        for rec in cur.fetchall():
            d = dict(rec)
            reasons = []
            if d.get("reasons_json"):
                try:
                    reasons = json.loads(d["reasons_json"])
                except json.JSONDecodeError:
                    reasons = []
            event = {
                "event_id": d.get("incident_id"),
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
            rows.append(
                build_forensic_training_row(
                    event,
                    risk,
                    review_status=d.get("review_status"),
                    notes=d.get("notes"),
                )
            )
        return rows
    except Exception:
        return []
    finally:
        conn.close()


def _edge_case_rows() -> List[Dict[str, str]]:
    """Curated, physics-grounded edge-case scenarios covering MotionGuard failure modes and classes."""
    edge_cases = [
        (
            {
                "event_id": "EDGE-OCCLUSION-001",
                "timestamp_seconds": 12.15,
                "vehicle_classes": ["bus", "car"],
                "minimum_distance_px": 18.0,
                "peak_closing_speed_px_per_second": 9.4,
                "optical_tau_ttc_seconds": 4.80,
                "peak_bbox_iou": 0.14,
                "contact_frame_count": 3,
                "post_impact_signals": [],
                "zone": "REGULAR_LANE",
            },
            {
                "threat_score": 44,
                "threat_level": "MODERATE",
                "event_status": "CANDIDATE_MONITORING",
                "reasons": ["Bbox overlap detected", "No post-impact deceleration; possible depth occlusion"],
            },
            "RESOLVED",
            "False positive: perspective depth occlusion as car passed behind bus in adjacent lane.",
        ),
        (
            {
                "event_id": "EDGE-SHOULDER-002",
                "timestamp_seconds": 31.80,
                "vehicle_classes": ["car"],
                "minimum_distance_px": 0.0,
                "peak_closing_speed_px_per_second": 0.0,
                "optical_tau_ttc_seconds": None,
                "peak_bbox_iou": 0.0,
                "contact_frame_count": 0,
                "post_impact_signals": ["STATIONARY_OBSTRUCTION"],
                "zone": "SHOULDER",
            },
            {
                "threat_score": 68,
                "threat_level": "HIGH",
                "event_status": "STATIONARY_VEHICLE",
                "reasons": ["Vehicle stationary > 2.0s in breakdown shoulder"],
            },
            "UNDER REVIEW",
            "Disabled vehicle on shoulder; dispatch patrol/tow hazard alert rather than EMS Priority 1.",
        ),
        (
            {
                "event_id": "EDGE-REAREND-003",
                "timestamp_seconds": 47.05,
                "vehicle_classes": ["car", "truck"],
                "minimum_distance_px": 6.5,
                "peak_closing_speed_px_per_second": 84.6,
                "optical_tau_ttc_seconds": 0.31,
                "peak_bbox_iou": 0.27,
                "contact_frame_count": 8,
                "post_impact_signals": ["SUDDEN_DECELERATION"],
                "zone": "REGULAR_LANE",
            },
            {
                "threat_score": 96,
                "threat_level": "CRITICAL",
                "event_status": "CONFIRMED_COLLISION",
                "reasons": ["Sustained bbox IoU >= 0.05", "High closing speed and post-impact halt"],
            },
            "RESOLVED",
            "Confirmed high-severity rear-end impact against stopped heavy vehicle.",
        ),
        (
            {
                "event_id": "EDGE-MERGE-SAFE-004",
                "timestamp_seconds": 19.40,
                "vehicle_classes": ["car", "car"],
                "minimum_distance_px": 39.2,
                "peak_closing_speed_px_per_second": 16.0,
                "optical_tau_ttc_seconds": 2.45,
                "peak_bbox_iou": 0.0,
                "contact_frame_count": 0,
                "post_impact_signals": [],
                "zone": "MERGE_ZONE",
            },
            {
                "threat_score": 28,
                "threat_level": "LOW",
                "event_status": "CANDIDATE_MONITORING",
                "reasons": ["Merge-zone threshold modulation applied", "No overlap detected"],
            },
            "RESOLVED",
            "Nominal zipper merge; suppress responder alert.",
        ),
        (
            {
                "event_id": "EDGE-MOTO-SPLIT-005",
                "timestamp_seconds": 54.30,
                "vehicle_classes": ["motorcycle", "car"],
                "minimum_distance_px": 15.8,
                "peak_closing_speed_px_per_second": 46.5,
                "optical_tau_ttc_seconds": 0.64,
                "peak_bbox_iou": 0.04,
                "contact_frame_count": 1,
                "post_impact_signals": [],
                "zone": "REGULAR_LANE",
            },
            {
                "threat_score": 61,
                "threat_level": "MODERATE",
                "event_status": "NEAR_MISS",
                "reasons": ["Rapid optical scale TTC closure", "Below sustained contact IoU threshold"],
            },
            "UNDER REVIEW",
            "Close lane-splitting pass by motorcycle; log as near-miss telemetry.",
        ),
        (
            {
                "event_id": "EDGE-SIDESWIPE-006",
                "timestamp_seconds": 62.70,
                "vehicle_classes": ["car", "car"],
                "minimum_distance_px": 9.1,
                "peak_closing_speed_px_per_second": 34.8,
                "optical_tau_ttc_seconds": 0.72,
                "peak_bbox_iou": 0.11,
                "contact_frame_count": 4,
                "post_impact_signals": ["SUDDEN_DECELERATION"],
                "zone": "MERGE_ZONE",
            },
            {
                "threat_score": 83,
                "threat_level": "HIGH",
                "event_status": "CONFIRMED_COLLISION",
                "reasons": ["Persistent lateral bbox overlap in merge zone", "Post-impact deceleration"],
            },
            "RESOLVED",
            "Lateral sideswipe during unsafe lane change at on-ramp merge.",
        ),
        (
            {
                "event_id": "EDGE-CHAIN-007",
                "timestamp_seconds": 78.10,
                "vehicle_classes": ["car", "car", "truck"],
                "minimum_distance_px": 4.2,
                "peak_closing_speed_px_per_second": 52.3,
                "optical_tau_ttc_seconds": 0.49,
                "peak_bbox_iou": 0.31,
                "contact_frame_count": 11,
                "post_impact_signals": ["SUDDEN_DECELERATION", "STATIONARY_OBSTRUCTION"],
                "zone": "REGULAR_LANE",
            },
            {
                "threat_score": 98,
                "threat_level": "CRITICAL",
                "event_status": "CONFIRMED_COLLISION",
                "reasons": ["Multi-vehicle sustained overlap", "Secondary halt obstructing active lane"],
            },
            "RESOLVED",
            "Multi-vehicle pileup blocking lane; escalate immediately to EMS and traffic control.",
        ),
        (
            {
                "event_id": "EDGE-GLARE-FRAG-008",
                "timestamp_seconds": 91.50,
                "vehicle_classes": ["car"],
                "minimum_distance_px": 72.0,
                "peak_closing_speed_px_per_second": 11.2,
                "optical_tau_ttc_seconds": 3.85,
                "peak_bbox_iou": 0.0,
                "contact_frame_count": 0,
                "post_impact_signals": [],
                "zone": "REGULAR_LANE",
            },
            {
                "threat_score": 19,
                "threat_level": "LOW",
                "event_status": "CANDIDATE_MONITORING",
                "reasons": ["Brief low-confidence track discontinuity under glare"],
            },
            "RESOLVED",
            "Benign candidate pruned; no interaction threat after glare recovery.",
        ),
    ]
    return [
        build_forensic_training_row(ev, risk, review_status=status, notes=notes)
        for ev, risk, status, notes in edge_cases
    ]


def main() -> int:
    parser = argparse.ArgumentParser(description="MotionGuard -> Adaption Labs dataset pipeline")
    parser.add_argument(
        "--output",
        default=str(ROOT / "outputs" / "adaption_forensic_dataset.csv"),
        help="Output CSV path",
    )
    parser.add_argument(
        "--db",
        default=str(ROOT / DEFAULT_DB_PATH),
        help="Path to MotionGuard SQLite database",
    )
    parser.add_argument(
        "--include-edge-cases",
        action="store_true",
        help="Append curated edge-case scenarios (occlusion, shoulder, merge, sideswipe, near-miss)",
    )
    parser.add_argument(
        "--check",
        action="store_true",
        help="Run a read-only Adaption API connectivity check",
    )
    parser.add_argument(
        "--upload",
        action="store_true",
        help="Upload the exported CSV to Adaption Labs (does not launch a paid job)",
    )
    args = parser.parse_args()

    if args.check:
        status = test_adaption_connection()
        print(json.dumps(status, indent=2))
        if status["status"] != "CONNECTED":
            return 1

    rows = load_rows_from_db(Path(args.db))
    source = f"SQLite ({args.db})" if rows else "seed sample episodes (DB empty)"
    if not rows:
        rows = _seed_sample_rows()
    if args.include_edge_cases:
        extra = _edge_case_rows()
        rows = rows + extra
        source = f"{source} + {len(extra)} curated edge cases"

    out_path = export_incidents_csv_for_adaption(rows, args.output)
    print(f"Exported {len(rows)} row(s) from {source} -> {out_path}")

    if args.upload:
        res = upload_dataset_for_adaption(out_path)
        print(json.dumps(res, indent=2))

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
