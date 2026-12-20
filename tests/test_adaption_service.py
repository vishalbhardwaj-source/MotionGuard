"""
Tests for src/adaption_service.py
"""

import csv
import os
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from src.adaption_service import (
    build_forensic_training_row,
    export_incidents_csv_for_adaption,
    generate_adaption_triage_summary,
    test_adaption_connection as check_adaption_connection,
    upload_dataset_for_adaption,
)


def test_connection_unconfigured():
    with patch.dict(os.environ, {"ADAPTION_API_KEY": ""}):
        result = check_adaption_connection(api_key="")
        assert result["status"] == "UNCONFIGURED"
        assert result["models"] == []


def test_connection_mocked_success():
    mock_client = MagicMock()
    mock_client.models.list.return_value = SimpleNamespace(
        data=[SimpleNamespace(id="gemma-4-26b-a4b-it"), SimpleNamespace(id="qwen4-35b-a3b")]
    )
    with patch("src.adaption_service._create_client", return_value=mock_client):
        result = check_adaption_connection(api_key="test_key")
        assert result["status"] == "CONNECTED"
        assert "gemma-4-26b-a4b-it" in result["models"]
        assert len(result["models"]) == 2


def test_generate_summary_simulator_mode():
    event = {
        "event_id": "EVT-100",
        "minimum_distance_px": 15.2,
        "peak_closing_speed_px_per_second": 48.0,
        "optical_tau_ttc_seconds": 0.55,
        "peak_bbox_iou": 0.12,
    }
    risk = {"threat_score": 82, "threat_level": "HIGH"}

    res = generate_adaption_triage_summary(event, risk, gateway_mode="SIMULATOR")
    assert res["status"] == "SIMULATED"
    assert res["provider"] == "ADAPTION_SIMULATOR"
    assert "EVT-100" in res["triage_summary"]
    assert "15.20 px" in res["triage_summary"]
    assert "48.00 px/s" in res["triage_summary"]
    assert "0.55 s" in res["triage_summary"]


def test_generate_summary_live_mocked():
    mock_client = MagicMock()
    mock_client.chat.completions.create.return_value = SimpleNamespace(
        choices=[
            SimpleNamespace(
                message=SimpleNamespace(
                    content="Event EVT-200 shows 12.0 px separation and 0.18 IoU; operator review required."
                )
            )
        ]
    )
    event = {"event_id": "EVT-200", "minimum_distance_px": 12.0, "peak_bbox_iou": 0.18}
    risk = {"threat_score": 91, "threat_level": "CRITICAL"}

    with patch("src.adaption_service._create_client", return_value=mock_client):
        res = generate_adaption_triage_summary(
            event, risk, gateway_mode="LIVE", api_key="test_key"
        )
        assert res["status"] == "SUCCESS"
        assert res["provider"] == "ADAPTION_LIVE"
        assert "EVT-200" in res["triage_summary"]
        mock_client.chat.completions.create.assert_called_once()


def test_generate_summary_live_falls_back_on_error():
    mock_client = MagicMock()
    mock_client.chat.completions.create.side_effect = RuntimeError("Network timeout")

    event = {"event_id": "EVT-300", "minimum_distance_px": 20.0}
    risk = {"threat_score": 60, "threat_level": "MODERATE"}

    with patch("src.adaption_service._create_client", return_value=mock_client):
        res = generate_adaption_triage_summary(
            event, risk, gateway_mode="LIVE", api_key="test_key"
        )
        assert res["status"] == "FALLBACK"
        assert "EVT-300" in res["triage_summary"]
        assert "Network timeout" in res["error"]


def test_build_and_export_csv(tmp_path):
    row = build_forensic_training_row(
        event={"event_id": "EVT-CSV-1", "minimum_distance_px": 18.0},
        risk_result={"threat_score": 70, "threat_level": "HIGH"},
        review_status="RESOLVED",
        notes="Confirmed close pass.",
    )
    out_csv = export_incidents_csv_for_adaption([row], tmp_path / "dataset.csv")
    assert out_csv.is_file()

    with out_csv.open("r", encoding="utf-8", newline="") as f:
        parsed = list(csv.DictReader(f))
    assert len(parsed) == 1
    assert parsed[0]["event_id"] == "EVT-CSV-1"
    assert parsed[0]["threat_level"] == "HIGH"
    assert parsed[0]["review_status"] == "RESOLVED"
    assert "EVT-CSV-1" in parsed[0]["prompt"]


def test_upload_dataset_mocked(tmp_path):
    csv_file = tmp_path / "upload.csv"
    csv_file.write_text("event_id,prompt,response\n1,p,r\n", encoding="utf-8")

    mock_client = MagicMock()
    mock_client.datasets.upload_file.return_value = SimpleNamespace(dataset_id="ds_abc123")

    with patch("src.adaption_service._create_client", return_value=mock_client):
        res = upload_dataset_for_adaption(csv_file, api_key="test_key")
        assert res["status"] == "UPLOADED"
        assert res["dataset_id"] == "ds_abc123"


def test_generate_summary_rejects_kmh_hallucination():
    mock_client = MagicMock()
    mock_client.chat.completions.create.return_value = SimpleNamespace(
        choices=[
            SimpleNamespace(
                message=SimpleNamespace(content="Vehicle was traveling at 95 km/h before impact.")
            )
        ]
    )
    event = {"event_id": "EVT-GUARD-1", "minimum_distance_px": 14.0}
    risk = {"threat_score": 80, "threat_level": "HIGH"}

    with patch("src.adaption_service._create_client", return_value=mock_client):
        res = generate_adaption_triage_summary(event, risk, gateway_mode="LIVE", api_key="test_key")
        assert res["status"] == "FALLBACK_UNVERIFIED"
        assert "km/h" in res["error"]
        assert "Offline Forensic Fallback" in res["triage_summary"]


def test_generate_summary_rejects_ungrounded_number():
    mock_client = MagicMock()
    mock_client.chat.completions.create.return_value = SimpleNamespace(
        choices=[
            SimpleNamespace(
                message=SimpleNamespace(content="Event shows 99.5 px separation and 0.85 IoU.")
            )
        ]
    )
    event = {"event_id": "EVT-GUARD-2", "minimum_distance_px": 14.0, "peak_bbox_iou": 0.12}
    risk = {"threat_score": 70, "threat_level": "HIGH"}

    with patch("src.adaption_service._create_client", return_value=mock_client):
        res = generate_adaption_triage_summary(event, risk, gateway_mode="LIVE", api_key="test_key")
        assert res["status"] == "FALLBACK_UNVERIFIED"
        assert "99.5 px" in res["error"]
