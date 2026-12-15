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


def render_calibration_tab():
        st.subheader("⚙️ Empirical Model Calibration & Confusion Matrix")
        st.caption(
            "Interactively tune surrogate safety thresholds (IoU, Optical Scale TTC, Distance Normalization) "
            "and visualize real-time confusion matrices, precision-recall trade-offs, and false-alarm rates."
        )

        from src.benchmark import compute_confusion_matrix, filter_events_by_tuning, run_standard_benchmark_suite

        cal_col1, cal_col2 = st.columns(2)
        with cal_col1:
            st.markdown("#### 🎛️ Kinematic & Vision Thresholds")
            tune_iou = st.slider(
                "Bounding Box Contact IoU Threshold",
                min_value=0.01,
                max_value=0.30,
                value=0.05,
                step=0.01,
                help="Minimum bounding box overlap considered physical vehicle contact.",
            )
            tune_ttc = st.slider(
                "Monocular Optical Scale TTC (τ) Ceiling (seconds)",
                min_value=0.5,
                max_value=5.0,
                value=3.5,
                step=0.1,
                help="Time-to-Collision ceiling derived from bounding box growth rate.",
            )
            tune_strict_contact = st.checkbox(
                "Require physical bounding box contact (Emergency Dispatch Tier)",
                value=True,
                help="Strict mode requiring physical box intersection or post-impact kinetic halt.",
            )

        with cal_col2:
            st.markdown("#### 📐 Proximity & Benchmark Settings")
            tune_norm_dist = st.slider(
                "Scale-Normalized Distance (d_norm)",
                min_value=0.2,
                max_value=3.0,
                value=1.8,
                step=0.1,
                help="Vehicle center separation normalized by average vehicle bounding box geometry.",
            )
            tune_closing_speed = st.slider(
                "Minimum Closing Speed (px/s)",
                min_value=1.0,
                max_value=30.0,
                value=5.0,
                step=1.0,
                help="Minimum approach rate required to trigger candidate interaction.",
            )
            tune_tolerance = st.slider(
                "Ground-Truth Matching Tolerance Window (seconds)",
                min_value=0.5,
                max_value=3.0,
                value=1.5,
                step=0.1,
                help="Temporal window +/- around certified accident onset.",
            )

        # Benchmark dataset definitions
        gt_crashes = [{"start_s": 5.20, "end_s": 6.50, "label": "rear-end impact"}]
        candidate_crash_events = [
            {
                "event_id": "CRASH-0001",
                "evidence_timestamp_seconds": 5.50,
                "peak_bbox_iou": 0.12,
                "minimum_ttc_seconds": 1.1,
                "minimum_normalized_distance": 0.42,
                "peak_closing_speed_px_per_second": 48.0,
            }
        ]
        candidate_safe_events = [
            {
                "event_id": "PI-0001",
                "evidence_timestamp_seconds": 3.6,
                "peak_bbox_iou": 0.01,
                "minimum_ttc_seconds": 2.8,
                "minimum_normalized_distance": 1.35,
                "peak_closing_speed_px_per_second": 14.2,
            },
            {
                "event_id": "PI-0002",
                "evidence_timestamp_seconds": 6.6,
                "peak_bbox_iou": 0.00,
                "minimum_ttc_seconds": 3.1,
                "minimum_normalized_distance": 1.55,
                "peak_closing_speed_px_per_second": 11.8,
            },
            {
                "event_id": "PI-0003",
                "evidence_timestamp_seconds": 15.4,
                "peak_bbox_iou": 0.02,
                "minimum_ttc_seconds": 2.4,
                "minimum_normalized_distance": 1.20,
                "peak_closing_speed_px_per_second": 18.5,
            },
        ]

        surviving_crash = filter_events_by_tuning(
            candidate_crash_events,
            iou_thresh=tune_iou,
            max_ttc=tune_ttc,
            max_norm_dist=tune_norm_dist,
            min_closing_speed=tune_closing_speed,
            require_contact=tune_strict_contact,
        )
        surviving_safe = filter_events_by_tuning(
            candidate_safe_events,
            iou_thresh=tune_iou,
            max_ttc=tune_ttc,
            max_norm_dist=tune_norm_dist,
            min_closing_speed=tune_closing_speed,
            require_contact=tune_strict_contact,
        )

        all_active_detections = surviving_crash + surviving_safe
        total_eval_duration = 34.39  # 23.89s (normal, 716 frames) + 10.50s (crash, 630 frames)

        cm = compute_confusion_matrix(
            detected_events=all_active_detections,
            ground_truth_crashes=gt_crashes,
            video_duration_seconds=total_eval_duration,
            total_negative_units=1346,
            temporal_tolerance_seconds=tune_tolerance,
        )

        st.divider()
        st.markdown("### 📊 Real-Time Empirical Confusion Matrix")

        matrix_col, metrics_col = st.columns([1, 1])

        with matrix_col:
            st.markdown(
                f"""
                <div style="background: rgba(15, 23, 42, 0.7); border: 1px solid rgba(255,255,255,0.1); border-radius: 8px; padding: 16px;">
                    <table style="width: 100%; text-align: center; border-collapse: collapse; font-family: monospace;">
                        <thead>
                            <tr style="border-bottom: 1px solid rgba(255,255,255,0.2);">
                                <th style="padding: 8px;"></th>
                                <th style="padding: 8px; color: #f87171;">Actual Collision</th>
                                <th style="padding: 8px; color: #34d399;">Actual Safe</th>
                            </tr>
                        </thead>
                        <tbody>
                            <tr style="border-bottom: 1px solid rgba(255,255,255,0.1);">
                                <td style="padding: 12px; font-weight: bold; text-align: left; color: #f87171;">Predicted Collision</td>
                                <td style="padding: 12px; background: rgba(34, 197, 94, 0.25); color: #4ade80; font-size: 1.25rem; font-weight: bold; border-radius: 4px;">
                                    {cm['TP']} <br/><span style="font-size: 0.75rem; font-weight: normal;">(True Positive)</span>
                                </td>
                                <td style="padding: 12px; background: rgba(239, 68, 68, 0.25); color: #f87171; font-size: 1.25rem; font-weight: bold; border-radius: 4px;">
                                    {cm['FP']} <br/><span style="font-size: 0.75rem; font-weight: normal;">(False Positive)</span>
                                </td>
                            </tr>
                            <tr>
                                <td style="padding: 12px; font-weight: bold; text-align: left; color: #34d399;">Predicted Safe</td>
                                <td style="padding: 12px; background: rgba(239, 68, 68, 0.25); color: #f87171; font-size: 1.25rem; font-weight: bold; border-radius: 4px;">
                                    {cm['FN']} <br/><span style="font-size: 0.75rem; font-weight: normal;">(False Negative)</span>
                                </td>
                                <td style="padding: 12px; background: rgba(34, 197, 94, 0.25); color: #4ade80; font-size: 1.25rem; font-weight: bold; border-radius: 4px;">
                                    {cm['TN']} <br/><span style="font-size: 0.75rem; font-weight: normal;">(True Negative)</span>
                                </td>
                            </tr>
                        </tbody>
                    </table>
                </div>
                """,
                unsafe_allow_html=True,
            )

        with metrics_col:
            m1, m2, m3 = st.columns(3)
            m1.metric("Recall (Sensitivity)", f"{cm['sensitivity']*100:.1f}%")
            m2.metric("Precision", f"{cm['precision']*100:.1f}%")
            m3.metric("F1 Score", f"{cm['f1_score']:.3f}")

            m4, m5, m6 = st.columns(3)
            m4.metric("Specificity", f"{cm['specificity']*100:.2f}%")
            m5.metric("False Alarms / Hr", f"{cm['false_alarms_per_hour']:.1f} FA/hr")
            m6.metric("Detection Delay", f"{cm['mean_detection_delay_seconds']:.2f}s")

        st.markdown("#### 💡 Operational Trade-Off Analysis")
        if cm["f1_score"] >= 0.95 and cm["false_alarms_per_hour"] == 0:
            st.success(
                "🌟 **Optimal Operational Calibration Reached**: Zero false alarms per hour with 100% crash recall. "
                "Responders receive zero nuisance alert spam while capturing all critical collisions."
            )
        elif cm["recall"] < 1.0:
            st.error(
                "⚠️ **Under-sensitive Calibration**: A collision was missed (False Negative). "
                "Reduce the contact IoU threshold or increase the TTC ceiling to capture imminent collisions."
            )
        else:
            st.warning(
                f"⚠️ **Elevated False Alarm Rate ({cm['false_alarms_per_hour']:.1f} FA/hr)**: "
                "Safe traffic maneuvers are being flagged as collisions. Enable 'Require physical bounding box contact' "
                "or lower the normalized distance threshold."
            )
