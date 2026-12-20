"""
Adaption Labs AI Integration Service for MotionGuard.

Provides:
  - Connectivity and model discovery via the official `adaption` Python SDK
  - Policy-constrained forensic triage summaries via `client.chat.completions`
    (enforcing uncalibrated 2D monocular honesty: px, px/s, optical tau, IoU)
  - Automatic deterministic offline fallback when ADAPTION_API_KEY is unset
    or when the SDK is unavailable
  - Dataset row conversion & CSV export for Adaption Adaptive Data / AutoScientist
    workflows (continuous learning from operator-reviewed incidents)
"""

import csv
import json
import logging
import os
import re
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

logger = logging.getLogger(__name__)

DEFAULT_MODEL = "gemma-4-26b-a4b-it"
FALLBACK_MODELS = ["qwen4-35b-a3b", "glm-5.3-flash", "deepseek-v4.1-flash-1017"]

FORENSIC_SYSTEM_PROMPT = (
    "You are MotionGuard's forensic road-safety triage analyst. "
    "Output a concise, operator-scannable dossier block using this exact structure:\n"
    "**Forensic Triage Summary: <EVENT_ID>**\n"
    "* **Time/Zone:** <timestamp>s @ <zone>\n"
    "* **Entities:** <vehicle classes>\n"
    "* **Threat:** <THREAT_LEVEL> (Score: <score>)\n"
    "* **Kinematics:** Min distance <px> | Peak closing speed <px/s> | Optical TTC (tau) <s>\n"
    "* **Interaction:** <bbox IoU, contact frames, post-impact signals>\n"
    "* **Assessment:** <1-2 objective sentences distinguishing collision vs occlusion/near-miss, "
    "followed by: Note: Uncalibrated 2D monocular metrics require human operator verification before "
    "confirming actual impact or estimating real-world speeds.>\n"
    "* **Disposition:** <event_status>\n\n"
    "Rules: Never invent real-world speeds in km/h or mph from uncalibrated 2D monocular CCTV. "
    "Only cite values present in the provided telemetry; write N/A when missing."
)


def load_env_file(dotenv_path: Optional[str] = None) -> None:
    """Zero-dependency .env loader for environment variables."""
    target_path = (
        Path(dotenv_path)
        if dotenv_path
        else Path(__file__).resolve().parent.parent / ".env"
    )
    if not target_path.is_file():
        cwd_env = Path(".env")
        if cwd_env.is_file():
            target_path = cwd_env
        else:
            return

    try:
        for line in target_path.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, val = line.split("=", 1)
            key = key.strip()
            val = val.strip().strip("'\"")
            if key and key not in os.environ:
                os.environ[key] = val
    except Exception as exc:
        logger.debug("Could not parse .env file: %s", exc)


load_env_file()


def get_adaption_api_key() -> str:
    """Retrieve Adaption Labs API key from ADAPTION_API_KEY environment variable."""
    return os.environ.get("ADAPTION_API_KEY", "").strip()


def _create_client(api_key: Optional[str] = None):
    """Instantiate the official Adaption client lazily."""
    key = (api_key if api_key is not None else get_adaption_api_key()).strip()
    if not key:
        raise ValueError("ADAPTION_API_KEY is not configured.")
    from adaption import Adaption

    return Adaption(api_key=key)


def test_adaption_connection(api_key: Optional[str] = None) -> Dict[str, Any]:
    """
    Verify connectivity and authentication with Adaption Labs API (read-only).
    Returns a status dict: CONNECTED | UNCONFIGURED | SDK_MISSING | AUTH_ERROR | UNAVAILABLE.
    """
    key = (api_key if api_key is not None else get_adaption_api_key()).strip()
    if not key:
        return {
            "status": "UNCONFIGURED",
            "message": "No ADAPTION_API_KEY configured in environment or .env file.",
            "models": [],
        }

    try:
        client = _create_client(api_key=key)
    except ImportError:
        return {
            "status": "SDK_MISSING",
            "message": "The `adaption` Python package is not installed. Run: pip install adaption",
            "models": [],
        }

    try:
        res = client.models.list()
        raw_items = res.data if hasattr(res, "data") else list(res)
        model_ids = [getattr(m, "id", str(m)) for m in raw_items]
        return {
            "status": "CONNECTED",
            "message": f"Connected to Adaption Labs ({len(model_ids)} models available).",
            "models": model_ids,
        }
    except Exception as exc:
        exc_name = type(exc).__name__
        if "Auth" in exc_name or "Permission" in exc_name or "401" in str(exc) or "403" in str(exc):
            return {
                "status": "AUTH_ERROR",
                "message": f"Authentication failed ({exc_name}). Verify ADAPTION_API_KEY.",
                "models": [],
            }
        return {
            "status": "UNAVAILABLE",
            "message": f"Adaption Labs request failed ({exc_name}): {str(exc)[:180]}",
            "models": [],
        }


def _format_metric(val: Any, suffix: str = "") -> str:
    if val is None or val == "":
        return "N/A"
    if isinstance(val, (int, float)):
        return f"{val:.2f}{suffix}"
    return f"{val}{suffix}"


def _build_offline_summary(event: Dict[str, Any], risk_result: Dict[str, Any]) -> str:
    """Deterministic offline forensic triage summary matching MotionGuard's adapted dossier format."""
    event_id = event.get("event_id") or event.get("incident_id") or "EVT-UNKNOWN"
    score = risk_result.get("threat_score", event.get("threat_score", 0))
    level = risk_result.get("threat_level", event.get("threat_level", "LOW"))
    ts = event.get("timestamp_seconds")
    ts_str = f"{ts:.2f}s" if isinstance(ts, (int, float)) else (f"{ts}s" if ts else "N/A")
    zone = event.get("zone") or "N/A"
    classes = event.get("vehicle_classes") or event.get("vehicle_class")
    if isinstance(classes, (list, tuple)):
        entities = ", ".join(str(c).title() for c in classes) if classes else "N/A"
    else:
        entities = str(classes).title() if classes else "N/A"
    dist = _format_metric(event.get("minimum_distance_px"), " px")
    speed = _format_metric(event.get("peak_closing_speed_px_per_second"), " px/s")
    tau = _format_metric(event.get("optical_tau_ttc_seconds"), " s")
    iou = _format_metric(event.get("peak_bbox_iou"))
    contact_frames = event.get("contact_frame_count")
    contact_str = f" over {contact_frames} frames" if contact_frames is not None else ""
    signals = event.get("post_impact_signals") or []
    signals_str = ", ".join(signals) if signals else "no post-impact deceleration signals observed"
    disposition = risk_result.get("event_status", event.get("event_status", "CANDIDATE_MONITORING"))

    return (
        f"**Forensic Triage Summary: {event_id}**\n\n"
        f"* **Time/Zone:** {ts_str} @ {zone}\n"
        f"* **Entities:** {entities}\n"
        f"* **Threat:** {level} (Score: {score}/100)\n"
        f"* **Kinematics:** Min distance {dist} | Peak closing speed {speed} | Optical TTC (tau) {tau}\n"
        f"* **Interaction:** Peak bbox IoU {iou}{contact_str}; {signals_str}.\n"
        "* **Assessment:** [Offline Forensic Fallback] Automated heuristic summary only. "
        "Note: Uncalibrated 2D monocular metrics require human operator verification before "
        "confirming physical collision or estimating real-world vehicle speeds.\n"
        f"* **Disposition:** {disposition}"
    )


def build_event_prompt(event: Dict[str, Any], risk_result: Dict[str, Any]) -> str:
    """Build a structured, reproducible forensic prompt from an event and risk assessment."""
    payload = {
        "event_id": event.get("event_id") or event.get("incident_id") or "EVT-UNKNOWN",
        "timestamp_seconds": event.get("timestamp_seconds"),
        "vehicle_classes": event.get("vehicle_classes") or event.get("vehicle_class"),
        "minimum_distance_px": event.get("minimum_distance_px"),
        "peak_closing_speed_px_per_second": event.get("peak_closing_speed_px_per_second"),
        "optical_tau_ttc_seconds": event.get("optical_tau_ttc_seconds"),
        "peak_bbox_iou": event.get("peak_bbox_iou"),
        "contact_frame_count": event.get("contact_frame_count"),
        "post_impact_signals": event.get("post_impact_signals") or [],
        "zone": event.get("zone"),
        "threat_score": risk_result.get("threat_score", event.get("threat_score")),
        "threat_level": risk_result.get("threat_level", event.get("threat_level")),
        "event_status": risk_result.get("event_status", event.get("event_status")),
        "reasons": risk_result.get("reasons") or event.get("reasons") or [],
    }
    return (
        "Generate a concise forensic triage summary for this MotionGuard traffic surveillance event:\n"
        + json.dumps(payload, indent=2, default=str)
    )


def _collect_allowed_numbers(event: Dict[str, Any], risk_result: Dict[str, Any]) -> List[float]:
    """Gather all finite numeric values present in the event and risk dicts."""
    allowed: List[float] = []
    for src in (event, risk_result):
        for val in src.values():
            if isinstance(val, bool):
                continue
            if isinstance(val, (int, float)):
                allowed.append(float(val))
    return allowed


def _verify_triage_summary(
    summary: str,
    event: Dict[str, Any],
    risk_result: Dict[str, Any],
    tol: float = 0.11,
) -> Tuple[bool, Optional[str]]:
    """
    Verify LLM triage output against MotionGuard's honesty rules:
      1. Never emit uncalibrated real-world speed units (km/h, kmh, mph, kph).
      2. Every metric cited with px, px/s, IoU, or tau must match a telemetry value.
    """
    if re.search(r"\b(?:km/h|kmh|kph|mph)\b", summary, flags=re.IGNORECASE):
        return False, "Output contained forbidden real-world speed unit (km/h or mph)."

    allowed = _collect_allowed_numbers(event, risk_result)
    if not allowed:
        return True, None

    patterns = [
        r"(-?\d+(?:\.\d+)?)\s*px/s\b",
        r"(-?\d+(?:\.\d+)?)\s*px\b",
        r"\bIoU\s*[:=]?\s*(-?\d+(?:\.\d+)?)",
        r"(-?\d+(?:\.\d+)?)\s*IoU\b",
        r"\btau\)?\s*[:=]?\s*(?:of\s+)?(-?\d+(?:\.\d+)?)\s*s?\b",
    ]
    for pat in patterns:
        for match in re.finditer(pat, summary, flags=re.IGNORECASE):
            try:
                num = float(match.group(1))
            except ValueError:
                continue
            if not any(abs(num - ref) <= max(tol, 0.02 * abs(ref)) for ref in allowed):
                return False, f"Output cited ungrounded telemetry value: {match.group(0)!r}"
    return True, None


def generate_adaption_triage_summary(
    event: Dict[str, Any],
    risk_result: Dict[str, Any],
    model: str = DEFAULT_MODEL,
    gateway_mode: str = "AUTO",
    api_key: Optional[str] = None,
) -> Dict[str, Any]:
    """
    Generate a policy-constrained forensic triage summary using Adaption Labs.

    Args:
        event: Interaction or incident event dictionary.
        risk_result: Output from assess_event_risk (or equivalent dict).
        model: Adaption model ID (default: gemma-4-26b-a4b-it).
        gateway_mode: 'AUTO', 'SIMULATOR', or 'LIVE'.
        api_key: Optional override for ADAPTION_API_KEY.

    Returns:
        Dict with keys: status, provider, model, triage_summary, error (optional).
    """
    mode = (gateway_mode or "AUTO").upper()
    key = (api_key if api_key is not None else get_adaption_api_key()).strip()

    if mode == "SIMULATOR" or (mode == "AUTO" and not key):
        return {
            "status": "SIMULATED",
            "provider": "ADAPTION_SIMULATOR",
            "model": "offline-deterministic",
            "triage_summary": _build_offline_summary(event, risk_result),
        }

    if mode == "LIVE" and not key:
        return {
            "status": "UNCONFIGURED",
            "provider": "ADAPTION_LIVE",
            "model": model,
            "triage_summary": _build_offline_summary(event, risk_result),
            "error": "ADAPTION_API_KEY is not configured.",
        }

    prompt = build_event_prompt(event, risk_result)
    candidates = [model] + [m for m in FALLBACK_MODELS if m != model]
    last_error = None

    try:
        client = _create_client(api_key=key)
    except ImportError as exc:
        return {
            "status": "SDK_MISSING",
            "provider": "ADAPTION_SIMULATOR",
            "model": model,
            "triage_summary": _build_offline_summary(event, risk_result),
            "error": str(exc),
        }

    for candidate in candidates:
        try:
            completion = client.chat.completions.create(
                model=candidate,
                messages=[
                    {"role": "system", "content": FORENSIC_SYSTEM_PROMPT},
                    {"role": "user", "content": prompt},
                ],
                temperature=0.1,
                max_tokens=300,
            )
            content = (completion.choices[0].message.content or "").strip()
            if content:
                is_valid, reason = _verify_triage_summary(content, event, risk_result)
                if not is_valid:
                    logger.warning("Adaption output rejected by guardrail (%s): %s", candidate, reason)
                    return {
                        "status": "FALLBACK_UNVERIFIED",
                        "provider": "ADAPTION_SIMULATOR",
                        "model": candidate,
                        "triage_summary": _build_offline_summary(event, risk_result),
                        "error": reason,
                    }
                return {
                    "status": "SUCCESS",
                    "provider": "ADAPTION_LIVE",
                    "model": candidate,
                    "triage_summary": content,
                }
        except Exception as exc:
            last_error = f"{type(exc).__name__}: {str(exc)[:180]}"
            logger.debug("Adaption completion failed for %s: %s", candidate, last_error)
            continue

    return {
        "status": "FALLBACK",
        "provider": "ADAPTION_SIMULATOR",
        "model": model,
        "triage_summary": _build_offline_summary(event, risk_result),
        "error": last_error or "Empty completion response.",
    }


def build_forensic_training_row(
    event: Dict[str, Any],
    risk_result: Dict[str, Any],
    reference_response: Optional[str] = None,
    review_status: Optional[str] = None,
    notes: Optional[str] = None,
) -> Dict[str, str]:
    """
    Convert a MotionGuard incident/event into a single Adaption dataset row
    suitable for Adaptive Data refinement or AutoScientist fine-tuning.
    """
    event_id = str(event.get("event_id") or event.get("incident_id") or "EVT-UNKNOWN")
    prompt = build_event_prompt(event, risk_result)
    response = (reference_response or _build_offline_summary(event, risk_result)).strip()
    return {
        "event_id": event_id,
        "threat_level": str(risk_result.get("threat_level", event.get("threat_level", "LOW"))),
        "review_status": str(review_status or event.get("review_status") or "UNREVIEWED"),
        "operator_notes": str(notes or event.get("notes") or "").strip(),
        "prompt": prompt,
        "response": response,
    }


def export_incidents_csv_for_adaption(
    rows: Sequence[Dict[str, str]],
    output_path: str | Path,
) -> Path:
    """Export formatted training rows to a UTF-8 CSV ready for Adaption upload."""
    out = Path(output_path)
    out.parent.mkdir(parents=True, exist_ok=True)
    fieldnames = [
        "event_id",
        "threat_level",
        "review_status",
        "operator_notes",
        "prompt",
        "response",
    ]
    with out.open("w", encoding="utf-8", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=fieldnames)
        writer.writeheader()
        for row in rows:
            writer.writerow({k: row.get(k, "") for k in fieldnames})
    return out


def upload_dataset_for_adaption(
    csv_path: str | Path,
    api_key: Optional[str] = None,
) -> Dict[str, Any]:
    """
    Upload a CSV dataset to Adaption Labs without launching a credit-consuming job.
    """
    path = Path(csv_path)
    if not path.is_file():
        raise FileNotFoundError(f"Dataset file not found: {path}")

    client = _create_client(api_key=api_key)
    upload = client.datasets.upload_file(str(path))
    return {
        "dataset_id": getattr(upload, "dataset_id", None),
        "status": "UPLOADED",
        "file_path": str(path),
    }
