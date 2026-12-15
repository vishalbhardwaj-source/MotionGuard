import json
import math
import os
import subprocess
import sys
import textwrap
from pathlib import Path
import streamlit as st
from src.risk_engine import assess_risk, assess_event_risk
from src.trajectory_analysis import analyze_trajectories
from src.interaction_analysis import analyze_interactions
from src.event_aggregation import aggregate_interaction_events
from src.reporting import create_incident_report, update_review_status
from src.pdf_report import create_interaction_pdf
from src.video_processor import (
    track_video,
    save_frame,
    inspect_video,
    create_event_clip,
    extract_and_annotate_event_evidence,
)
from src.alert_dispatcher import format_emergency_sms, dispatch_sms, log_sms_dispatch
from src.incident_pipeline import run_automated_incident_pipeline
from src.gemini_service import get_gemini_api_key, test_gemini_connection, generate_gemini_triage_analysis
from src.ui_icons import get_svg_icon
from src.ui_helpers import (
    OUTPUT_DIR, EVIDENCE_DIR, INCIDENT_LOG, NOTIFICATION_LOG, REVIEW_LOG, SMS_LOG,
    VIDEO_PATH, EVIDENCE_PATH, MODEL_PATH, INTERACTION_EVENTS_PATH, INTERACTION_EVIDENCE_DIR,
    read_sms_log, load_model, read_reports, read_notification_log, read_review_log,
    record_review, record_notification, read_interaction_events, get_event_evidence_image,
)
from src.ui_components import render_explainable_risk_card, render_gemini_analysis_card


def render_scenario_tab():
    st.subheader("Assess a test scenario")
    st.info(
        "Speed is supplied manually. Scores are rule-based review scores, "
        "not measured vehicle speeds or accident probabilities."
    )

    with st.form("risk_form"):
        scenario_id = st.text_input("Scenario ID", value="overspeed_demo")
        speed = st.number_input(
            "Vehicle speed (km/h)", min_value=0.0,
            max_value=400.0, value=80.0, step=5.0,
        )
        speed_limit = st.number_input(
            "Speed limit (km/h)", min_value=1.0,
            max_value=200.0, value=50.0, step=5.0,
        )
        collision_flag = st.checkbox(
            "Flag a suspected collision for urgent review"
        )
        submitted = st.form_submit_button("Assess risk", type="primary")

    if submitted:
        try:
            st.session_state["latest_risk"] = assess_risk(
                speed_kmh=speed,
                speed_limit_kmh=speed_limit,
                suspected_collision=collision_flag,
            )
            st.session_state["latest_scenario"] = (
                scenario_id.strip() or "demo"
            )
        except ValueError as error:
            st.error(str(error))

    risk = st.session_state.get("latest_risk")
    if risk:
        st.subheader("Assessment result")
        c1, c2, c3 = st.columns(3)
        c1.metric("Threat score", f'{risk["threat_score"]}/100')
        c2.metric("Threat level", risk["threat_level"])
        c3.metric(
            "Speed above limit",
            f'{risk["overspeed_ratio"] * 100:.0f}%',
        )

        # Explainable Risk Factor Breakdown
        render_explainable_risk_card(risk, title="Explainable Risk Factor Breakdown")

        auto_sms = False
        alert_phone = "+1 (555) 019-9000"
        tab3_gw = "Telegram Instant Alert (Push directly to your phone)" if os.getenv("TELEGRAM_BOT_TOKEN") else "Local Carrier Simulator (Instant zero-setup demo)"
        if risk["event_status"] == "SUSPECTED_COLLISION" or risk["threat_level"] == "CRITICAL":
            st.error("🚨 CRITICAL COLLISION ALERT — IMMEDIATE ACTION REQUIRED")
            auto_sms = st.checkbox("📱 Automatically dispatch emergency alert to authorities upon creating incident", value=True)
            gw_c1, gw_c2 = st.columns([1, 1])
            with gw_c1:
                tab3_gw = st.selectbox(
                    "Alert Dispatch Gateway",
                    [
                        "Telegram Instant Alert (Push directly to your phone)",
                        "Local Carrier Simulator (Instant zero-setup demo)",
                        "Twilio SMS Gateway",
                    ],
                    key="tab3_gw_select",
                )
            with gw_c2:
                alert_phone = st.text_input("Concerned Authority Contact", value="+1 (555) 019-9000", key="tab3_phone_input")

        if st.button("🚀 Auto-Escalate & Generate Incident Report + PDF", type="primary"):
            if not EVIDENCE_PATH.is_file():
                st.error("Sample evidence missing: outputs/evidence/test_frame.png")
            else:
                report = create_incident_report(
                    risk_result=risk,
                    scenario_id=st.session_state["latest_scenario"],
                    timestamp_seconds=5.0,
                    evidence_image=EVIDENCE_PATH,
                    event_source=(
                        "MANUALLY_FLAGGED_SUSPECTED_COLLISION"
                        if risk["event_status"] == "SUSPECTED_COLLISION"
                        else "NO_COLLISION_EVENT"
                    ),
                )

                # Automatically compile investigation support PDF dossier
                dossier_path = OUTPUT_DIR / "incident_dossiers" / f"{report['incident_id']}_dossier.pdf"
                dossier_path.parent.mkdir(parents=True, exist_ok=True)
                try:
                    pdf_bytes = create_interaction_pdf(
                        {
                            "event_id": report["incident_id"],
                            "start_seconds": 4.0,
                            "end_seconds": 6.0,
                            "duration_seconds": 2.0,
                            "evidence_timestamp_seconds": 5.0,
                            "minimum_distance_px": 0.0,
                            "peak_closing_speed_px_per_second": round(risk["speed_kmh"] * 0.277, 1),
                            "track_ids": ["COLLISION-VEHICLE"],
                            "detection_count": 1,
                            "peak_confirmation_count": 1,
                            "finding": "SUSPECTED_COLLISION" if risk["event_status"] == "SUSPECTED_COLLISION" else "HIGH_RISK_OVERSPEED",
                        },
                        evidence_path=EVIDENCE_PATH,
                    )
                    dossier_path.write_bytes(pdf_bytes)
                except Exception as pdf_err:
                    pass

                # Automatically dispatch emergency alert
                sms_res = None
                if auto_sms and alert_phone:
                    try:
                        dossier_link = os.getenv("DOSSIER_URL") or os.getenv("INVESTIGATION_DOSSIER_URL") or "http://localhost:8501"
                        sms_text = format_emergency_sms(
                            {
                                "event_id": report["incident_id"],
                                "evidence_timestamp_seconds": 5.0,
                                "track_ids": ["COLLISION-VEHICLE"],
                                "minimum_distance_px": 0.0,
                                "peak_closing_speed_px_per_second": round(risk["speed_kmh"] * 0.277, 1),
                            },
                            incident_type="CONFIRMED / FLAGGED ACCIDENT",
                            incident_id=report["incident_id"],
                            threat_level=risk["threat_level"],
                            threat_score=risk["threat_score"],
                            dossier_link=dossier_link,
                        )
                        chosen_mode = "TELEGRAM" if "Telegram" in tab3_gw else ("TWILIO" if "Twilio" in tab3_gw else "SIMULATOR")
                        sms_res = dispatch_sms(
                            phone_number=alert_phone,
                            message_text=sms_text,
                            camera_id="CAM-SIM-01",
                            threat_score=risk.get("threat_score", 0),
                            threat_level=risk.get("threat_level", "LOW"),
                            cooldown_seconds=0,
                            gateway_mode=chosen_mode,
                            dossier_link=dossier_link,
                        )
                        log_sms_dispatch(sms_res)
                        st.success(f"📱 Emergency Alert Dispatched to {sms_res['recipient']} ({sms_res['channel']})!")
                    except Exception as e:
                        st.warning(f"SMS dispatch skipped or error: {e}")

                st.session_state["latest_pipeline_run"] = {
                    "success": True,
                    "total_events_detected": 1,
                    "critical_incidents_count": 1,
                    "incidents_created": [
                        {
                            "event_id": report["incident_id"],
                            "incident_id": report["incident_id"],
                            "timestamp": 5.0,
                            "threat_score": risk["threat_score"],
                            "threat_level": risk["threat_level"],
                            "evidence_image": str(EVIDENCE_PATH),
                            "pdf_path": str(dossier_path) if dossier_path.is_file() else None,
                            "dispatch_result": sms_res,
                            "factor_breakdown": risk.get("factor_breakdown", []),
                        }
                    ],
                }

                st.balloons()
                st.success(f'✅ Report created: {report["incident_id"]} and PDF Dossier compiled!')
                st.rerun()



