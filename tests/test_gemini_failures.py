"""
tests/test_gemini_failures.py — Mocked failure-injection tests for Gemini extraction.
Asserts that in ALL failure modes (timeout, 429, 503, invalid JSON, empty fields)
across EVERY document slot (PAN card, GST certificate, cancelled cheque, COI),
the pipeline and rule engine FAIL CLOSED and NEVER produce an "approved" outcome.
"""
from __future__ import annotations

import json
import os
import tempfile
from unittest.mock import MagicMock, patch
import httpx
import pytest

from app.config import Config, load_config
from app.demo_scenarios import make_gstin
from app.pipeline.decision import decide
from app.pipeline.extractor import GeminiExtractor, reset_circuit_breaker
from app.pipeline.rule_engine import run_all_checks


@pytest.fixture
def config() -> Config:
    return load_config("policy.yaml")


@pytest.fixture
def clean_pvt_ltd_payload():
    pan = "AABCA1234C"
    gstin = make_gstin("27", pan)
    submission = {
        "entity_type": "pvt_ltd",
        "legal_name": "Acme Industrial Systems Private Limited",
        "pan": pan,
        "gstin": gstin,
        "cin": "U12345MH2018PTC123456",
        "ifsc": "SBIN0000300",
        "address_state_code": "27",
        "udyam_number": "UDYAM-MH-00-0012345",
        "udyam_category": "micro",
        "udyam_activity_type": "manufacturing",
        "agreed_payment_days": 30,
        "bank_account_number": "hmac_digest_123",
    }
    extracted_fields = {
        "pan_card": {
            "pan_number": pan,
            "name_on_pan": "Acme Industrial Systems Private Limited",
            "_doc_type_detected": "pan_card",
        },
        "cancelled_cheque": {
            "account_holder_name": "Acme Industrial Systems Private Limited",
            "ifsc_on_cheque": "SBIN0000300",
            "account_last4_on_cheque": "1234",
            "_doc_type_detected": "cancelled_cheque",
        },
        "gst_certificate": {
            "gstin_on_cert": gstin,
            "legal_name_on_cert": "Acme Industrial Systems Private Limited",
            "principal_place_state_code": "27",
            "_doc_type_detected": "gst_certificate",
        },
        "coi": {
            "cin_on_coi": "U12345MH2018PTC123456",
            "company_name_on_coi": "Acme Industrial Systems Private Limited",
            "incorporation_date": "2018-05-10",
            "_doc_type_detected": "coi",
        },
        "udyam_cert": {
            "udyam_category": "micro",
            "udyam_activity_type": "manufacturing",
            "_doc_type_detected": "udyam_cert",
        },
    }
    confidences = {
        "pan_card": {"pan_number": 0.98, "name_on_pan": 0.95},
        "cancelled_cheque": {"account_holder_name": 0.95, "ifsc_on_cheque": 0.98, "account_last4_on_cheque": 0.95},
        "gst_certificate": {"gstin_on_cert": 0.98, "legal_name_on_cert": 0.96, "principal_place_state_code": 0.95},
        "coi": {"cin_on_coi": 0.98, "company_name_on_coi": 0.95, "incorporation_date": 0.95},
        "udyam_cert": {"udyam_category": 0.95, "udyam_activity_type": 0.95},
    }
    uploaded_docs = ["pan_card", "gst_certificate", "cancelled_cheque", "coi"]
    return submission, extracted_fields, confidences, uploaded_docs


@pytest.mark.parametrize("slot", ["pan_card", "gst_certificate", "cancelled_cheque", "coi"])
@pytest.mark.parametrize("failure_mode", ["timeout", "429", "503", "invalid_json", "empty_fields"])
def test_gemini_failure_never_approves(config, clean_pvt_ltd_payload, slot, failure_mode):
    """
    Asserts FAIL CLOSED invariant: If Gemini experiences ANY failure mode
    on ANY required document slot, the outcome is NEVER 'approved'.
    """
    submission, base_fields, base_confs, uploaded_docs = clean_pvt_ltd_payload

    # First verify baseline passes clean approval
    base_res = run_all_checks(submission, base_fields, base_confs, {}, config, uploaded_doc_types=uploaded_docs)
    assert decide(base_res, config).outcome == "approved"

    # Inject failure into the specified slot
    fields = {k: dict(v) for k, v in base_fields.items()}
    confs = {k: dict(v) for k, v in base_confs.items()}

    if failure_mode == "timeout":
        fields[slot] = {"_doc_type_detected": "unknown_document", "_error": "Request timed out"}
        confs[slot] = {"all": 0.10}
    elif failure_mode == "429":
        fields[slot] = {"_doc_type_detected": "unknown_document", "_error": "HTTP 429 Too Many Requests"}
        confs[slot] = {"all": 0.10}
    elif failure_mode == "503":
        fields[slot] = {"_doc_type_detected": "unknown_document", "_error": "HTTP 503 Service Unavailable"}
        confs[slot] = {"all": 0.10}
    elif failure_mode == "invalid_json":
        fields[slot] = {"_doc_type_detected": "unknown_document", "_error": "Malformed JSON payload"}
        confs[slot] = {"all": 0.10}
    elif failure_mode == "empty_fields":
        fields[slot] = {"_doc_type_detected": "unknown_document"}
        confs[slot] = {}

    results = run_all_checks(submission, fields, confs, {}, config, uploaded_doc_types=uploaded_docs)
    decision = decide(results, config)

    # Core invariant: NEVER APPROVED
    assert decision.outcome != "approved", f"Slot {slot} with {failure_mode} falsely approved!"
    # Must produce fixable checks requiring user to correct/re-upload
    assert len(decision.fixable_checks) > 0, f"Expected fixable checks for failed slot {slot}"


@patch("time.sleep", return_value=None)
@pytest.mark.parametrize("slot", ["pan_card", "gst_certificate", "cancelled_cheque", "coi"])
def test_gemini_extractor_mocked_http_failures(mock_sleep, slot):
    """
    Test GeminiExtractor directly against mocked HTTP exceptions and status codes
    on an image-only document, verifying it returns low-confidence fail-closed results.
    """
    reset_circuit_breaker()
    with patch.dict(os.environ, {"EXTRACTOR_MODE": "auto", "GEMINI_API_KEY": "fake-test-key"}):
        ext = GeminiExtractor(api_key="fake-test-key")

        # 1. Timeout Exception
        with tempfile.NamedTemporaryFile(suffix=".png") as tf:
            tf.write(b"\x89PNG\r\n\x1a\nfakeimagebytes_timeout")
            tf.flush()
            with patch("httpx.Client.post", side_effect=httpx.TimeoutException("Mocked timeout")):
                res = ext.extract(tf.name, slot, {})
                assert res.error is not None
                assert "exception" in res.doc_type_detected or "error" in res.error.lower()
                assert res.confidence("any_field", default=0.10) <= 0.20

        # 2. HTTP 429 Rate Limit
        with tempfile.NamedTemporaryFile(suffix=".png") as tf:
            tf.write(b"\x89PNG\r\n\x1a\nfakeimagebytes_429")
            tf.flush()
            mock_429 = MagicMock()
            mock_429.status_code = 429
            mock_429.text = '{"error": "Resource exhausted"}'
            with patch("httpx.Client.post", return_value=mock_429):
                res = ext.extract(tf.name, slot, {})
                assert res.error is not None
                assert res.confidence("any_field", default=0.10) <= 0.20

        # 3. HTTP 503 Unavailable
        with tempfile.NamedTemporaryFile(suffix=".png") as tf:
            tf.write(b"\x89PNG\r\n\x1a\nfakeimagebytes_503")
            tf.flush()
            mock_503 = MagicMock()
            mock_503.status_code = 503
            mock_503.text = '{"error": "Service temporarily unavailable"}'
            with patch("httpx.Client.post", return_value=mock_503):
                res = ext.extract(tf.name, slot, {})
                assert res.error is not None
                assert res.confidence("any_field", default=0.10) <= 0.20

        # 4. Malformed JSON Body
        with tempfile.NamedTemporaryFile(suffix=".png") as tf:
            tf.write(b"\x89PNG\r\n\x1a\nfakeimagebytes_json")
            tf.flush()
            mock_bad_json = MagicMock()
            mock_bad_json.status_code = 200
            mock_bad_json.json.return_value = {
                "candidates": [{"content": {"parts": [{"text": "not valid json {{"}]}}]
            }
            with patch("httpx.Client.post", return_value=mock_bad_json):
                res = ext.extract(tf.name, slot, {})
                assert res.error is not None
                assert res.confidence("any_field", default=0.10) <= 0.20
