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
from src.ml_classifier import predict_collision_probability
from src.gemini_service import get_gemini_api_key, test_gemini_connection, generate_gemini_triage_analysis
from src.ui_icons import get_svg_icon
from src.ui_helpers import (
    OUTPUT_DIR, EVIDENCE_DIR, INCIDENT_LOG, NOTIFICATION_LOG, REVIEW_LOG, SMS_LOG,
    VIDEO_PATH, EVIDENCE_PATH, MODEL_PATH, INTERACTION_EVENTS_PATH, INTERACTION_EVIDENCE_DIR,
    read_sms_log, load_model, read_reports, read_notification_log, read_review_log,
    record_review, record_notification, read_interaction_events, get_event_evidence_image,
)
from src.ui_components import (
    render_adaption_analysis_card,
    render_explainable_risk_card,
    render_gemini_analysis_card,
)


def render_dossier_tab():
    st.subheader("Investigation Support & Dispatch Centre")
    st.caption(
        "Review incident evidence, inspect explainable risk vectors, and record local investigation reviews or simulated/authorized text dispatches."
    )

    events = read_interaction_events()
    notifications = read_notification_log()

    if not events:
        st.info("No interaction events found. Generate investigation events first.")
    else:
        event_options = {
            f"{event.get('event_id', 'Unknown')} | "
            f"{event.get('finding', 'Unknown finding')} | "
            f"{event.get('evidence_timestamp_seconds', 0):.2f}s": event
            for event in events
        }

        selected_label = st.selectbox(
            "Select an investigation event",
            list(event_options.keys()),
        )

        selected_event = event_options[selected_label]

        event_id = selected_event.get("event_id", "Unknown event")


        matching_notifications = [
            notification
            for notification in notifications
            if notification.get("event_id") == event_id
        ]

        if matching_notifications:
            latest_notification = matching_notifications[-1]
            notification_status = (
                f"{latest_notification.get('status', 'UNKNOWN')} "
                "(local demo only; not delivered)"
            )
        else:
            notification_status = "NOT SUBMITTED"

        matching_reviews = [
            review
            for review in read_review_log()
            if review.get("event_id") == event_id
        ]

        if matching_reviews:
            latest_review = matching_reviews[-1]
            review_status = latest_review.get(
                "decision",
                "PENDING REVIEW",
            )
        else:
            review_status = "PENDING REVIEW"

        selected_event = {
            **selected_event,
            "notification_status": notification_status,
            "review_status": review_status,
        }


        active_current_vid = st.session_state.get("uploaded_video_path") or st.session_state.get("active_sample_video")
        evidence_img_path = get_event_evidence_image(selected_event, active_video=active_current_vid, trajectory_records=st.session_state.get("trajectory_records"))
        pdf_evidence_path = evidence_img_path

        try:
            pdf_bytes = create_interaction_pdf(
                selected_event,
                evidence_path=pdf_evidence_path,
            )

            st.download_button(
                label="Download investigation report (PDF)",
                data=pdf_bytes,
                file_name=f"MotionGuard_{event_id}_report.pdf",
                mime="application/pdf",
                key=f"download_pdf_{event_id}",
            )
        except (OSError, ValueError, RuntimeError) as error:
            st.error(f"Could not generate PDF report: {error}")

        event_id = selected_event.get("event_id", "Unknown event")

        st.markdown("### Investigation report preview")

        col_a, col_b, col_c = st.columns(3)
        col_a.metric("Event ID", event_id)
        col_b.metric(
            "Evidence timestamp",
            f"{selected_event.get('evidence_timestamp_seconds', 0):.2f}s",
        )
        col_c.metric(
            "Detection count",
            selected_event.get("detection_count", 0),
        )

        if evidence_img_path and Path(evidence_img_path).exists():
            try:
                st.image(
                    str(evidence_img_path),
                    caption=f"Evidence Keyframe · {event_id} ({selected_event.get('evidence_timestamp_seconds', 0):.2f}s)",
                    use_container_width=True,
                )
            except Exception:
                st.warning("Evidence frame preview could not be rendered.")
        else:
            st.warning("Evidence image is unavailable for this event.")

        st.write("**Finding:**", selected_event.get("finding", "Not specified"))
        st.write("**Confidence:**", selected_event.get("confidence", "Not specified"))
        st.write("**Track IDs:**", selected_event.get("track_ids", []))
        st.write(
            "**Minimum image-space distance:**",
            f"{selected_event.get('minimum_distance_px', 'N/A')} px",
        )
        st.write(
            "**Peak image-space closing speed:**",
            f"{selected_event.get('peak_closing_speed_px_per_second', 'N/A')} px/s",
        )

        limitations = selected_event.get("limitations", [])
        st.write("**Limitations:**")

        for limitation in limitations:
            st.write(f"- {limitation}")

        # Explainable Risk Breakdown in Authority Dossier
        dossier_risk = assess_event_risk(selected_event)
        render_explainable_risk_card(dossier_risk, title=f"Explainable Risk Breakdown · {event_id}")

        # Trained LightGBM Triage Ranker Readout (Advisory only; hard safety gate remains deterministic)
        ml_pred = selected_event.get("ml_triage") or predict_collision_probability(selected_event, threshold=0.69)
        ml_prob = ml_pred.get("collision_probability", 0.0)
        ml_mode = ml_pred.get("mode", "RULE_FALLBACK")
        ml_label = "HIGH-RISK CANDIDATE" if ml_pred.get("predicted_collision") else "SUB-THRESHOLD"
        m_c1, m_c2, m_c3 = st.columns(3)
        m_c1.metric("ML Crash Probability", f"{ml_prob * 100:.1f}%")
        m_c2.metric("Classifier Mode", ml_mode)
        m_c3.metric("ML Triage Tier (@0.69)", ml_label)
        st.caption(
            "Advisory LightGBM triage score (trained on 400 Nexar clips, 5,592 episodes, 5-fold OOF AUC 0.7035). "
            "Emergency dispatch remains governed by deterministic physical rules."
        )

        # Gemini Multimodal AI Forensic Intelligence
        render_gemini_analysis_card(
            event=selected_event,
            risk_data=dossier_risk,
            evidence_image_path=evidence_img_path,
            context_prefix="dossier",
        )

        # Adaption Labs Policy-Constrained Forensic Triage
        render_adaption_analysis_card(
            event=selected_event,
            risk_data=dossier_risk,
            context_prefix="dossier",
        )

        st.divider()

        st.markdown("### Investigation review")

        existing_reviews = [
            review
            for review in read_review_log()
            if review.get("event_id") == event_id
        ]

        latest_review = (
            existing_reviews[-1].get("decision", "PENDING REVIEW")
            if existing_reviews
            else "PENDING REVIEW"
        )

        review_options = [
            "PENDING REVIEW",
            "REVIEWED — NO ACTION REQUIRED",
            "REVIEWED — ESCALATION RECOMMENDED",
        ]

        review_decision = st.selectbox(
            "Review decision",
            review_options,
            index=(
                review_options.index(latest_review)
                if latest_review in review_options
                else 0
            ),
            key=f"review_decision_{event_id}",
        )

        st.caption(
            "This is an operator's local review decision, not an official finding."
        )

        if st.button(
            "Save review decision",
            key=f"save_review_{event_id}",
        ):
            record_review(event_id, review_decision)
            st.success("Review decision saved to local history.")
            st.rerun()


        st.divider()
        st.markdown("### 🚨 Dispatch Emergency Text Alert & Authority Notification")
        st.caption(
            "Immediately dispatch verified incident evidence and emergency text alerts to first responders and traffic authorities."
        )

        sms_c1, sms_c2 = st.columns([1, 1])
        with sms_c1:
            authority = st.selectbox(
                "Intended Recipient / Authority",
                [
                    "Traffic Police Dispatch",
                    "Emergency Medical Services (EMS / Ambulance)",
                    "Highway Incident Patrol & Tow Units",
                    "Road Safety Department",
                    "Campus Security & Safety",
                ],
                key=f"auth_select_{event_id}",
            )
            dest_phone = st.text_input(
                "Concerned Authority Mobile Number",
                value=st.session_state.get("auto_phone_input", "+1 (555) 019-9000"),
                help="Enter phone number with country code (e.g. +91... or +1...)",
                key=f"phone_{event_id}",
            )
            camera_loc = st.text_input(
                "CCTV Location Identifier",
                value="Highway Junction Cam #04",
                key=f"cam_{event_id}",
            )
            has_tg_env = bool(os.getenv("TELEGRAM_BOT_TOKEN") and os.getenv("TELEGRAM_CHAT_ID"))
            sms_gateway = st.radio(
                "SMS / Text Gateway Provider",
                [
                    "Telegram Instant Alert (Push directly to your phone)",
                    "Twilio SMS Gateway (Real Text Message to your phone)",
                    "Local Emergency Carrier Simulator (Zero-setup carrier broadcast)",
                ],
                index=0 if has_tg_env else 2,
                key=f"gateway_{event_id}",
            )

            twilio_sid = None
            twilio_token = None
            twilio_from = None
            tg_token = None
            tg_chat = None

            if "Twilio" in sms_gateway:
                st.info("Enter Twilio credentials (or define TWILIO_ACCOUNT_SID in environment):")
                twilio_sid = st.text_input("Twilio Account SID", value=os.getenv("TWILIO_ACCOUNT_SID", ""), type="password", key=f"tw_sid_{event_id}")
                twilio_token = st.text_input("Twilio Auth Token", value=os.getenv("TWILIO_AUTH_TOKEN", ""), type="password", key=f"tw_tok_{event_id}")
                twilio_from = st.text_input("Twilio Sender Number", value=os.getenv("TWILIO_PHONE_NUMBER", ""), placeholder="+1...", key=f"tw_from_{event_id}")
            elif "Telegram" in sms_gateway:
                _env_tg_token = os.getenv("TELEGRAM_BOT_TOKEN", "")
                _env_tg_chat = os.getenv("TELEGRAM_CHAT_ID", "")
                if _env_tg_token and _env_tg_chat:
                    st.success("✅ Telegram credentials active from environment — ready to dispatch!")
                else:
                    st.info("Enter Telegram Bot credentials (or set TELEGRAM_BOT_TOKEN / TELEGRAM_CHAT_ID):")
                tg_token = st.text_input(
                    "Telegram Bot Token",
                    value=_env_tg_token,
                    type="password",
                    key=f"tg_tok_{event_id}",
                )
                tg_chat = st.text_input(
                    "Telegram Chat ID",
                    value=_env_tg_chat,
                    placeholder="e.g. 123456789",
                    key=f"tg_chat_{event_id}",
                )

        event_risk = assess_event_risk(selected_event)
        dossier_link = os.getenv("DOSSIER_URL") or os.getenv("INVESTIGATION_DOSSIER_URL") or "http://localhost:8501"
        sms_body = format_emergency_sms(
            selected_event,
            camera_name=camera_loc,
            incident_id=selected_event.get("incident_id") or selected_event.get("event_id"),
            threat_level=event_risk.get("threat_level"),
            threat_score=event_risk.get("threat_score"),
            dossier_link=dossier_link,
        )

        with sms_c2:
            st.markdown("**Smartphone Alert Payload Preview:**")
            st.html(
                f"""
                <div style="
                    background: #0b0f19;
                    border: 1px solid rgba(239, 68, 68, 0.45);
                    border-radius: 8px;
                    padding: 14px 18px;
                    font-family: 'JetBrains Mono', monospace;
                    font-size: 0.85rem;
                    color: #f1f5f9;
                    white-space: pre-wrap;
                    line-height: 1.5;
                    box-shadow: 0 4px 14px rgba(0, 0, 0, 0.4);
                ">{sms_body}</div>
                """
            )

        if st.button(
            "🚨 Dispatch Emergency Text Alert Now",
            type="primary",
            key=f"btn_send_sms_{event_id}",
        ):
            try:
                selected_mode = "TWILIO" if "Twilio" in sms_gateway else ("TELEGRAM" if "Telegram" in sms_gateway else "SIMULATOR")
                dispatch_res = dispatch_sms(
                    phone_number=dest_phone,
                    message_text=sms_body,
                    twilio_sid=twilio_sid,
                    twilio_token=twilio_token,
                    twilio_from=twilio_from,
                    telegram_token=tg_token,
                    telegram_chat_id=tg_chat,
                    photo_path=evidence_img_path,
                    camera_id="CAM-01",
                    threat_score=dossier_risk.get("threat_score"),
                    threat_level=dossier_risk.get("threat_level"),
                    cooldown_seconds=0,
                    gateway_mode=selected_mode,
                    dossier_link=dossier_link,
                )
                log_sms_dispatch(dispatch_res)
                record_notification(selected_event, authority, submitted_by=f"Operator ({dispatch_res.get('channel', 'DISPATCH')})")
                if dispatch_res.get("success"):
                    st.success(
                        f"✅ Text Alert Dispatched to {dispatch_res['recipient']} via {dispatch_res['channel']}! "
                        f"Message ID: {dispatch_res['message_id']}"
                    )
                    st.balloons()
                else:
                    st.error(f"Dispatch error: {dispatch_res.get('error')}")
            except Exception as e:
                st.error(f"Invalid phone number or dispatch failure: {e}")

    st.divider()
    st.markdown("### Dispatch & Notification History")

    history_tab1, history_tab2 = st.tabs(["📋 Recorded Investigation Notifications", "📱 Text / SMS Dispatches Log"])

    with history_tab1:
        notifications = read_notification_log()
        if not notifications:
            st.info("No notification submissions recorded yet.")
        else:
            for item in reversed(notifications):
                with st.expander(
                    f"{item.get('event_id', 'Unknown event')} — "
                    f"{item.get('authority', 'Unknown recipient')} — "
                    f"{item.get('status', 'Unknown status')}"
                ):
                    st.write("**Notification ID:**", item.get("notification_id"))
                    st.write("**Submitted at:**", item.get("submitted_at"))
                    st.write("**Submitted by:**", item.get("submitted_by"))
                    st.json(item.get("report", {}))

    with history_tab2:
        sms_records = read_sms_log()
        if not sms_records:
            st.info("No text alerts dispatched yet. Use the dispatcher above to send an emergency alert.")
        else:
            for record in reversed(sms_records):
                with st.expander(
                    f"{record.get('channel', 'SMS')} → {record.get('recipient')} — {record.get('status')} ({record.get('dispatched_at', '')[:19]})"
                ):
                    st.write("**Dispatched At:**", record.get("dispatched_at"))
                    st.write("**Message ID:**", record.get("message_id"))
                    st.write("**Channel:**", record.get("channel"))
                    st.code(record.get("body", record.get("message", "")))







