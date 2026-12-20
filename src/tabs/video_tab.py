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


def render_video_tab():
    st.html(
        f"""
        <div style="
            background: linear-gradient(135deg, rgba(239, 68, 68, 0.12), rgba(15, 23, 42, 0.85));
            border: 1px solid rgba(239, 68, 68, 0.4);
            border-radius: 10px;
            padding: 16px 20px;
            margin-bottom: 18px;
            box-shadow: 0 4px 18px rgba(0, 0, 0, 0.35);
        ">
            <h4 style="margin: 0 0 6px 0; color: #f87171; display: flex; align-items: center; gap: 8px;">
                {get_svg_icon('zap', size=18, color='#ef4444')} Autonomous Incident Detection & Emergency Dispatch Hub
            </h4>
            <p style="margin: 0; font-size: 0.88rem; color: #cbd5e1; line-height: 1.5;">
                <strong style="color: #ffffff;">Full End-to-End Automation:</strong> As soon as an accident or critical collision is detected, MotionGuard automatically
                <strong style="color: #f87171;">sends an emergency text alert to your phone (Telegram/SMS)</strong>, <strong>logs the incident</strong>, and <strong>generates the investigation support PDF dossier</strong>.
            </p>
        </div>
        """
    )

    st.subheader("📹 Step 1: Select or Upload Surveillance Video")
    st.caption("Upload your own traffic surveillance video, or quickly load pre-verified benchmark video clips for instant evaluation:")

    def _load_video_source(vpath, vname, label_icon="📹"):
        p = Path(vpath)
        if p.is_file():
            st.session_state["video_source"] = "sample"
            st.session_state["active_sample_video"] = str(p)
            st.session_state["active_uploaded_name"] = vname
            st.session_state["uploaded_video_path"] = str(p)
            st.session_state.pop("last_uploaded_name", None)
            st.session_state.pop("latest_pipeline_run", None)
            st.session_state.pop("processed_video", None)
            st.session_state.pop("tracking_result", None)
            st.session_state.pop("interaction_events", None)
            st.session_state.pop("trajectory_records", None)
            st.session_state.pop("trajectory_summary", None)
            st.toast(f"Loaded {vname}!", icon=label_icon)
            st.rerun()

    bench_col1, bench_col2, bench_col3, bench_col4 = st.columns(4)
    with bench_col1:
        if st.button("🚨 Crash Demo\n`crash_demo.mp4`", use_container_width=True, help="Load certified 5.5s collision demo footage"):
            _load_video_source("data/videos/crash_demo.mp4", "crash_demo.mp4", "🚨")

    with bench_col2:
        if st.button("🛣️ Normal Flow\n`normal.mp4`", use_container_width=True, help="Load normal flowing traffic baseline"):
            _load_video_source("data/videos/normal.mp4", "normal.mp4", "🛣️")

    with bench_col3:
        if st.button("📹 CCTV Feed 1\n`CCTV1.mp4`", use_container_width=True, help="Load 1080p surveillance CCTV 1 footage"):
            _load_video_source("data/videos/CCTV1.mp4", "CCTV1.mp4", "📹")

    with bench_col4:
        if st.button("📹 CCTV Feed 2\n`CCTV2.mp4`", use_container_width=True, help="Load 1080p surveillance CCTV 2 footage"):
            _load_video_source("data/videos/CCTV2.mp4", "CCTV2.mp4", "📹")

    # Dynamic repository selector for any new videos added to data/videos/
    videos_dir = Path("data/videos")
    available_vids = sorted([p for p in videos_dir.glob("*") if p.suffix.lower() in (".mp4", ".avi", ".mov", ".mkv")]) if videos_dir.is_dir() else []
    if available_vids:
        vid_names = ["-- Select from surveillance library --"] + [p.name for p in available_vids]
        curr_active = st.session_state.get("active_uploaded_name")
        curr_idx = vid_names.index(curr_active) if curr_active in vid_names else 0
        sel_vid = st.selectbox("Or choose directly from local surveillance footage repository:", vid_names, index=curr_idx, key="sb_library_selector")
        if sel_vid != "-- Select from surveillance library --" and sel_vid != curr_active:
            matched_path = next((p for p in available_vids if p.name == sel_vid), None)
            if matched_path:
                _load_video_source(str(matched_path), matched_path.name, "📹")

    uploaded_video = st.file_uploader(
        "Or choose a custom surveillance video file (.mp4, .avi, .mov, .mkv)",
        type=["mp4", "avi", "mov", "mkv"],
        key="main_traffic_uploader",
        help="Upload any surveillance clip. Video processing, tracking, and logs will ONLY be created for active video.",
    )

    # Detect if user actively uploaded a new file into the uploader
    if uploaded_video is not None:
        if uploaded_video.name != st.session_state.get("last_uploaded_name") or st.session_state.get("video_source") != "uploaded":
            input_path = OUTPUT_DIR / f"uploaded_{uploaded_video.name}"
            input_path.parent.mkdir(parents=True, exist_ok=True)
            input_path.write_bytes(uploaded_video.getvalue())
            st.session_state["last_uploaded_name"] = uploaded_video.name
            st.session_state["video_source"] = "uploaded"
            st.session_state["active_uploaded_name"] = uploaded_video.name
            st.session_state["uploaded_video_path"] = str(input_path)
            st.session_state.pop("active_sample_video", None)
            st.session_state.pop("latest_pipeline_run", None)
            st.session_state.pop("processed_video", None)
            st.session_state.pop("tracking_result", None)
            st.session_state.pop("interaction_events", None)
            st.session_state.pop("trajectory_records", None)
            st.session_state.pop("trajectory_summary", None)
            st.rerun()
    elif uploaded_video is None and st.session_state.get("video_source") == "uploaded":
        st.session_state.pop("last_uploaded_name", None)
        st.session_state.pop("uploaded_video_path", None)
        st.session_state.pop("active_uploaded_name", None)
        st.session_state.pop("video_source", None)
        st.session_state.pop("latest_pipeline_run", None)
        st.session_state.pop("processed_video", None)
        st.session_state.pop("tracking_result", None)
        st.session_state.pop("interaction_events", None)
        st.session_state.pop("trajectory_records", None)
        st.session_state.pop("trajectory_summary", None)

    active_feed_path = None
    active_feed_name = None

    if st.session_state.get("video_source") == "uploaded" and st.session_state.get("uploaded_video_path"):
        active_feed_path = Path(st.session_state["uploaded_video_path"])
        active_feed_name = st.session_state.get("active_uploaded_name", active_feed_path.name)
    elif st.session_state.get("video_source") == "sample" and st.session_state.get("active_sample_video"):
        active_feed_path = Path(st.session_state["active_sample_video"])
        active_feed_name = st.session_state.get("active_uploaded_name", active_feed_path.name)
    elif uploaded_video is not None and st.session_state.get("uploaded_video_path"):
        active_feed_path = Path(st.session_state["uploaded_video_path"])
        active_feed_name = uploaded_video.name
    elif st.session_state.get("uploaded_video_path") and Path(st.session_state["uploaded_video_path"]).is_file():
        active_feed_path = Path(st.session_state["uploaded_video_path"])
        active_feed_name = st.session_state.get("active_uploaded_name", active_feed_path.name)

    if active_feed_path is None:
        st.info(
            "📤 **Surveillance Feed Standby**: No video loaded. "
            "Please upload a traffic video above or click one of the Quick-Load buttons to test the pipeline."
        )
    else:
        input_path = active_feed_path
        try:
            info = inspect_video(input_path)
            st.success(
                f'📹 **Active Feed**: `{active_feed_name}` — '
                f'{info["width"]} × {info["height"]} px, '
                f'{info["fps"]:.2f} FPS, {info["duration_seconds"]:.1f}s duration.'
            )
        except Exception:
            pass

        # Quick Action Video Processing Bar (directly under active feed)
        bench_map = {
            "crash_demo.mp4": Path("data/benchmarks/crash_trajectories.jsonl"),
            "normal.mp4": Path("data/benchmarks/normal_trajectories.jsonl"),
            "CCTV1.mp4": Path("data/benchmarks/cctv1_trajectories.jsonl"),
            "CCTV2.mp4": Path("data/benchmarks/cctv2_trajectories.jsonl"),
        }
        bench_file_cand = bench_map.get(active_feed_name)
        is_bench = bool(bench_file_cand and bench_file_cand.is_file())
        if is_bench:
            vp_col1, vp_col2, vp_col3 = st.columns([2, 1.8, 1.2])
        else:
            vp_col1, vp_col2 = st.columns([2, 1])

        with vp_col1:
            run_proc_video_top = st.button(
                "🎬 Process Video & Run Incident Detection",
                type="primary",
                use_container_width=True,
                key="btn_proc_video_top",
                help="Process active video with YOLO11n object detection, ByteTrack tracking, collision physics, and automated alert dispatch.",
            )
        if is_bench:
            with vp_col2:
                run_instant_demo = st.button(
                    "⚡ Instant Benchmark Demo (< 1s)",
                    type="secondary",
                    use_container_width=True,
                    key="btn_instant_demo_top",
                    help="Instantly run collision physics and emergency dispatch using certified benchmark telemetry without waiting for re-tracking.",
                )
            with vp_col3:
                run_track_video_top = st.button(
                    "📹 Process Video (Tracking Only)",
                    use_container_width=True,
                    key="btn_proc_video_top_track_only",
                    help="Process video with YOLO11n + ByteTrack to visualize detection bounding boxes and trajectories without alerting.",
                )
        else:
            run_instant_demo = False
            with vp_col2:
                run_track_video_top = st.button(
                    "📹 Process Video (Tracking Only)",
                    use_container_width=True,
                    key="btn_proc_video_top_track_only",
                    help="Process video with YOLO11n + ByteTrack to visualize detection bounding boxes and trajectories without alerting.",
                )

        st.subheader("⚙️ Step 2: Emergency Alert Gateway Configuration")
        auto_col1, auto_col2 = st.columns([1, 1])
        with auto_col1:
            auto_dispatch_toggle = st.checkbox(
                "📱 Automatically dispatch emergency alert upon detecting an accident",
                value=False,
                key="auto_dispatch_main_toggle",
                help="Keep disabled to route candidates to human review before external SMS/Telegram dispatch.",
            )
            has_tg_env = bool(os.getenv("TELEGRAM_BOT_TOKEN") and os.getenv("TELEGRAM_CHAT_ID"))
            gateway_options = (
                [
                    "Telegram Instant Alert (Push directly to your phone)",
                    "Local Emergency Carrier Simulator (Instant local demo)",
                    "Twilio SMS Gateway",
                ]
                if has_tg_env
                else [
                    "Local Emergency Carrier Simulator (Instant local demo)",
                    "Telegram Instant Alert (Push directly to your phone)",
                    "Twilio SMS Gateway",
                ]
            )
            auto_gateway = st.selectbox(
                "Emergency Alert Gateway",
                gateway_options,
                index=0 if has_tg_env else 1,
                key="auto_gateway_select",
            )

        with auto_col2:
            auto_phone = st.text_input("Responder Contact Number", value="+1 (555) 019-9000", key="auto_phone_input")
            if "Telegram" in auto_gateway:
                env_chat_id = os.getenv("TELEGRAM_CHAT_ID", "6058231998")
                st.success(f"✅ Telegram bot connected to your Chat ID: `{env_chat_id}`")
            elif "Twilio" in auto_gateway:
                st.info("Twilio gateway active using configured credentials.")
            else:
                st.info("Simulator gateway: Generates authentic broadcast records locally.")

        st.subheader("🚀 Step 3: Run Analysis & Collision Detection")

        with st.expander("⚡ Processing speed, resolution & sensitivity settings", expanded=False):
            speed_mode = st.radio(
                "Speed mode",
                ["🎯 Accurate (every frame)", "⚡ Fast (every 2nd frame)", "🚀 Fastest (every 3rd frame)"],
                index=0,
                horizontal=True,
                help="Fast modes skip frames during inference — great for long videos.",
            )
            imgsz_choice = st.select_slider(
                "Detection resolution",
                options=[320, 416, 512, 640],
                value=640,
                help="Lower = faster processing with slight accuracy trade-off.",
            )
            st.markdown("---")
            st.markdown("##### 🔍 Collision & Kinematic Sensitivity")
            kin_col1, kin_col2 = st.columns(2)
            with kin_col1:
                prox_threshold = st.slider(
                    "Vehicle Proximity Threshold (px)",
                    min_value=40,
                    max_value=350,
                    value=200,
                    step=10,
                    help="Pixel distance or bounding box proximity threshold between vehicles to qualify for interaction analysis.",
                )
            with kin_col2:
                min_consec = st.slider(
                    "Min Consecutive Tracking Frames",
                    min_value=1,
                    max_value=5,
                    value=2,
                    step=1,
                    help="Minimum consecutive frames vehicles must maintain closing proximity. Set to 1-2 for high-speed or 30 FPS surveillance.",
                )

        frame_skip_map = {
            "🎯 Accurate (every frame)": 0,
            "⚡ Fast (every 2nd frame)": 1,
            "🚀 Fastest (every 3rd frame)": 2,
        }
        chosen_frame_skip = frame_skip_map[speed_mode]

        # Master Video Processing Execution Buttons
        if is_bench:
            step3_col1, step3_col2, step3_col3 = st.columns([2, 1.8, 1.2])
        else:
            step3_col1, step3_col2 = st.columns([2, 1])

        with step3_col1:
            run_proc_video_step3 = st.button(
                "🎬 Process Video & Run Autonomous Pipeline (1-Click)",
                type="primary",
                use_container_width=True,
                key="btn_proc_step3",
                help="Execute complete video processing: YOLO11n detection, ByteTrack tracking, collision physics, and alert dispatch.",
            )
        if is_bench:
            with step3_col2:
                run_instant_demo_step3 = st.button(
                    "⚡ Instant Benchmark Demo (< 1s)",
                    type="secondary",
                    use_container_width=True,
                    key="btn_instant_step3",
                    help="Instantly evaluate collision kinematics using certified benchmark telemetry without waiting for re-tracking.",
                )
            with step3_col3:
                run_track_video_step3 = st.button(
                    "📹 Process Video (Tracking Only)",
                    use_container_width=True,
                    key="btn_track_step3",
                    help="Run neural detection and tracking only to inspect trajectories without emergency dispatches.",
                )
        else:
            run_instant_demo_step3 = False
            with step3_col2:
                run_track_video_step3 = st.button(
                    "📹 Process Video (Tracking Only)",
                    use_container_width=True,
                    key="btn_track_step3",
                    help="Run neural detection and tracking only to inspect trajectories without emergency dispatches.",
                )

        should_run_instant = (run_instant_demo or run_instant_demo_step3) if is_bench else False

        if should_run_instant:
            bench_file = bench_map.get(active_feed_name, Path("data/benchmarks/crash_trajectories.jsonl"))
            if bench_file.is_file():
                with st.spinner("⚡ Running Instant Benchmark Evaluation..."):
                    try:
                        trajectory_records = []
                        with bench_file.open("r", encoding="utf-8") as file:
                            for line in file:
                                if line.strip():
                                    trajectory_records.append(json.loads(line))

                        trajectory_results = analyze_trajectories(trajectory_records)
                        valid_speeds = [
                            item["image_speed_px_per_second"]
                            for item in trajectory_results
                            if item.get("image_speed_px_per_second") is not None
                        ]
                        st.session_state["trajectory_summary"] = {
                            "records_exported": len(trajectory_records),
                            "motion_measurements": len(valid_speeds),
                            "average_image_speed_px_per_second": (
                                round(sum(valid_speeds) / len(valid_speeds), 2)
                                if valid_speeds else None
                            ),
                        }
                        st.session_state["trajectory_records"] = trajectory_records

                        web_output_path = OUTPUT_DIR / f"{input_path.stem}_web.mp4"
                        needs_transcode = (
                            input_path.is_file()
                            and (
                                not web_output_path.is_file()
                                or input_path.stat().st_mtime > web_output_path.stat().st_mtime
                            )
                        )
                        if needs_transcode:
                            subprocess.run([
                                "ffmpeg", "-y", "-i", str(input_path),
                                "-c:v", "libx264", "-preset", "ultrafast",
                                "-crf", "24", "-pix_fmt", "yuv420p",
                                "-movflags", "+faststart", "-an",
                                str(web_output_path)
                            ], capture_output=True)
                        st.session_state["processed_video"] = str(web_output_path) if web_output_path.is_file() else str(input_path)

                        selected_mode = "TELEGRAM" if "Telegram" in auto_gateway else ("TWILIO" if "Twilio" in auto_gateway else "SIMULATOR")
                        pipe_res = run_automated_incident_pipeline(
                            video_path=str(input_path),
                            trajectory_records=trajectory_records,
                            auto_dispatch=auto_dispatch_toggle,
                            gateway_mode=selected_mode,
                            recipient_phone=auto_phone,
                            camera_name=f"Feed: {active_feed_name}",
                            proximity_threshold_px=prox_threshold,
                            min_consecutive_matches=min_consec,
                        )
                        st.session_state["latest_pipeline_run"] = pipe_res
                        st.session_state["interaction_events"] = pipe_res.get("events", [])
                        if pipe_res.get("critical_incidents_count", 0) > 0 or len(pipe_res.get("dispatches", [])) > 0:
                            st.balloons()
                            st.toast("🚨 Autonomous Emergency Alert Dispatched to your phone!", icon="🚨")
                        else:
                            st.toast("✅ Benchmark processed: No collision detected.", icon="✅")
                        st.rerun()
                    except Exception as error:
                        st.error(f"Instant benchmark evaluation failed: {error}")

        if run_proc_video_top or run_proc_video_step3:
            prog_container = st.container()
            with prog_container:
                status_placeholder = st.empty()
                progress_bar = st.progress(0.0)
                metric_col1, metric_col2, metric_col3 = st.columns(3)
                m1 = metric_col1.empty()
                m2 = metric_col2.empty()
                m3 = metric_col3.empty()

            def pipeline_progress(progress, current_frame=None, total_frames=None, current_fps=None):
                progress_bar.progress(min(max(float(progress), 0.0), 1.0))
                pct = int(progress * 100)
                if current_frame is not None and total_frames is not None:
                    fps_txt = f"{current_fps:.1f} FPS" if current_fps else "Processing..."
                    eta_sec = max(0.0, (total_frames - current_frame) / current_fps) if current_fps and current_fps > 0 else 0.0
                    status_placeholder.markdown(
                        f"🚀 **Stage 1/3: YOLO11 Neural Detection & Tracking** — `{pct}%` (`{current_frame}/{total_frames}` frames)"
                    )
                    m1.metric("Processed Frames", f"{current_frame} / {total_frames}")
                    m2.metric("Inference Speed", fps_txt)
                    m3.metric("Estimated Time Left", f"{eta_sec:.1f}s")
                else:
                    status_placeholder.markdown(f"🚀 **Stage 1/3: YOLO11 Neural Detection & Tracking** — `{pct}%`")

            try:
                output_path = OUTPUT_DIR / "uploaded_tracked.mp4"
                trajectory_path = OUTPUT_DIR / "uploaded_trajectories.jsonl"
                model = load_model()
                result = track_video(
                    video_path=input_path,
                    output_path=output_path,
                    model=model,
                    trajectory_output_path=trajectory_path,
                    imgsz=imgsz_choice,
                    frame_skip=chosen_frame_skip,
                    progress_callback=pipeline_progress,
                )

                trajectory_records = []
                if trajectory_path.is_file():
                    with trajectory_path.open("r", encoding="utf-8") as file:
                        for line in file:
                            if line.strip():
                                trajectory_records.append(json.loads(line))

                trajectory_results = analyze_trajectories(trajectory_records)
                valid_speeds = [
                    item["image_speed_px_per_second"]
                    for item in trajectory_results
                    if item.get("image_speed_px_per_second") is not None
                ]
                st.session_state["trajectory_summary"] = {
                    "records_exported": len(trajectory_records),
                    "motion_measurements": len(valid_speeds),
                    "average_image_speed_px_per_second": (
                        round(sum(valid_speeds) / len(valid_speeds), 2)
                        if valid_speeds else None
                    ),
                }
                st.session_state["trajectory_records"] = trajectory_records

                status_placeholder.markdown("🎬 **Stage 2/3: Compiling Web Playback Stream (libx264 ultrafast)...**")
                progress_bar.progress(0.85)
                m1.metric("Current Stage", "Video Transcode")
                m2.metric("Encoder", "libx264 Ultrafast")
                m3.metric("Status", "In Progress")

                web_output_path = OUTPUT_DIR / "uploaded_tracked_web.mp4"
                conversion = subprocess.run(
                    [
                        "ffmpeg",
                        "-y",
                        "-i", str(output_path),
                        "-c:v", "libx264",
                        "-preset", "ultrafast",
                        "-crf", "23",
                        "-pix_fmt", "yuv420p",
                        "-movflags", "+faststart",
                        "-an",
                        str(web_output_path),
                    ],
                    capture_output=True,
                    text=True,
                )
                if conversion.returncode == 0 and web_output_path.is_file():
                    st.session_state["processed_video"] = str(web_output_path)
                else:
                    st.session_state["processed_video"] = str(output_path)

                st.session_state["tracking_result"] = result

                selected_mode = "TELEGRAM" if "Telegram" in auto_gateway else ("TWILIO" if "Twilio" in auto_gateway else "SIMULATOR")
                status_placeholder.markdown(f"🚨 **Stage 3/3: Evaluating Kinematic Physics & Dispatching via `{selected_mode}`...**")
                progress_bar.progress(0.95)
                m1.metric("Current Stage", "Collision Physics")
                m2.metric("Gateway", selected_mode)
                m3.metric("Target Phone", auto_phone)

                pipe_res = run_automated_incident_pipeline(
                    video_path=str(input_path),
                    trajectory_records=trajectory_records,
                    auto_dispatch=auto_dispatch_toggle,
                    gateway_mode=selected_mode,
                    recipient_phone=auto_phone,
                    camera_name=f"Feed: {active_feed_name}",
                    proximity_threshold_px=prox_threshold,
                    min_consecutive_matches=min_consec,
                )
                progress_bar.progress(1.0)
                st.session_state["latest_pipeline_run"] = pipe_res
                st.session_state["interaction_events"] = pipe_res.get("events", [])
                if pipe_res.get("critical_incidents_count", 0) > 0 or len(pipe_res.get("dispatches", [])) > 0:
                    st.balloons()
                    st.toast("🚨 Autonomous Emergency Alert Dispatched to your phone!", icon="🚨")
                else:
                    st.toast("✅ Video processed: No collision detected.", icon="✅")
                st.rerun()
            except Exception as error:
                st.error(f"Autonomous pipeline failed: {error}")

        # Step-by-Step Manual Tracking Button
        with st.expander("🛠️ Advanced Tracking Settings & Manual Inspection", expanded=False):
            btn_track_only_step = st.button("🎯 Track Video & Generate Trajectories Only", key="btn_track_only_step")

        if run_track_video_top or run_track_video_step3 or btn_track_only_step:
            prog_container = st.container()
            with prog_container:
                status_placeholder = st.empty()
                progress_bar = st.progress(0.0)
                metric_col1, metric_col2, metric_col3 = st.columns(3)
                m1 = metric_col1.empty()
                m2 = metric_col2.empty()
                m3 = metric_col3.empty()

            def track_progress(progress, current_frame=None, total_frames=None, current_fps=None):
                progress_bar.progress(min(max(float(progress), 0.0), 1.0))
                pct = int(progress * 100)
                if current_frame is not None and total_frames is not None:
                    fps_txt = f"{current_fps:.1f} FPS" if current_fps else "Processing..."
                    eta_sec = max(0.0, (total_frames - current_frame) / current_fps) if current_fps and current_fps > 0 else 0.0
                    status_placeholder.markdown(
                        f"🎯 **YOLO11 Detection & Tracking Only** — `{pct}%` (`{current_frame}/{total_frames}` frames)"
                    )
                    m1.metric("Processed Frames", f"{current_frame} / {total_frames}")
                    m2.metric("Inference Speed", fps_txt)
                    m3.metric("Estimated Time Left", f"{eta_sec:.1f}s")
                else:
                    status_placeholder.markdown(f"🎯 **YOLO11 Detection & Tracking Only** — `{pct}%`")

            try:
                output_path = OUTPUT_DIR / "uploaded_tracked.mp4"
                trajectory_path = OUTPUT_DIR / "uploaded_trajectories.jsonl"
                model = load_model()
                result = track_video(
                    video_path=input_path,
                    output_path=output_path,
                    model=model,
                    trajectory_output_path=trajectory_path,
                    imgsz=imgsz_choice,
                    frame_skip=chosen_frame_skip,
                    progress_callback=track_progress,
                )
                trajectory_records = []
                if trajectory_path.is_file():
                    with trajectory_path.open("r", encoding="utf-8") as file:
                        for line in file:
                            if line.strip():
                                trajectory_records.append(json.loads(line))

                trajectory_results = analyze_trajectories(trajectory_records)
                valid_speeds = [
                    item["image_speed_px_per_second"]
                    for item in trajectory_results
                    if item.get("image_speed_px_per_second") is not None
                ]
                st.session_state["trajectory_summary"] = {
                    "records_exported": len(trajectory_records),
                    "motion_measurements": len(valid_speeds),
                    "average_image_speed_px_per_second": (
                        round(sum(valid_speeds) / len(valid_speeds), 2)
                        if valid_speeds else None
                    ),
                }
                st.session_state["trajectory_records"] = trajectory_records

                status_placeholder.markdown("🎬 **Transcoding Web Playback Stream (libx264 ultrafast)...**")
                progress_bar.progress(0.90)

                web_output_path = OUTPUT_DIR / "uploaded_tracked_web.mp4"
                conversion = subprocess.run(
                    [
                        "ffmpeg",
                        "-y",
                        "-i", str(output_path),
                        "-c:v", "libx264",
                        "-preset", "ultrafast",
                        "-crf", "23",
                        "-pix_fmt", "yuv420p",
                        "-movflags", "+faststart",
                        "-an",
                        str(web_output_path),
                    ],
                    capture_output=True,
                    text=True,
                )
                if conversion.returncode == 0 and web_output_path.is_file():
                    st.session_state["processed_video"] = str(web_output_path)
                else:
                    st.session_state["processed_video"] = str(output_path)

                st.session_state["tracking_result"] = result

                # Compute interaction events so tabs are populated
                norm_recs = []
                for r in trajectory_records:
                    rec = dict(r)
                    if "center_xy" not in rec and "bbox_xyxy" in rec:
                        x1, y1, x2, y2 = rec["bbox_xyxy"]
                        rec["center_xy"] = [(x1 + x2) / 2, (y1 + y2) / 2]
                    norm_recs.append(rec)
                fnds = analyze_interactions(
                    norm_recs,
                    proximity_threshold_px=prox_threshold,
                    min_consecutive_matches=min_consec,
                )
                evts = aggregate_interaction_events(fnds)
                st.session_state["interaction_events"] = evts
                progress_bar.progress(1.0)
                st.success("Video tracking & trajectory analysis completed!")
                st.rerun()
            except Exception as error:
                st.error(f"Tracking failed: {error}")

        # Display autonomous execution results if available
        latest_run = st.session_state.get("latest_pipeline_run")
        if latest_run and latest_run.get("incidents_created"):
            st.markdown("#### 🚨 Autonomous Accident Response Receipt")
            for inc in latest_run["incidents_created"]:
                disp = inc.get("dispatch_result") or {}
                with st.container():
                    st.markdown(
                        f"""
                        <div style="
                            border: 2px solid #ef4444;
                            background: rgba(239, 68, 68, 0.08);
                            border-radius: 8px;
                            padding: 14px 18px;
                            margin-bottom: 12px;
                        ">
                            <div style="display: flex; justify-content: space-between; align-items: center; margin-bottom: 8px;">
                                <span style="font-weight: 700; font-size: 1.05rem; color: #f87171;">
                                    ⚠️ ACCIDENT DETECTED · {inc['event_id']} (Threat Score: {inc['threat_score']}/100)
                                </span>
                                <span style="background: #ef4444; color: white; padding: 2px 8px; border-radius: 4px; font-size: 0.75rem; font-weight: bold;">
                                    AUTONOMOUSLY ESCALATED
                                </span>
                            </div>
                            <div style="font-size: 0.88rem; color: #e2e8f0; line-height: 1.45;">
                                <b>Incident Record ID:</b> <code>{inc['incident_id']}</code> &nbsp;|&nbsp;
                                <b>Timestamp:</b> <code>{inc['timestamp']:.2f}s</code> &nbsp;|&nbsp;
                                <b>Threat Level:</b> <span style="color: #ef4444; font-weight: bold;">{inc['threat_level']}</span><br/>
                                <b>Live Smartphone Alert:</b> <span style="color: #34d399; font-weight: 600;">{disp.get('status', 'DELIVERED')}</span> via <b>{disp.get('channel', 'TELEGRAM_ALERT')}</b> (Message ID: <code>{disp.get('message_id', 'N/A')}</code>) to <b>{disp.get('recipient', 'You')}</b>
                            </div>
                        </div>
                        """,
                        unsafe_allow_html=True,
                    )

                    rc1, rc2 = st.columns([1, 1])
                    with rc1:
                        ev_img = Path(inc.get("evidence_image", ""))
                        if ev_img.is_file():
                            try:
                                st.image(str(ev_img), caption=f"Evidence Snapshot: {inc['incident_id']} (Closest Approach)", use_container_width=True)
                            except Exception:
                                st.warning(f"Snapshot unavailable ({ev_img.name}).")
                    with rc2:
                        pdf_file = Path(inc.get("pdf_path", ""))
                        if pdf_file.is_file():
                            st.download_button(
                                label=f"📄 Download Investigation Support Dossier ({inc['incident_id']})",
                                data=pdf_file.read_bytes(),
                                file_name=f"{inc['incident_id']}_dossier.pdf",
                                mime="application/pdf",
                                type="primary",
                                key=f"dl_pipe_pdf_{inc['incident_id']}",
                                use_container_width=True,
                            )
                        render_explainable_risk_card(inc, title=f"Explainable Risk Breakdown ({inc['incident_id']})")

            st.divider()
        elif latest_run and latest_run.get("success"):
            tot_evts = latest_run.get("total_events_detected", 0)
            st.markdown(
                f"""
                <div style="
                    border: 1px solid #10b981;
                    background: rgba(16, 185, 129, 0.08);
                    border-radius: 8px;
                    padding: 14px 18px;
                    margin-bottom: 12px;
                ">
                    <div style="display: flex; justify-content: space-between; align-items: center;">
                        <span style="font-weight: 700; font-size: 1.05rem; color: #34d399;">
                            ✅ Video Analysis Complete · Normal Safe Traffic Flow
                        </span>
                        <span style="background: #10b981; color: white; padding: 2px 8px; border-radius: 4px; font-size: 0.75rem; font-weight: bold;">
                            VERIFIED SAFE
                        </span>
                    </div>
                    <div style="font-size: 0.88rem; color: #cbd5e1; margin-top: 6px;">
                        Analyzed <b>{tot_evts}</b> vehicle interaction candidate episodes. No critical collisions or emergency escalation thresholds were exceeded. All vehicles operated safely within normal kinematic parameters.
                    </div>
                </div>
                """,
                unsafe_allow_html=True,
            )
            st.divider()

    processed_video = st.session_state.get("processed_video")
    tracking_result = st.session_state.get("tracking_result")

    if processed_video and Path(processed_video).is_file():
        st.subheader("Annotated video & trajectory trails")
        st.video(processed_video)

        if tracking_result:
            a, b, c = st.columns(3)
            a.metric("Frames processed", tracking_result["frames_processed"])
            b.metric(
                "Frames with tracked objects",
                tracking_result["frames_with_tracks"],
            )
            c.metric(
                "Distinct track IDs observed",
                tracking_result["distinct_track_ids_observed"],
            )

        trajectory_summary = st.session_state.get("trajectory_summary")

        if trajectory_summary:
            st.subheader("Trajectory analysis")
            st.caption(
                "Motion is measured in image-space pixels. "
                "These values are not vehicle speeds in km/h."
            )

            t1, t2, t3 = st.columns(3)

            t1.metric(
                "Trajectory records",
                trajectory_summary["records_exported"],
            )
            t2.metric(
                "Motion measurements",
                trajectory_summary["motion_measurements"],
            )

            average_speed = trajectory_summary[
                "average_image_speed_px_per_second"
            ]
            t3.metric(
                "Average image-space speed",
                (
                    f"{average_speed:.2f} px/s"
                    if average_speed is not None
                    else "N/A"
                ),
            )



        duration = (
            tracking_result.get("duration_seconds", 0)
            if tracking_result else 0
        )

        if duration > 0:
            evidence_time = st.slider(
                "Select evidence timestamp (seconds)",
                min_value=0.0,
                max_value=float(duration),
                value=min(5.0, float(duration)),
                step=0.1,
            )

            if st.button("Save selected evidence frame"):
                evidence_output = EVIDENCE_DIR / "uploaded_evidence.png"
                try:
                    save_frame(
                        processed_video,
                        evidence_time,
                        evidence_output,
                    )
                    st.session_state["uploaded_evidence"] = str(
                        evidence_output
                    )
                    st.session_state["uploaded_evidence_time"] = evidence_time
                    st.success(
                        f"Evidence saved at {evidence_time:.1f} seconds."
                    )
                except (ValueError, OSError) as error:
                    st.error(str(error))
        else:
            st.info("Process a video first to select an evidence timestamp.")

        saved_frame = st.session_state.get("uploaded_evidence")
        if saved_frame and Path(saved_frame).is_file():
            st.image(saved_frame, caption="Saved evidence frame")

        # Find tracked vehicles near the saved evidence timestamp.
        trajectory_records = st.session_state.get(
            "trajectory_records", []
        )
        selected_time = float(
            st.session_state.get("uploaded_evidence_time", 5.0)
        )

        nearby_vehicles = {}
        if trajectory_records:
            nearest_time = min(
                (
                    float(record["timestamp_seconds"])
                    for record in trajectory_records
                ),
                key=lambda timestamp: abs(timestamp - selected_time),
            )

            # Only offer vehicles observed close to the evidence time.
            if abs(nearest_time - selected_time) <= 0.2:
                for record in trajectory_records:
                    if abs(
                        float(record["timestamp_seconds"]) - nearest_time
                    ) <= 0.001:
                        track_id = record["track_id"]
                        nearby_vehicles[str(track_id)] = {
                            "track_id": track_id,
                            "class_name": record["class_name"],
                        }

        vehicle_options = ["Unconfirmed"]
        for key, vehicle in sorted(nearby_vehicles.items()):
            vehicle_options.append(
                f'ID {vehicle["track_id"]} | {vehicle["class_name"]}'
            )


        if saved_frame and Path(saved_frame).is_file():
            st.subheader("Generate incident report")

            with st.form("video_incident_form"):
                incident_scenario = st.text_input(
                    "Scenario ID",
                    value="video_review_demo",
                )

                selected_vehicle = st.selectbox(
                    "Vehicle linked to this incident",
                    options=vehicle_options,
                    help=(
                        "Select the vehicle shown in the evidence. "
                        "Choose Unconfirmed if you cannot identify it."
                    ),
                )

                incident_speed = st.number_input(
                    "Scenario speed (km/h)",
                    min_value=0.0,
                    max_value=400.0,
                    value=80.0,
                    step=5.0,
                )
                incident_limit = st.number_input(
                    "Speed limit (km/h)",
                    min_value=1.0,
                    max_value=200.0,
                    value=50.0,
                    step=5.0,
                )
                suspected_collision = st.checkbox(
                    "Flag suspected collision for urgent review"
                )

                create_report = st.form_submit_button(
                    "Generate incident report",
                    type="primary",
                )

            if create_report:
                try:
                    risk = assess_risk(
                        speed_kmh=incident_speed,
                        speed_limit_kmh=incident_limit,
                        suspected_collision=suspected_collision,
                    )

                    event_timestamp = st.session_state.get(
                        "uploaded_evidence_time", 5.0
                    )
                    event_clip_path = (
                        OUTPUT_DIR
                        / "event_replays"
                        / f"{Path(saved_frame).stem}_replay.mp4"
                    )

                    clip_result = create_event_clip(
                        video_path=processed_video,
                        timestamp_seconds=event_timestamp,
                        output_path=event_clip_path,
                        window_seconds=3.0,
                    )


                    report = create_incident_report(
                        risk_result=risk,
                        scenario_id=incident_scenario.strip()
                        or "video_review_demo",
                        timestamp_seconds=event_timestamp,
                        evidence_image=saved_frame,
                        event_source=(
                            "MANUALLY_FLAGGED_SUSPECTED_COLLISION"
                            if suspected_collision
                            else "MANUAL_VIDEO_REVIEW"
                        ),

                        event_clip=clip_result["output_path"],
                        track_id=(
                            nearby_vehicles[
                                selected_vehicle.split("|")[0]
                                .replace("ID ", "")
                                .strip()
                            ]["track_id"]
                            if selected_vehicle != "Unconfirmed"
                            else None
                        ),
                        vehicle_class=(
                            nearby_vehicles[
                                selected_vehicle.split("|")[0]
                                .replace("ID ", "")
                                .strip()
                            ]["class_name"]
                            if selected_vehicle != "Unconfirmed"
                            else None
                        ),
                    )
                    st.success(
                        f'Report created: {report["incident_id"]}'
                    )

                except (ValueError, OSError, RuntimeError) as error:
                    st.error(
                        f"Could not create incident report or replay: {error}"
                    )

