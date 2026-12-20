import html
import streamlit as st
from src.adaption_service import (
    DEFAULT_MODEL as ADAPTION_DEFAULT_MODEL,
    FALLBACK_MODELS as ADAPTION_FALLBACK_MODELS,
    get_adaption_api_key,
    generate_adaption_triage_summary,
)
from src.gemini_service import get_gemini_api_key, generate_gemini_triage_analysis
from src.ui_icons import get_svg_icon


def render_explainable_risk_card(risk_data, title="Explainable Risk Factor Breakdown"):
    """Render a structured, explainable breakdown of risk factors with status badges and details."""
    factors = risk_data.get("factor_breakdown", [])
    if not factors:
        return

    st.markdown(f"##### {get_svg_icon('search', size=16, color='#38bdf8')} {title}", unsafe_allow_html=True)
    st.caption("Transparent multi-factor audit trail explaining how the threat score was determined.")

    col_a, col_b = st.columns(2)
    for idx, f in enumerate(factors):
        target_col = col_a if idx % 2 == 0 else col_b
        badge = f.get("badge", "UNKNOWN")
        status = f.get("status", "N/A")
        detail = f.get("detail", "")
        factor_name = f.get("factor", "Factor")

        if "detected" in status.lower():
            border_color = "rgba(239, 68, 68, 0.45)"
            bg_color = "rgba(239, 68, 68, 0.08)"
            pill_color = "#f87171"
            pill_bg = "rgba(239, 68, 68, 0.16)"
        elif "moderate" in status.lower() or "possible" in status.lower():
            border_color = "rgba(245, 158, 11, 0.45)"
            bg_color = "rgba(245, 158, 11, 0.08)"
            pill_color = "#fbbf24"
            pill_bg = "rgba(245, 158, 11, 0.16)"
        elif "insufficient" in status.lower() or "unavailable" in status.lower():
            border_color = "rgba(148, 163, 184, 0.25)"
            bg_color = "rgba(148, 163, 184, 0.06)"
            pill_color = "#cbd5e1"
            pill_bg = "rgba(148, 163, 184, 0.14)"
        else:
            border_color = "rgba(16, 185, 129, 0.45)"
            bg_color = "rgba(16, 185, 129, 0.08)"
            pill_color = "#34d399"
            pill_bg = "rgba(16, 185, 129, 0.16)"

        with target_col:
            st.html(
                f"""
                <div style="
                    border: 1px solid {border_color};
                    background: {bg_color};
                    border-radius: 8px;
                    padding: 10px 14px;
                    margin-bottom: 10px;
                ">
                    <div style="display: flex; justify-content: space-between; align-items: center; margin-bottom: 5px;">
                        <span style="font-weight: 700; font-size: 0.88rem; color: #f1f5f9;">{factor_name}</span>
                        <span style="background: {pill_bg}; border: 1px solid {border_color}; font-weight: 700; font-size: 0.72rem; color: {pill_color}; text-transform: uppercase; padding: 2px 8px; border-radius: 4px; font-family: 'JetBrains Mono', monospace;">
                            {badge}
                        </span>
                    </div>
                    <div style="font-size: 0.80rem; color: #94a3b8; line-height: 1.4;">
                        {detail}
                    </div>
                </div>
                """
            )


def render_gemini_analysis_card(event, risk_data, evidence_image_path=None, context_prefix=""):
    """Render Gemini multimodal AI forensic analysis card."""
    event_id = event.get("event_id", "EVT-UNKNOWN")
    cache_key = f"gemini_analysis_{context_prefix}_{event_id}"
    cached = st.session_state.get(cache_key)

    key_present = bool(get_gemini_api_key())
    badge_status = "Google Gemini 2.5 Ready" if key_present else "Gemini API Key Required"
    badge_color = "#38bdf8" if key_present else "#f59e0b"

    st.html(
        f"""
        <div style="display: flex; justify-content: space-between; align-items: center; margin-top: 14px; margin-bottom: 6px;">
            <span style="display: flex; align-items: center; gap: 8px; font-weight: 700; font-size: 0.95rem; color: #f8fafc;">
                {get_svg_icon("cpu", size=16, color="#38bdf8")} Gemini Multimodal AI Forensic Intelligence
            </span>
            <span style="background: rgba(56, 189, 248, 0.12); color: {badge_color}; border: 1px solid {badge_color}; border-radius: 4px; padding: 2px 8px; font-size: 0.72rem; font-weight: 700; font-family: 'JetBrains Mono', monospace;">
                {badge_status}
            </span>
        </div>
        """
    )

    col_info, col_btn = st.columns([2, 1])
    with col_info:
        st.caption("Deep reasoning over kinematic telemetry and visual keyframes via Google Gemini 2.5 Flash.")
    with col_btn:
        btn_label = "Re-analyze with Gemini" if cached else "Run Gemini Analysis"
        run_analysis = st.button(btn_label, key=f"btn_gemini_{context_prefix}_{event_id}", use_container_width=True)

    if run_analysis:
        with st.spinner("Querying Google Gemini Multimodal AI..."):
            result = generate_gemini_triage_analysis(
                event=event,
                risk_result=risk_data,
                image_path=evidence_image_path,
            )
            st.session_state[cache_key] = result
            cached = result

    if cached:
        model = cached.get("model", "gemini-2.5-flash")
        summary = cached.get("summary", "")
        multimodal = cached.get("multimodal", False)
        status = cached.get("status", "SUCCESS")
        
        mode_badge = "Vision + Kinematics (Multimodal)" if multimodal else "Kinematics Analysis"
        status_color = "#38bdf8" if status == "SUCCESS" else "#94a3b8"

        st.html(
            f"""
            <div style="
                border: 1px solid rgba(56, 189, 248, 0.35);
                background: rgba(13, 19, 34, 0.90);
                border-radius: 8px;
                padding: 16px;
                margin-top: 8px;
                margin-bottom: 12px;
                box-shadow: 0 4px 16px rgba(0, 0, 0, 0.3);
            ">
                <div style="display: flex; justify-content: space-between; align-items: center; margin-bottom: 8px;">
                    <span style="font-weight: 700; color: #38bdf8; font-size: 0.90rem; display: flex; align-items: center; gap: 6px;">
                        {get_svg_icon("activity", size=15, color="#38bdf8")} Gemini Safety & Incident Assessment
                    </span>
                    <span style="background: rgba(56, 189, 248, 0.15); color: #7dd3fc; border: 1px solid rgba(56, 189, 248, 0.3); border-radius: 4px; padding: 2px 8px; font-size: 0.72rem; font-weight: 600; font-family: 'JetBrains Mono', monospace;">
                        {model} · {mode_badge}
                    </span>
                </div>
                <div style="color: #f1f5f9; font-size: 0.88rem; line-height: 1.6; white-space: pre-wrap;">
{summary}
                </div>
            </div>
            """
        )


def render_adaption_analysis_card(event, risk_data, context_prefix=""):
    """Render Adaption Labs forensic triage summary card."""
    event_id = event.get("event_id", "EVT-UNKNOWN")
    cache_key = f"adaption_analysis_{context_prefix}_{event_id}"
    cached = st.session_state.get(cache_key)

    key_present = bool(get_adaption_api_key())
    badge_status = "Adaption Labs Ready" if key_present else "Offline Fallback Mode"
    badge_color = "#10b981" if key_present else "#f59e0b"

    st.html(
        f"""
        <div style="display: flex; justify-content: space-between; align-items: center; margin-top: 14px; margin-bottom: 6px;">
            <span style="display: flex; align-items: center; gap: 8px; font-weight: 700; font-size: 0.95rem; color: #f8fafc;">
                {get_svg_icon("cpu", size=16, color="#10b981")} Adaption Labs Specialized Forensic Triage
            </span>
            <span style="background: rgba(16, 185, 129, 0.12); color: {badge_color}; border: 1px solid {badge_color}; border-radius: 4px; padding: 2px 8px; font-size: 0.72rem; font-weight: 700; font-family: 'JetBrains Mono', monospace;">
                {badge_status}
            </span>
        </div>
        """
    )

    model_choices = [ADAPTION_DEFAULT_MODEL] + [
        m for m in ADAPTION_FALLBACK_MODELS if m != ADAPTION_DEFAULT_MODEL
    ]
    col_model, col_btn = st.columns([2, 1])
    with col_model:
        selected_model = st.selectbox(
            "Adaption model",
            model_choices,
            index=0,
            key=f"adaption_model_{context_prefix}_{event_id}",
            label_visibility="collapsed",
        )
    with col_btn:
        btn_label = "Re-run Adaption Triage" if cached else "Run Adaption Triage"
        run_analysis = st.button(
            btn_label,
            key=f"btn_adaption_{context_prefix}_{event_id}",
            use_container_width=True,
        )

    if run_analysis:
        with st.spinner(f"Querying Adaption Labs ({selected_model})..."):
            result = generate_adaption_triage_summary(
                event=event,
                risk_result=risk_data,
                model=selected_model,
                gateway_mode="AUTO",
            )
            st.session_state[cache_key] = result
            cached = result

    if cached:
        model = html.escape(str(cached.get("model", selected_model)))
        summary = html.escape(str(cached.get("triage_summary", "")))
        status = cached.get("status", "SIMULATED")
        provider_badge = "Live Inference" if status == "SUCCESS" else "Offline Fallback"

        st.html(
            f"""
            <div style="
                border: 1px solid rgba(16, 185, 129, 0.35);
                background: rgba(13, 19, 34, 0.90);
                border-radius: 8px;
                padding: 16px;
                margin-top: 8px;
                margin-bottom: 12px;
                box-shadow: 0 4px 16px rgba(0, 0, 0, 0.3);
            ">
                <div style="display: flex; justify-content: space-between; align-items: center; margin-bottom: 8px;">
                    <span style="font-weight: 700; color: #34d399; font-size: 0.90rem; display: flex; align-items: center; gap: 6px;">
                        {get_svg_icon("activity", size=15, color="#34d399")} Adaption Labs Policy-Constrained Triage
                    </span>
                    <span style="background: rgba(16, 185, 129, 0.15); color: #6ee7b7; border: 1px solid rgba(16, 185, 129, 0.3); border-radius: 4px; padding: 2px 8px; font-size: 0.72rem; font-weight: 600; font-family: 'JetBrains Mono', monospace;">
                        {model} · {provider_badge}
                    </span>
                </div>
                <div style="color: #f1f5f9; font-size: 0.88rem; line-height: 1.6; white-space: pre-wrap;">
{summary}
                </div>
            </div>
            """
        )



