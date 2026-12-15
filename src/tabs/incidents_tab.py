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


def render_incidents_tab():
    from src.reporting import update_review_status

    st.subheader("🚨 Incident Command")
    reports = read_reports()

    if not reports:
        st.info("No incident reports yet. Generate a report first.")
    else:
        total = len(reports)
        critical = sum(
            r.get("threat_level") == "CRITICAL" for r in reports
        )
        new_cases = sum(
            r.get("review_status", "NEW") == "NEW" for r in reports
        )
        under_review = sum(
            r.get("review_status", "NEW") == "UNDER REVIEW"
            for r in reports
        )

        col1, col2, col3, col4 = st.columns(4)
        col1.metric("Total incidents", total)
        col2.metric("Critical reviews", critical)
        col3.metric("Awaiting review", new_cases)
        col4.metric("Under review", under_review)

        st.divider()

        filter_col, status_col = st.columns(2)

        with filter_col:
            severity_filter = st.selectbox(
                "Filter by severity",
                ["ALL", "CRITICAL", "VERY HIGH", "HIGH", "ELEVATED", "LOW"],
            )

        with status_col:
            status_filter = st.selectbox(
                "Filter by status",
                ["ALL", "NEW", "UNDER REVIEW", "RESOLVED"],
            )


        severity_order = {
            "CRITICAL": 0,
            "VERY HIGH": 1,
            "HIGH": 2,
            "ELEVATED": 3,
            "LOW": 4,
        }

        filtered_reports = [
            report for report in reports
            if (
                severity_filter == "ALL"
                or report.get("threat_level") == severity_filter
            )
            and (
                status_filter == "ALL"
                or report.get("review_status", "NEW") == status_filter
            )
        ]

        filtered_reports.sort(
            key=lambda report: (
                severity_order.get(
                    report.get("threat_level", "LOW"), 5
                ),
                report.get("review_status", "NEW") != "NEW",
                -float(report.get("threat_score", 0)),
                report.get("created_at_utc", ""),
            )
        )


        inc_pcol1, inc_pcol2 = st.columns([1, 1])
        with inc_pcol1:
            inc_page_size = st.selectbox(
                "Incidents per page",
                [10, 25, "All"],
                index=0,
                key="inc_page_size_select",
            )
        if inc_page_size != "All" and len(filtered_reports) > int(inc_page_size):
            total_inc_pages = max(1, math.ceil(len(filtered_reports) / int(inc_page_size)))
            with inc_pcol2:
                cur_inc_page = st.number_input(
                    f"Page (1 of {total_inc_pages})",
                    min_value=1,
                    max_value=total_inc_pages,
                    value=1,
                    step=1,
                    key="inc_page_number",
                )
            start_i = (cur_inc_page - 1) * int(inc_page_size)
            reports_to_show = filtered_reports[start_i : start_i + int(inc_page_size)]
            st.caption(f"Showing incidents {start_i + 1}–{min(start_i + int(inc_page_size), len(filtered_reports))} of {len(filtered_reports)}")
        else:
            reports_to_show = filtered_reports

        for report in reports_to_show:
            incident_id = report.get("incident_id", "Unknown")
            level = report.get("threat_level", "UNKNOWN")
            score = report.get("threat_score", 0)
            current_status = report.get("review_status", "NEW")


            severity_colors = {
                "CRITICAL": "#ff4b4b",
                "VERY HIGH": "#ff8c42",
                "HIGH": "#f5c542",
                "ELEVATED": "#5dade2",
                "LOW": "#2ecc71",
            }
            severity_color = severity_colors.get(level, "#9e9e9e")

            st.html(
                f"""
                <div style="
                    border: 1px solid {severity_color};
                    padding: 12px 16px;
                    margin: 8px 0 12px 0;
                    background: rgba(13, 19, 34, 0.85);
                    border-radius: 8px;
                    box-shadow: 0 4px 14px rgba(0, 0, 0, 0.35);
                ">
                    <div style="display: flex; justify-content: space-between; align-items: center; margin-bottom: 4px;">
                        <span style="font-size: 1.05rem; font-weight: 800; color: {severity_color}; font-family: 'JetBrains Mono', monospace;">
                            {level} — {score}/100
                        </span>
                        <span style="background: rgba(255, 255, 255, 0.08); padding: 2px 8px; border-radius: 4px; font-size: 0.72rem; font-family: 'JetBrains Mono', monospace; color: #94a3b8;">
                            {current_status}
                        </span>
                    </div>
                    <div style="font-size: 0.84rem; color: #cbd5e1; font-family: 'JetBrains Mono', monospace;">
                        Incident ID: <strong style="color: #38bdf8;">{incident_id}</strong>
                    </div>
                </div>
                """
            )

            with st.expander(
                f"{incident_id} | {level} | {score}/100 | {current_status}"
            ):
                details_col, evidence_col = st.columns([1, 1])

                with details_col:
                    st.write("**Incident details**")
                    st.write(f"Scenario: {report.get('scenario_id', 'Unknown')}")
                    st.write(
                        f"Timestamp: "
                        f"{report.get('timestamp_seconds', 0)} seconds"
                    )
                    track_id = report.get("track_id")
                    vehicle_class = report.get("vehicle_class")

                    st.write(
                        f"**Tracked vehicle ID:** "
                        f"{track_id if track_id is not None else 'Unconfirmed'}"
                    )
                    st.write(
                        f"**Vehicle class:** "
                        f"{vehicle_class if vehicle_class else 'Unconfirmed'}"
                    )
                    st.write(
                        f"Speed input: {report.get('speed_kmh', 'N/A')} km/h"
                    )
                    st.write(
                        f"Speed limit: "
                        f"{report.get('speed_limit_kmh', 'N/A')} km/h"
                    )
                    st.write(
                        f"Event status: "
                        f"{report.get('event_status', 'Unknown')}"
                    )
                    st.write(
                        f"Event source: "
                        f"{report.get('event_source', 'Unknown')}"
                    )
                    if report.get("factor_breakdown"):
                        render_explainable_risk_card(report, title=f"Explainable Risk Breakdown ({incident_id})")
                    else:
                        st.write(
                            "Reasons: "
                            + "; ".join(report.get("reasons", []))
                        )

                with evidence_col:
                    image_path = Path(report.get("evidence_image", ""))
                    if image_path.is_file():
                        try:
                            st.image(
                                str(image_path),
                                caption=f"Evidence for {incident_id}",
                            )
                        except Exception:
                            st.warning(f"Evidence preview unavailable ({image_path.name}).")
                    else:
                        st.warning("Evidence image not found.")

                st.divider()

                st.write("**Review History**")

                history = report.get("review_history", [])

                if history:
                    for event in history:
                        st.caption(
                            f'{event.get("status", "UNKNOWN")} — '
                            f'{event.get("changed_at", "Timestamp unavailable")}'
                        )
                else:
                    st.caption(
                        "No status-change history recorded for this incident yet."
                    )

                st.write("**Review workflow**")

                options = ["NEW", "UNDER REVIEW", "RESOLVED"]
                safe_status = (
                    current_status
                    if current_status in options
                    else "NEW"
                )

                selected_status = st.selectbox(
                    "Review status",
                    options,
                    index=options.index(safe_status),
                    key=f"review_{incident_id}",
                )

                if st.button(
                    "Save review status",
                    key=f"save_{incident_id}",
                    type="primary",
                ):
                    try:
                        update_review_status(incident_id, selected_status)
                        st.success(
                            f"{incident_id} saved as {selected_status}."
                        )
                        st.rerun()
                    except (ValueError, OSError, FileNotFoundError) as error:
                        st.error(f"Could not save status: {error}")



