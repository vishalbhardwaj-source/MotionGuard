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


def render_interaction_tab():
    st.subheader("Interaction Investigation")
    st.caption(
        "Potential road-safety interactions detected from video. "
        "These are unvalidated heuristics, not confirmed collisions."
    )

    interaction_events = read_interaction_events()

    if not interaction_events:
        st.info(
            "No interaction events found. Run the interaction-analysis "
            "pipeline to generate event records."
        )
    else:
        single_detection_events = [
            event for event in interaction_events
            if event.get("detection_count", 0) < 2
        ]
        primary_events = [
            event for event in interaction_events
            if event.get("detection_count", 0) >= 2
        ]

        metric1, metric2, metric3 = st.columns(3)
        metric1.metric("Total potential events", len(interaction_events))
        metric2.metric("Primary investigation queue", len(primary_events))
        metric3.metric("Needs review", len(single_detection_events))

        st.info(
            "Single-detection events are separated for review, not deleted. "
            "All event records remain available below."
        )

        queue_filter = st.selectbox(
            "Filter investigation queue",
            [
                "All events",
                "Primary queue (2+ detections)",
                "Needs review (fewer than 2 detections)",
            ],
        )

        if queue_filter == "Primary queue (2+ detections)":
            displayed_events = primary_events
        elif queue_filter == "Needs review (fewer than 2 detections)":
            displayed_events = single_detection_events
        else:
            displayed_events = interaction_events

        st.write(f"Showing {len(displayed_events)} events")

        sort_option = st.selectbox(
            "Sort events by",
            [
                "Earliest event",
                "Most detections",
                "Shortest image-space distance",
                "Highest closing speed",
            ],
        )

        if sort_option == "Most detections":
            displayed_events = sorted(
                displayed_events,
                key=lambda event: event.get("detection_count", 0),
                reverse=True,
            )
        elif sort_option == "Shortest image-space distance":
            displayed_events = sorted(
                displayed_events,
                key=lambda event: event.get(
                    "minimum_distance_px", float("inf")
                ),
            )
        elif sort_option == "Highest closing speed":
            displayed_events = sorted(
                displayed_events,
                key=lambda event: event.get(
                    "peak_closing_speed_px_per_second", 0
                ),
                reverse=True,
            )
        else:
            displayed_events = sorted(
                displayed_events,
                key=lambda event: event.get("start_seconds", 0),
            )

        # Responsive pagination to keep DOM lightweight and instantaneous
        page_col1, page_col2 = st.columns([1, 1])
        with page_col1:
            page_size_option = st.selectbox(
                "Events per page",
                [10, 20, 50, "All"],
                index=0,
                key="queue_page_size",
            )
        if page_size_option != "All" and len(displayed_events) > int(page_size_option):
            page_size = int(page_size_option)
            total_pages = max(1, math.ceil(len(displayed_events) / page_size))
            with page_col2:
                current_page = st.number_input(
                    f"Page (1 of {total_pages})",
                    min_value=1,
                    max_value=total_pages,
                    value=1,
                    step=1,
                    key="queue_current_page",
                )
            start_idx = (current_page - 1) * page_size
            events_to_show = displayed_events[start_idx : start_idx + page_size]
            st.caption(f"Showing events {start_idx + 1}–{min(start_idx + page_size, len(displayed_events))} of {len(displayed_events)}")
        else:
            events_to_show = displayed_events

        for event in events_to_show:
            event_id = event.get("event_id", "Unknown event")
            detection_count = event.get("detection_count", 0)
            minimum_distance = event.get(
                "minimum_distance_px", float("inf")
            )
            closing_speed = event.get(
                "peak_closing_speed_px_per_second", 0
            )
            confirmation_count = event.get(
                "peak_confirmation_count", 0
            )


            review_label = (
                "NEEDS REVIEW"
                if detection_count < 2
                else "PRIMARY QUEUE"
            )


            if detection_count < 2:
                priority_label = "PRIORITY C — VERIFY EVIDENCE"
                priority_color = "gray"
                priority_reason = (
                    "Only one detection; evidence is insufficient "
                    "for a stronger assessment."
                )
            elif (
                confirmation_count >= 3
                and minimum_distance <= 15
                and closing_speed >= 25
            ):
                priority_label = "PRIORITY A — REVIEW FIRST"
                priority_color = "red"
                priority_reason = (
                    f"Very small image-space separation "
                    f"({minimum_distance:.2f} px) and high measured "
                    f"closing speed ({closing_speed:.2f} px/s)."
                )
            elif confirmation_count >= 3 and minimum_distance <= 15:
                priority_label = "PRIORITY A — REVIEW FIRST"
                priority_color = "red"
                priority_reason = (
                    f"Very small image-space separation: "
                    f"{minimum_distance:.2f} px."
                )
            elif confirmation_count >= 3 and closing_speed >= 25:
                priority_label = "PRIORITY A — REVIEW FIRST"
                priority_color = "red"
                priority_reason = (
                    f"High measured closing speed: "
                    f"{closing_speed:.2f} px/s."
                )
            else:
                priority_label = "PRIORITY B — INVESTIGATE"
                priority_color = "orange"
                priority_reason = (
                    "Repeated detections; further investigation "
                    "is recommended."
                )



            expander_title = (
                f"{event_id} · {priority_label.split(' — ')[0]} · "
                f"Time: {event.get('start_seconds', 0):.2f}s · "
                f"Tracks: {event.get('track_ids', [])} · "
                f"Min Sep: {minimum_distance:.1f}px · "
                f"{detection_count} detection(s)"
            )

            with st.expander(expander_title):
                if priority_color == "red":
                    st.error(f"{priority_label}: {priority_reason}")
                elif priority_color == "orange":
                    st.warning(f"{priority_label}: {priority_reason}")
                else:
                    st.info(f"{priority_label}: {priority_reason}")
                detail_col1, detail_col2 = st.columns(2)

                with detail_col1:
                    st.write("**Track IDs**:", event.get("track_ids", []))
                    st.write(
                        "**Duration:**",
                        f"{event.get('duration_seconds', 0):.3f} s",
                    )
                    st.write(
                        "**Minimum center distance:**",
                        f"{event.get('minimum_distance_px', 0):.2f} px",
                    )



                with detail_col2:
                    st.write(
                        "**Peak closing speed:**",
                        f"{event.get('peak_closing_speed_px_per_second', 0):.2f} px/s",
                    )
                    st.write(
                        "**Peak consecutive confirmations:**",
                        event.get("peak_confirmation_count", "N/A"),
                    )
                    st.write(
                        "**Finding:**",
                        event.get("finding", "Unknown"),
                    )
                    st.write(
                        "**Confidence:**",
                        event.get("confidence", "Unknown"),
                    )


                st.caption(
                    "Image-space measurements are not real-world distances. "
                    "A potential interaction does not establish a collision."
                )

                # Explainable Risk Breakdown for this specific event
                event_risk = assess_event_risk(event)
                render_explainable_risk_card(event_risk, title=f"Explainable Risk Breakdown ({event_id})")

                # Multi-Class Severity Badge & Operational Recommendation
                severity_meta = event_risk.get("severity", {})
                sev_badge = severity_meta.get("badge", "🟢 NOMINAL")
                sev_action = severity_meta.get("recommended_action", "Standard monitoring.")
                st.html(
                    f"""
                    <div style="background: rgba(13, 19, 34, 0.85); border: 1px solid rgba(56, 189, 248, 0.35); padding: 10px 14px; border-radius: 8px; margin: 8px 0;">
                        <span style="font-weight: 700; font-size: 0.92rem; color: #f8fafc;">Operational Severity: <span style="font-family: 'JetBrains Mono', monospace;">{sev_badge}</span></span><br/>
                        <span style="font-size: 0.84rem; color: #94a3b8;"><strong style="color: #cbd5e1;">Action:</strong> {sev_action}</span>
                    </div>
                    """
                )

                if event.get("zone_context"):
                    st.caption(f"📍 **Spatial Geofencing:** {event.get('zone_context')} · Sensitivity Multiplier: {event.get('zone_multiplier', 1.0):.2f}x")

                active_current_vid = st.session_state.get("uploaded_video_path") or st.session_state.get("active_sample_video")
                evidence_img = get_event_evidence_image(event, active_video=active_current_vid, trajectory_records=st.session_state.get("trajectory_records"))

                if evidence_img and Path(evidence_img).exists():
                    try:
                        st.image(
                            str(evidence_img),
                            caption=f"Evidence frame for {event_id} ({event.get('evidence_timestamp_seconds', 0):.2f}s)",
                            use_container_width=True,
                        )
                    except Exception:
                        st.warning(f"Could not render evidence image for {event_id}.")
                else:
                    st.info(
                        f"No saved evidence image is available for {event_id}."
                    )

                # Gemini Multimodal AI Forensic Intelligence
                render_gemini_analysis_card(
                    event=event,
                    risk_data=event_risk,
                    evidence_image_path=evidence_img,
                    context_prefix="event_details",
                )

                # Incident Clip Export (±2.5s window with telemetry HUD)
                clip_col1, clip_col2 = st.columns([1, 1])
                with clip_col1:
                    if st.button(f"🎬 Export Incident Video Clip (±2.5s)", key=f"btn_clip_{event_id}"):
                        target_clip_video = st.session_state.get("uploaded_video_path") or st.session_state.get("processed_video")
                        if target_clip_video and Path(target_clip_video).is_file():
                            with st.spinner("Generating H.264 video clip with telemetry HUD..."):
                                out_clip = OUTPUT_DIR / "event_clips" / f"{event_id}_incident_clip.mp4"
                                clip_info = create_event_clip(
                                    video_path=target_clip_video,
                                    timestamp_seconds=event.get("evidence_timestamp_seconds", event.get("start_seconds", 0.0)),
                                    output_path=out_clip,
                                    window_seconds=2.5,
                                    event_id=event_id,
                                    severity_badge=sev_badge,
                                    overlay_hud=True,
                                    reencode_h264=True,
                                )
                                st.session_state[f"clip_path_{event_id}"] = clip_info["output_path"]
                                st.success("Incident video clip generated successfully!")
                        else:
                            st.warning("Source video clip unavailable.")

                if f"clip_path_{event_id}" in st.session_state:
                    saved_clip = st.session_state[f"clip_path_{event_id}"]
                    if Path(saved_clip).is_file():
                        st.video(saved_clip)
                        with open(saved_clip, "rb") as cf:
                            st.download_button(
                                label="⬇️ Download Incident Video Clip (MP4)",
                                data=cf.read(),
                                file_name=f"{event_id}_incident_clip.mp4",
                                mime="video/mp4",
                                key=f"dl_clip_{event_id}",
                            )


