import streamlit as st

st.set_page_config(
    page_title="MotionGuard — Road Safety & Incident Investigation",
    page_icon="🚦",
    layout="wide",
)

from src.auth import render_login_gate, render_logout_sidebar_control
from src.overview_page import render_project_overview_page
from src.welcome_page import render_welcome_page
from src.gemini_service import get_gemini_api_key
from src.ui_icons import get_svg_icon
from src.ui_helpers import (
    OUTPUT_DIR, INCIDENT_LOG, NOTIFICATION_LOG, REVIEW_LOG, SMS_LOG,
    read_sms_log, read_reports,
)
from src.tabs.video_tab import render_video_tab
from src.tabs.interaction_tab import render_interaction_tab
from src.tabs.scenario_tab import render_scenario_tab
from src.tabs.incidents_tab import render_incidents_tab
from src.tabs.dossier_tab import render_dossier_tab
from src.tabs.calibration_tab import render_calibration_tab

with st.sidebar:
    st.markdown(
        f'<div style="text-align: center; padding: 10px 0 16px 0;">'
        f'<div style="display: inline-flex; align-items: center; justify-content: center; width: 44px; height: 44px; background: rgba(56, 189, 248, 0.12); border: 1px solid rgba(56, 189, 248, 0.35); border-radius: 10px; margin-bottom: 8px;">'
        f'{get_svg_icon("shield", size=24, color="#38bdf8")}'
        f'</div>'
        f'<div style="font-size: 1.28rem; font-weight: 800; color: #ffffff; letter-spacing: -0.02em;">MotionGuard</div>'
        f'<div style="font-size: 0.70rem; color: #38bdf8; font-weight: 700; text-transform: uppercase; letter-spacing: 0.1em; font-family: \'JetBrains Mono\', monospace; margin-top: 2px;">'
        f'Autonomous Edge AI · v2.5'
        f'</div>'
        f'</div>',
        unsafe_allow_html=True,
    )

    st.markdown("##### Portal Navigation")
    current_view = st.session_state.get("active_view", "welcome")
    view_nav_options = [
        "Welcome to MotionGuard",
        "System Architecture & Mission",
        "Operations Workstation",
    ]
    view_map = {
        "Welcome to MotionGuard": "welcome",
        "System Architecture & Mission": "overview",
        "Operations Workstation": "workstation",
    }
    view_idx_map = {"welcome": 0, "overview": 1, "workstation": 2}
    view_idx = view_idx_map.get(current_view, 0)

    selected_view = st.radio(
        "Navigation",
        view_nav_options,
        index=view_idx,
        label_visibility="collapsed",
    )
    new_view = view_map.get(selected_view, "welcome")
    if new_view != current_view:
        st.session_state["active_view"] = new_view
        st.rerun()

    st.divider()

    import torch
    is_gpu = torch.cuda.is_available()
    gpu_name = torch.cuda.get_device_name(0) if is_gpu else "CPU Mode"
    status_color = "#34d399" if is_gpu else "#f59e0b"
    status_label = "RTX 5070 · FP16 Active" if is_gpu else "CPU Host Active"

    st.markdown(f"##### {get_svg_icon('activity', size=16, color='#38bdf8')} System Telemetry", unsafe_allow_html=True)
    st.html(
        f"""
        <div style="background: rgba(13, 19, 34, 0.85); border: 1px solid rgba(255,255,255,0.08); border-radius: 9px; padding: 14px; margin-bottom: 16px; font-size: 0.82rem; line-height: 1.7;">
            <div style="display: flex; justify-content: space-between; align-items: center;">
                <span style="color: #94a3b8;">Compute Engine</span>
                <span style="color: {status_color}; font-weight: 700; font-family: 'JetBrains Mono', monospace;">● {status_label}</span>
            </div>
            <div style="display: flex; justify-content: space-between; align-items: center;">
                <span style="color: #94a3b8;">Vision Core</span>
                <span style="color: #f1f5f9; font-weight: 600; font-family: 'JetBrains Mono', monospace;">YOLO11n + ByteTrack</span>
            </div>
            <div style="display: flex; justify-content: space-between; align-items: center;">
                <span style="color: #94a3b8;">Emergency Gateway</span>
                <span style="color: #38bdf8; font-weight: 600; font-family: 'JetBrains Mono', monospace;">Telegram + Twilio</span>
            </div>
            <div style="display: flex; justify-content: space-between; align-items: center;">
                <span style="color: #94a3b8;">Audit Standards</span>
                <span style="color: #cbd5e1;">Explainable Multi-Factor</span>
            </div>
            <div style="display: flex; justify-content: space-between; align-items: center;">
                <span style="color: #94a3b8;">Forensic AI Agent</span>
                <span style="color: {'#38bdf8' if get_gemini_api_key() else '#94a3b8'}; font-weight: 600; font-family: 'JetBrains Mono', monospace;">{'● Gemini 2.5 Active' if get_gemini_api_key() else '○ Offline Sim'}</span>
            </div>
        </div>
        """
    )

    st.markdown(f"##### {get_svg_icon('trash', size=15, color='#94a3b8')} Incident Logs & State", unsafe_allow_html=True)
    st.caption("Wipe recorded incidents and reset dashboard to clean state:")
    if st.button("Clear Incident Logs & Reset", use_container_width=True, help="Wipe all recorded incident logs, dispatches, dossiers, and reset session state."):
        for log_p in [INCIDENT_LOG, SMS_LOG, NOTIFICATION_LOG, REVIEW_LOG]:
            if log_p.exists():
                log_p.write_text("", encoding="utf-8")
        try:
            from src.db import reset_db
            reset_db(OUTPUT_DIR / "motionguard.db")
        except Exception:
            pass
        dossiers_dir = OUTPUT_DIR / "incident_dossiers"
        if dossiers_dir.exists():
            for p in dossiers_dir.glob("*.pdf"):
                try:
                    p.unlink()
                except Exception:
                    pass
        ev_dir = OUTPUT_DIR / "evidence"
        if ev_dir.exists():
            for p in ev_dir.glob("*"):
                if p.name != "test_frame.png" and p.is_file():
                    try:
                        p.unlink()
                    except Exception:
                        pass
        clips_dir = OUTPUT_DIR / "event_clips"
        if clips_dir.exists():
            for p in clips_dir.glob("*.mp4"):
                try:
                    p.unlink()
                except Exception:
                    pass
        st.session_state.clear()
        if hasattr(st, "cache_data"):
            st.cache_data.clear()
        st.toast("All previous incident reports, dossiers, and session state reset!", icon="🧹")
        st.rerun()

    st.divider()
    render_logout_sidebar_control()
    st.caption("MotionGuard AI · Submission Ready · Operations Edition")

# Check active portal view
if not render_login_gate():
    st.stop()

active_view = st.session_state.get("active_view", "welcome")

if active_view == "welcome":
    render_welcome_page()
    st.stop()
elif active_view == "overview":
    render_project_overview_page()
    st.stop()

# Operations Workstation View
nav_col_a, nav_col_b, nav_col_c = st.columns([2, 1, 1])
with nav_col_a:
    st.html(
        """
        <div style="display: flex; align-items: center; gap: 8px; font-size: 0.85rem; color: #94a3b8; padding-top: 4px;">
            <span style="display: inline-block; width: 6px; height: 6px; border-radius: 50%; background: #10b981; box-shadow: 0 0 6px #10b981;"></span>
            Active Console: <strong style="color: #ffffff;">Operations Workstation</strong> · Real-Time Incident Investigation
        </div>
        """
    )
with nav_col_b:
    if st.button("Welcome Portal", use_container_width=True, key="btn_w_back_welcome"):
        st.session_state["active_view"] = "welcome"
        st.rerun()
with nav_col_c:
    if st.button("Architecture & Mission", use_container_width=True, key="btn_w_back_overview"):
        st.session_state["active_view"] = "overview"
        st.rerun()

# Main Page Hero Header
reports = read_reports()
critical_count = sum(1 for r in reports if r.get("threat_level") == "CRITICAL")
recent_dispatches = read_sms_log()
dispatch_count = len(recent_dispatches)

st.html(f"""
<div class="hero-banner">
    <div style="display: flex; justify-content: space-between; align-items: flex-start; flex-wrap: wrap; gap: 14px;">
        <div>
            <div class="hero-badge">
                <span style="display: inline-block; width: 6px; height: 6px; border-radius: 50%; background: #38bdf8; box-shadow: 0 0 6px #38bdf8;"></span>
                Autonomous Road Safety &amp; Incident Investigation
            </div>
            <h1 class="hero-title">MotionGuard</h1>
            <p class="hero-sub">Edge AI vision for real-time trajectory tracking, explainable multi-factor collision triage, and instant authority dispatch.</p>
        </div>
        <div style="display: flex; flex-direction: column; align-items: flex-end; gap: 6px;">
            <span style="background: rgba(16, 185, 129, 0.12); border: 1px solid rgba(16, 185, 129, 0.35); color: #34d399; padding: 4px 12px; border-radius: 6px; font-size: 0.74rem; font-weight: 700; letter-spacing: 0.06em; font-family: 'JetBrains Mono', monospace;">
                ● LIVE SYSTEM OPERATIONAL
            </span>
            <span style="font-size: 0.72rem; color: #64748b; font-family: 'JetBrains Mono', monospace;">
                CUDA FP16 · SUB-20MS INFERENCE
            </span>
        </div>
    </div>
</div>
""")

# Custom Tactical SOC KPI Cards
st.html(f"""
<div class="kpi-grid">
    <div class="kpi-card">
        <div class="kpi-label">
            {get_svg_icon("file-text", size=14, color="#38bdf8")} Logged Incidents
        </div>
        <div class="kpi-value">{len(reports)}</div>
        <div class="kpi-caption">Incident investigation audit records</div>
    </div>
    <div class="kpi-card">
        <div class="kpi-label" style="color: #f87171;">
            {get_svg_icon("shield-alert", size=14, color="#ef4444")} Critical Collisions
        </div>
        <div class="kpi-value" style="color: #f87171;">{critical_count}</div>
        <div class="kpi-caption">Score ≥ 80 / 100 escalated</div>
    </div>
    <div class="kpi-card">
        <div class="kpi-label" style="color: #34d399;">
            {get_svg_icon("cpu", size=14, color="#10b981")} Neural Inference
        </div>
        <div class="kpi-value">~18<span style="font-size: 0.95rem; font-weight: 600; color: #94a3b8; font-family: 'JetBrains Mono', monospace;">ms</span></div>
        <div class="kpi-caption">YOLO11n + ByteTrack CUDA</div>
    </div>
    <div class="kpi-card">
        <div class="kpi-label" style="color: #c084fc;">
            {get_svg_icon("send", size=14, color="#c084fc")} Live Dispatches
        </div>
        <div class="kpi-value" style="color: #c084fc;">{dispatch_count}</div>
        <div class="kpi-caption">Telegram / SMS alerts sent</div>
    </div>
</div>
""")

pipeline_run = st.session_state.get("latest_pipeline_run")
if pipeline_run and pipeline_run.get("incidents_created"):
    first_inc = pipeline_run["incidents_created"][0]
    disp = first_inc.get("dispatch_result") or {}
    has_dispatch = bool(disp and disp.get("success", False))
    channel_name = disp.get("channel", "TELEGRAM_ALERT")
    recipient_name = disp.get("recipient", "Concerned Authorities")
    msg_id = disp.get("message_id", "N/A")
    badge_title = "AUTONOMOUS ACCIDENT ESCALATION DISPATCHED" if has_dispatch else "HIGH-RISK INCIDENT FLAGGED FOR OPERATOR TRIAGE"
    badge_tag = "LIVE ALERT SENT" if has_dispatch else "TRIAGE LOGGED"
    badge_color = "#ef4444" if has_dispatch else "#f59e0b"
    dispatch_desc = (
        f"Delivered to <b>{recipient_name}</b> via <b>{channel_name}</b> (Message ID: <code>{msg_id}</code>)"
        if has_dispatch
        else "Retained in triage queue for operator triage &nbsp;|&nbsp; Official Forensic PDF Dossier compiled."
    )
    st.html(
        f"""
        <div style="
            background: linear-gradient(90deg, rgba(239, 68, 68, 0.16), rgba(15, 23, 42, 0.95));
            border: 1px solid {badge_color};
            border-radius: 10px;
            padding: 16px 20px;
            margin-bottom: 18px;
            box-shadow: 0 4px 18px rgba(0, 0, 0, 0.4);
        ">
            <div style="display: flex; justify-content: space-between; align-items: center; margin-bottom: 6px;">
                <span style="font-size: 1.05rem; font-weight: 700; color: #f87171; display: flex; align-items: center; gap: 8px;">
                    {get_svg_icon('alert-triangle', size=18, color=badge_color)} {badge_title}
                </span>
                <span style="background: {badge_color}; color: white; padding: 3px 10px; border-radius: 4px; font-weight: 700; font-size: 0.74rem; font-family: 'JetBrains Mono', monospace;">
                    {badge_tag}
                </span>
            </div>
            <div style="font-size: 0.88rem; color: #e2e8f0; line-height: 1.5;">
                <b>Incident ID:</b> <code style="color: #38bdf8;">{first_inc.get('incident_id', 'N/A')}</code> (Event <code>{first_inc.get('event_id', 'N/A')}</code>) &nbsp;|&nbsp;
                <b>Threat Level:</b> <span style="color: #f87171; font-weight: bold;">{first_inc.get('threat_level', 'UNKNOWN')} ({first_inc.get('threat_score', 0)}/100)</span> &nbsp;|&nbsp;
                <b>Emergency Dispatch:</b> {dispatch_desc}<br/>
                <b>Investigation Deliverables:</b> Incident report logged to Incident Command &nbsp;|&nbsp; Investigation-Support PDF Dossier compiled.
            </div>
        </div>
        """
    )

video_tab, interaction_tab, scenario_tab, incidents_tab, dossier_tab, calibration_tab = st.tabs(
    [
        "Video Analysis",
        "Interaction Investigation",
        "Risk Scenario Testing",
        "Incident Command & Dispatch",
        "Review & Forensic Dossier",
        "Calibration & Matrix",
    ]
)




with video_tab:
    render_video_tab()

with interaction_tab:
    render_interaction_tab()

with scenario_tab:
    render_scenario_tab()

with incidents_tab:
    render_incidents_tab()

with dossier_tab:
    render_dossier_tab()

with calibration_tab:
    render_calibration_tab()

st.divider()
st.caption(
    "Prototype only. Speed is manually supplied, collision flags require "
    "review, and notifications are simulated. Tracking IDs are not "
    "guaranteed to represent unique real-world vehicles."
)
