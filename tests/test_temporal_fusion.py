"""
Unit tests for temporal persistence (k-of-n) and fused dispatch/ranking policy
in src/risk_engine.py.
"""

from src.risk_engine import (
    assess_fused_dispatch_and_rank,
    evaluate_temporal_persistence,
    rank_review_queue,
)


def _collision_event(event_id="EVT-1"):
    return {
        "event_id": event_id,
        "peak_bbox_iou": 0.22,
        "contact_frame_count": 4,
        "detection_count": 6,
        "duration_seconds": 0.5,
        "peak_closing_speed_px_per_second": 45.0,
        "minimum_distance_px": 12.0,
        "post_impact_signals": ["SUDDEN_DECELERATION"],
    }


def _benign_event(event_id="EVT-2"):
    return {
        "event_id": event_id,
        "peak_bbox_iou": 0.0,
        "contact_frame_count": 0,
        "detection_count": 3,
        "duration_seconds": 0.4,
        "peak_closing_speed_px_per_second": 10.0,
        "minimum_distance_px": 95.0,
        "post_impact_signals": [],
    }


def test_single_frame_spike_is_suppressed():
    # Like CCTV2.mp4: single 0.737 spike surrounded by calm frames
    res = evaluate_temporal_persistence([0.737, 0.18, 0.19, 0.21], threshold=0.5, min_k=2, window_n=3)
    assert res["persistent"] is False
    assert res["max_k_in_n"] == 1
    assert res["peak_score"] == 0.737


def test_sustained_elevation_triggers_persistence():
    res = evaluate_temporal_persistence([0.20, 0.62, 0.45, 0.71, 0.30], threshold=0.5, min_k=2, window_n=3)
    assert res["persistent"] is True
    assert res["max_k_in_n"] == 2


def test_moving_avg_gate_enforced():
    # 2 hits of 0.52 with 0.0 gives avg 0.347 < 0.45
    res = evaluate_temporal_persistence([0.52, 0.0, 0.52], threshold=0.5, min_k=2, window_n=3, min_moving_avg=0.45)
    assert res["persistent"] is False


def test_dispatch_requires_both_physics_and_visual_persistence():
    ev = _collision_event()
    # Physics OK, visual single spike -> NO dispatch
    r1 = assess_fused_dispatch_and_rank(ev, visual_scores=[0.80, 0.15, 0.12])
    assert r1["physics_gate"] is True
    assert r1["visual_persistent"] is False
    assert r1["dispatch_eligible"] is False

    # Physics OK, visual sustained -> DISPATCH
    r2 = assess_fused_dispatch_and_rank(ev, visual_scores=[0.65, 0.72, 0.20])
    assert r2["physics_gate"] is True
    assert r2["visual_persistent"] is True
    assert r2["dispatch_eligible"] is True

    # Physics FAIL, visual sustained -> NO dispatch, but high queue rank score
    r3 = assess_fused_dispatch_and_rank(_benign_event(), visual_scores=[0.85, 0.88, 0.90])
    assert r3["physics_gate"] is False
    assert r3["dispatch_eligible"] is False
    assert r3["queue_rank_score"] > 0.85


def test_fallback_to_physics_when_no_visual_scores():
    r = assess_fused_dispatch_and_rank(_collision_event(), visual_scores=None)
    assert r["dispatch_eligible"] is True
    assert r["visual_persistent"] is None


def test_rank_review_queue_orders_by_visual_score():
    events = [_benign_event("LOW"), _collision_event("MED"), _benign_event("HIGH")]
    scores = {
        "LOW": [0.1, 0.15, 0.12],
        "MED": [0.55, 0.60, 0.50],
        "HIGH": [0.85, 0.90, 0.80],
    }
    ranked = rank_review_queue(events, visual_scores_by_id=scores)
    assert [r["event_id"] for r in ranked] == ["HIGH", "MED", "LOW"]
