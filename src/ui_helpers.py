
import json
import math
import os
import subprocess
import textwrap
from pathlib import Path

import streamlit as st
from ultralytics import YOLO

from src.risk_engine import assess_risk, assess_event_risk
from src.trajectory_analysis import analyze_trajectories
from src.interaction_analysis import analyze_interactions
from src.event_aggregation import aggregate_interaction_events
from src.reporting import create_incident_report
from src.pdf_report import create_interaction_pdf
from src.video_processor import (
    track_video,
    save_frame,
    inspect_video,
    create_event_clip,
    extract_and_annotate_event_evidence,
)
import sys
from src.alert_dispatcher import (
    format_emergency_sms,
    dispatch_sms,
    log_sms_dispatch,
)
from src.incident_pipeline import run_automated_incident_pipeline
from src.overview_page import render_project_overview_page
from src.welcome_page import render_welcome_page
from src.gemini_service import (
    get_gemini_api_key,
    test_gemini_connection,
    generate_gemini_triage_analysis,
)
from src.ui_icons import get_svg_icon




OUTPUT_DIR = Path("outputs")
EVIDENCE_DIR = OUTPUT_DIR / "evidence"
INCIDENT_LOG = OUTPUT_DIR / "incidents.jsonl"
NOTIFICATION_LOG = OUTPUT_DIR / "authority_notifications.jsonl"
REVIEW_LOG = OUTPUT_DIR / "interaction_reviews.jsonl"
SMS_LOG = OUTPUT_DIR / "sms_dispatches.jsonl"
VIDEO_PATH = Path("data/videos/normal.mp4")
EVIDENCE_PATH = EVIDENCE_DIR / "test_frame.png"
from src.config import load_config
_APP_CFG = load_config()
MODEL_PATH = Path(_APP_CFG.get("vision", {}).get("model_weights", "yolo11n.pt"))


@st.cache_data(ttl=6)
def read_sms_log():
    dispatches = []
    if SMS_LOG.exists():
        with SMS_LOG.open("r", encoding="utf-8") as file:
            for line in file:
                try:
                    dispatches.append(json.loads(line))
                except json.JSONDecodeError:
                    continue
    return dispatches


@st.cache_resource
def load_model():
    return YOLO(str(MODEL_PATH))


@st.cache_data(ttl=6)
def read_reports():
    try:
        from src.db import query_incidents_from_db
        db_reports = query_incidents_from_db(db_path=OUTPUT_DIR / "motionguard.db", limit=500)
        if db_reports:
            return db_reports
    except Exception:
        pass
    reports = []
    if INCIDENT_LOG.exists():
        with INCIDENT_LOG.open("r", encoding="utf-8") as file:
            for line in file:
                try:
                    reports.append(json.loads(line))
                except json.JSONDecodeError:
                    continue
    return reports



@st.cache_data(ttl=6)
def read_notification_log():
    notifications = []

    if NOTIFICATION_LOG.exists():
        with NOTIFICATION_LOG.open("r", encoding="utf-8") as file:
            for line in file:
                try:
                    notifications.append(json.loads(line))
                except json.JSONDecodeError:
                    continue

    return notifications




@st.cache_data(ttl=6)
def read_review_log():
    reviews = []

    if REVIEW_LOG.exists():
        with REVIEW_LOG.open("r", encoding="utf-8") as file:
            for line in file:
                try:
                    reviews.append(json.loads(line))
                except json.JSONDecodeError:
                    continue

    return reviews




def record_review(event_id, decision, reviewed_by="Demo operator"):
    REVIEW_LOG.parent.mkdir(parents=True, exist_ok=True)

    review = {
        "event_id": event_id,
        "decision": decision,
        "reviewed_by": reviewed_by,
        "reviewed_at": __import__("datetime").datetime.now().astimezone().isoformat(),
    }

    with REVIEW_LOG.open("a", encoding="utf-8") as file:
        file.write(json.dumps(review) + "\n")

    if hasattr(st, "cache_data"):
        st.cache_data.clear()

    return review





def record_notification(event, authority, submitted_by="Demo operator"):
    NOTIFICATION_LOG.parent.mkdir(parents=True, exist_ok=True)

    notification = {
        "notification_id": f"MG-NOTICE-{event.get('event_id', 'UNKNOWN')}",
        "event_id": event.get("event_id", "Unknown event"),
        "authority": authority,
        "submitted_by": submitted_by,
        "submitted_at": __import__("datetime").datetime.now().astimezone().isoformat(),
        "status": "SUBMITTED_SIMULATED",
        "report": {
            "track_ids": event.get("track_ids", []),
            "timestamp_seconds": event.get("evidence_timestamp_seconds"),
            "finding": event.get("finding", "Not specified"),
            "confidence": event.get("confidence", "Not specified"),
            "minimum_distance_px": event.get("minimum_distance_px"),
            "peak_closing_speed_px_per_second": event.get(
                "peak_closing_speed_px_per_second"
            ),
            "limitations": event.get("limitations", []),
        },
    }

    with NOTIFICATION_LOG.open("a", encoding="utf-8") as file:
        file.write(json.dumps(notification) + "\n")

    if hasattr(st, "cache_data"):
        st.cache_data.clear()

    return notification



INTERACTION_EVENTS_PATH = OUTPUT_DIR / "interaction_events.jsonl"
INTERACTION_EVIDENCE_DIR = OUTPUT_DIR / "evidence"


def read_interaction_events():
    """Retrieve interaction events generated from the uploaded video in the active session."""
    return st.session_state.get("interaction_events", [])


def get_event_evidence_image(event, active_video=None, trajectory_records=None):
    """
    Retrieve or dynamically extract high-fidelity, annotated visual evidence
    for an event from the active video footage.
    """
    if not event:
        return None
    event_id = event.get("event_id", "EVENT")
    ts = event.get("evidence_timestamp_seconds")
    if ts is None:
        ts = event.get("minimum_distance_timestamp_seconds", event.get("start_seconds", 0.0))
    ts_key = int(round(float(ts) * 100))

    # Determine active video source
    video_to_use = None
    candidates = [
        active_video,
        st.session_state.get("uploaded_video_path"),
        st.session_state.get("active_sample_video"),
        st.session_state.get("processed_video"),
    ]
    for cand in candidates:
        if cand and Path(cand).is_file():
            video_to_use = str(cand)
            break

    # Scoped target path based on active video stem to avoid cross-video cache collisions
    video_prefix = Path(video_to_use).stem if video_to_use else "feed"
    target_evidence_path = EVIDENCE_DIR / f"{video_prefix}_{event_id}_ts{ts_key}_evidence.jpg"

    if target_evidence_path.is_file():
        return str(target_evidence_path)

    # Dynamic extraction from active video
    if video_to_use:
        records = trajectory_records or st.session_state.get("trajectory_records")
        if not records:
            for traj_candidate in [
                OUTPUT_DIR / "uploaded_trajectories.jsonl",
                OUTPUT_DIR / "trajectories_trails_test.jsonl",
            ]:
                if traj_candidate.is_file():
                    try:
                        loaded = []
                        with traj_candidate.open("r", encoding="utf-8") as f:
                            for line in f:
                                if line.strip():
                                    loaded.append(json.loads(line))
                        if loaded:
                            records = loaded
                            break
                    except Exception:
                        pass

        try:
            generated = extract_and_annotate_event_evidence(
                video_path=video_to_use,
                event=event,
                trajectory_records=records,
                output_path=target_evidence_path,
            )
            if Path(generated).is_file():
                return str(generated)
        except Exception:
            pass

    # Check fallbacks
    for fallback in [
        EVIDENCE_DIR / f"{event_id}_evidence.jpg",
        EVIDENCE_DIR / f"{event_id}_evidence.png",
        INTERACTION_EVIDENCE_DIR / f"{event_id}.jpg",
        EVIDENCE_PATH,
    ]:
        if fallback.is_file():
            return str(fallback)

    return None


# Inject custom CSS for Tactical Mission Control / Cybernetic SOC Workstation
st.html(
    """
    <style>
    @import url('https://fonts.googleapis.com/css2?family=Fira+Code:wght@400;500;600;700&family=Fira+Sans:wght@300;400;500;600;700;800&display=swap');

    :root {
        --mg-canvas: #080c16;
        --mg-surface-1: #0d1322;
        --mg-surface-2: #131b2e;
        --mg-surface-3: #1a243d;
        --mg-border: rgba(255, 255, 255, 0.08);
        --mg-border-cyan: rgba(56, 189, 248, 0.35);
        --mg-cyan: #38bdf8;
        --mg-emerald: #10b981;
        --mg-amber: #f59e0b;
        --mg-red: #ef4444;
    }

    html, body, [data-testid="stAppViewContainer"], .main {
        background-color: var(--mg-canvas) !important;
        color: #f8fafc !important;
        font-family: 'Fira Sans', -apple-system, BlinkMacSystemFont, 'Segoe UI', Roboto, sans-serif !important;
    }

    /* Custom Browser Surfaces */
    ::-webkit-scrollbar {
        width: 8px;
        height: 8px;
    }
    ::-webkit-scrollbar-track {
        background: #080c16;
    }
    ::-webkit-scrollbar-thumb {
        background: rgba(255, 255, 255, 0.16);
        border-radius: 4px;
    }
    ::-webkit-scrollbar-thumb:hover {
        background: rgba(56, 189, 248, 0.45);
    }
    ::selection {
        background: rgba(56, 189, 248, 0.28);
        color: #ffffff;
    }
    :focus-visible {
        outline: 2px solid #38bdf8 !important;
        outline-offset: 2px !important;
    }

    /* Monospace Telemetry Numbers */
    code, kbd, samp, pre, [data-testid="stMetricValue"] {
        font-family: 'JetBrains Mono', monospace !important;
    }

    /* Fluid Responsive Dashboard Layout */
    .main .block-container {
        padding-top: 1.2rem !important;
        padding-bottom: 2.2rem !important;
        padding-left: clamp(1rem, 2.5vw, 3rem) !important;
        padding-right: clamp(1rem, 2.5vw, 3rem) !important;
        max-width: 1480px;
    }

    /* Hero Brand Banner */
    .hero-banner {
        background: radial-gradient(circle at 10% 20%, rgba(14, 116, 144, 0.30) 0%, rgba(13, 19, 34, 0.95) 85%),
                    linear-gradient(135deg, rgba(15, 23, 42, 0.85), rgba(8, 12, 22, 0.98));
        border: 1px solid var(--mg-border-cyan);
        border-radius: 14px;
        padding: 24px 28px;
        margin-bottom: 22px;
        box-shadow: 0 16px 36px rgba(0, 0, 0, 0.55);
        position: relative;
        overflow: hidden;
    }
    .hero-banner::after {
        content: '';
        position: absolute;
        top: 0; left: 0; right: 0; height: 2px;
        background: linear-gradient(90deg, #38bdf8 0%, #818cf8 40%, #10b981 75%, #ef4444 100%);
    }
    .hero-title {
        font-size: 2.10rem;
        font-weight: 800;
        letter-spacing: -0.03em;
        color: #ffffff;
        margin: 0;
        display: flex;
        align-items: center;
        gap: 12px;
    }
    .hero-badge {
        display: inline-flex;
        align-items: center;
        gap: 6px;
        background: rgba(56, 189, 248, 0.12);
        border: 1px solid rgba(56, 189, 248, 0.35);
        padding: 3px 10px;
        border-radius: 999px;
        font-size: 0.72rem;
        font-weight: 700;
        color: #38bdf8;
        letter-spacing: 0.08em;
        text-transform: uppercase;
        font-family: 'JetBrains Mono', monospace;
    }
    .hero-sub {
        color: #94a3b8;
        font-size: 0.92rem;
        margin: 6px 0 0 0;
        line-height: 1.5;
    }

    /* KPI Grid Responsive Fluid Layout */
    .kpi-grid {
        display: grid;
        grid-template-columns: repeat(auto-fit, minmax(220px, 1fr));
        gap: 14px;
        margin-bottom: 22px;
    }
    @media (max-width: 640px) {
        .kpi-grid { grid-template-columns: 1fr !important; }
        .hero-title { font-size: 1.45rem !important; }
        .hero-banner { padding: 14px 16px !important; }
    }

    /* Tactical KPI Cards */
    .kpi-card {
        background: linear-gradient(145deg, rgba(19, 27, 46, 0.75), rgba(11, 15, 25, 0.92));
        border: 1px solid var(--mg-border);
        border-radius: 12px;
        padding: 16px 20px;
        position: relative;
        box-shadow: 0 6px 20px rgba(0, 0, 0, 0.35);
        transition: transform 0.22s ease, border-color 0.22s ease, box-shadow 0.22s ease;
        overflow: hidden;
    }
    .kpi-card:hover {
        border-color: rgba(56, 189, 248, 0.45);
        transform: translateY(-2px);
        box-shadow: 0 10px 28px rgba(0, 0, 0, 0.5), 0 0 16px rgba(56, 189, 248, 0.12);
    }
    .kpi-card::before {
        content: '';
        position: absolute;
        top: 0; left: 0; right: 0; height: 1px;
        background: linear-gradient(90deg, transparent, rgba(255, 255, 255, 0.15), transparent);
    }
    .kpi-label {
        font-size: 0.74rem;
        font-weight: 700;
        text-transform: uppercase;
        letter-spacing: 0.08em;
        color: #94a3b8;
        margin-bottom: 6px;
        display: flex;
        align-items: center;
        gap: 6px;
    }
    .kpi-value {
        font-size: 1.85rem;
        font-weight: 800;
        color: #f8fafc;
        line-height: 1.15;
        margin-bottom: 4px;
        font-family: 'JetBrains Mono', monospace;
    }
    .kpi-caption {
        font-size: 0.74rem;
        color: #64748b;
    }
    .badge-pill {
        display: inline-block;
        background: rgba(56, 189, 248, 0.1);
        border: 1px solid rgba(56, 189, 248, 0.25);
        color: #7dd3fc;
        padding: 4px 10px;
        border-radius: 999px;
        font-size: 0.76rem;
        font-weight: 600;
        margin-right: 6px;
        margin-bottom: 6px;
    }

    /* Responsive Video & Image Elements */
    video, img {
        max-width: 100% !important;
        height: auto !important;
        border-radius: 8px;
    }

    /* Navigation Tabs */
    .stTabs [data-baseweb="tab-list"] {
        gap: 6px;
        background: rgba(13, 19, 34, 0.85);
        padding: 6px;
        border-radius: 10px;
        border: 1px solid rgba(255, 255, 255, 0.07);
    }
    .stTabs [data-baseweb="tab"] {
        padding: 9px 18px;
        border-radius: 7px;
        font-weight: 600;
        font-size: clamp(0.78rem, 1.05vw, 0.92rem);
        color: #94a3b8;
        border: none !important;
        transition: all 0.2s ease;
    }
    .stTabs [data-baseweb="tab"]:hover {
        color: #f1f5f9;
        background: rgba(255, 255, 255, 0.05);
    }
    .stTabs [aria-selected="true"] {
        background: linear-gradient(135deg, rgba(56, 189, 248, 0.20), rgba(14, 165, 233, 0.14)) !important;
        color: #38bdf8 !important;
        border: 1px solid rgba(56, 189, 248, 0.45) !important;
        box-shadow: 0 0 14px rgba(56, 189, 248, 0.18);
    }

    /* Streamlit Buttons */
    button[kind="primary"] {
        background: linear-gradient(135deg, #ef4444, #dc2626) !important;
        border: 1px solid rgba(239, 68, 68, 0.6) !important;
        font-weight: 700 !important;
        letter-spacing: 0.02em !important;
        box-shadow: 0 4px 14px rgba(239, 68, 68, 0.35) !important;
        transition: transform 0.18s ease, box-shadow 0.18s ease !important;
        border-radius: 8px !important;
    }
    button[kind="primary"]:hover {
        transform: translateY(-1px) !important;
        box-shadow: 0 6px 20px rgba(239, 68, 68, 0.5) !important;
    }
    button[kind="secondary"], .stButton button:not([kind="primary"]) {
        background: rgba(17, 24, 39, 0.8) !important;
        border: 1px solid rgba(255, 255, 255, 0.12) !important;
        color: #e2e8f0 !important;
        border-radius: 8px !important;
        transition: all 0.18s ease !important;
    }
    button[kind="secondary"]:hover, .stButton button:not([kind="primary"]):hover {
        border-color: rgba(56, 189, 248, 0.45) !important;
        color: #ffffff !important;
        background: rgba(30, 41, 59, 0.7) !important;
    }

    /* Streamlit Sidebar Overrides */
    section[data-testid="stSidebar"] {
        background-color: #0a0e1a !important;
        border-right: 1px solid rgba(255, 255, 255, 0.07) !important;
    }

    /* Dataframe & Tables */
    [data-testid="stDataFrame"], table {
        border-radius: 8px;
        overflow: hidden;
    }
    </style>
    """
)


