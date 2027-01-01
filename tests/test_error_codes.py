"""Self-contained unit tests for core.error_codes."""

from __future__ import annotations

import json
import traceback
from enum import Enum

import pytest

from core.error_codes import (
    APIError,
    ERROR_HTTP_STATUS,
    ErrorCode,
    build_error_response,
    resolve_error_code,
)


EXPECTED_STATUS_MAP = {
    ErrorCode.VALIDATION_ERROR: 400,
    ErrorCode.UNAUTHORIZED: 401,
    ErrorCode.FORBIDDEN: 403,
    ErrorCode.NOT_FOUND: 404,
    ErrorCode.CONFLICT: 409,
    ErrorCode.PAYLOAD_TOO_LARGE: 413,
    ErrorCode.UNSUPPORTED_MEDIA_TYPE: 415,
    ErrorCode.RATE_LIMITED: 429,
    ErrorCode.INTERNAL_ERROR: 500,
    ErrorCode.DATABASE_ERROR: 500,
    ErrorCode.SERVICE_UNAVAILABLE: 503,
    ErrorCode.DETECTOR_UNAVAILABLE: 503,
}


def test_every_error_code_has_valid_4xx_or_5xx_status():
    assert set(ErrorCode) == set(ERROR_HTTP_STATUS.keys())
    assert set(ErrorCode) == set(EXPECTED_STATUS_MAP.keys())

    for code in ErrorCode:
        assert isinstance(code, str)
        assert isinstance(code, Enum)
        assert str(code) == code.value
        status = ERROR_HTTP_STATUS[code]
        assert isinstance(status, int)
        assert 400 <= status <= 599
        assert status == EXPECTED_STATUS_MAP[code]


@pytest.mark.parametrize("code", list(ErrorCode))
def test_build_error_response_with_enum_code(code: ErrorCode):
    payload, status = build_error_response(code, "Something went wrong")

    assert status == ERROR_HTTP_STATUS[code]
    assert payload == {
        "error": {
            "code": code.value,
            "message": "Something went wrong",
            "status": status,
        }
    }
    encoded = json.dumps(payload)
    assert json.loads(encoded) == payload


@pytest.mark.parametrize(
    ("raw_code", "expected_code", "expected_status"),
    [
        ("VALIDATION_ERROR", ErrorCode.VALIDATION_ERROR, 400),
        ("not_found", ErrorCode.NOT_FOUND, 404),
        ("  rate_limited  ", ErrorCode.RATE_LIMITED, 429),
        ("DETECTOR_UNAVAILABLE", ErrorCode.DETECTOR_UNAVAILABLE, 503),
    ],
)
def test_build_error_response_with_string_code(
    raw_code: str, expected_code: ErrorCode, expected_status: int
):
    payload, status = build_error_response(raw_code, "Handled string code")

    assert status == expected_status
    assert payload["error"]["code"] == expected_code.value
    assert payload["error"]["status"] == expected_status
    assert payload["error"]["message"] == "Handled string code"


@pytest.mark.parametrize("unknown_code", ["UNKNOWN_CODE", "", "   ", "404", "invalid-code"])
def test_build_error_response_unknown_string_falls_back_to_internal_error(unknown_code: str):
    payload, status = build_error_response(unknown_code, "Unexpected failure")

    assert status == 500
    assert payload["error"]["code"] == ErrorCode.INTERNAL_ERROR.value
    assert payload["error"]["status"] == 500
    assert payload["error"]["message"] == "Unexpected failure"
    assert resolve_error_code(unknown_code) is ErrorCode.INTERNAL_ERROR


def test_build_error_response_optional_fields():
    payload, status = build_error_response(
        ErrorCode.VALIDATION_ERROR,
        "Invalid intersection configuration",
        details={"field": "green_min_seconds", "reason": "must be positive"},
        request_id="req-12345",
        instance="/api/v1/intersections/north-main",
    )

    assert status == 400
    assert payload == {
        "error": {
            "code": "VALIDATION_ERROR",
            "message": "Invalid intersection configuration",
            "status": 400,
            "details": {"field": "green_min_seconds", "reason": "must be positive"},
            "request_id": "req-12345",
            "instance": "/api/v1/intersections/north-main",
        }
    }


def test_build_error_response_omits_blank_optional_fields():
    payload, status = build_error_response(
        ErrorCode.FORBIDDEN,
        "Access denied",
        details=None,
        request_id="   ",
        instance="",
    )

    assert status == 403
    assert "details" not in payload["error"]
    assert "request_id" not in payload["error"]
    assert "instance" not in payload["error"]


def test_build_error_response_sanitizes_stack_traces():
    try:
        raise RuntimeError("secret db path /etc/shadow")
    except RuntimeError as exc:
        formatted_tb = traceback.format_exc()
        caught_exc = exc

    payload, status = build_error_response(
        ErrorCode.INTERNAL_ERROR,
        formatted_tb,
        details={
            "traceback": formatted_tb,
            "stack_trace": formatted_tb,
            "nested": {
                "exc_info": formatted_tb,
                "raw": formatted_tb,
                "cause": caught_exc,
                "safe_key": "ok",
            },
        },
    )

    assert status == 500
    serialized = json.dumps(payload)
    assert "Traceback (most recent call last)" not in serialized
    assert 'File "' not in serialized
    assert "/etc/shadow" not in serialized
    assert payload["error"]["message"] == "An internal error occurred."
    assert "traceback" not in payload["error"]["details"]
    assert "stack_trace" not in payload["error"]["details"]
    assert "exc_info" not in payload["error"]["details"]["nested"]
    assert payload["error"]["details"]["nested"]["raw"] == "[redacted]"
    assert payload["error"]["details"]["nested"]["cause"] == "RuntimeError"
    assert payload["error"]["details"]["nested"]["safe_key"] == "ok"


def test_api_error_raise_and_serialize():
    with pytest.raises(APIError) as exc_info:
        raise APIError(
            code=ErrorCode.CONFLICT,
            message="Camera ID already registered",
            details={"camera_id": "cam-01"},
            instance="/api/v1/cameras",
        )

    err = exc_info.value
    assert err.code is ErrorCode.CONFLICT
    assert err.status_code == 409
    assert err.message == "Camera ID already registered"
    assert str(err) == "Camera ID already registered"

    payload = err.to_dict(request_id="req-999")
    assert payload == {
        "error": {
            "code": "CONFLICT",
            "message": "Camera ID already registered",
            "status": 409,
            "details": {"camera_id": "cam-01"},
            "request_id": "req-999",
            "instance": "/api/v1/cameras",
        }
    }
    resp_payload, resp_status = err.to_response(request_id="req-999")
    assert resp_status == 409
    assert resp_payload == payload


def test_api_error_explicit_status_code_and_string_code():
    err = APIError(
        code="NOT_FOUND",  # type: ignore[arg-type]
        message="Lane not found",
        status_code=404,
    )
    assert err.code is ErrorCode.NOT_FOUND
    assert err.status_code == 404
    assert err.to_dict() == {
        "error": {
            "code": "NOT_FOUND",
            "message": "Lane not found",
            "status": 404,
        }
    }

    custom_err = APIError(
        code=ErrorCode.VALIDATION_ERROR,
        message="Unprocessable payload",
        status_code=422,
    )
    assert custom_err.status_code == 422
    assert custom_err.to_dict()["error"]["status"] == 422


def test_payload_json_serializability_with_complex_details():
    class CustomObj:
        def __str__(self) -> str:
            return "custom-value"

    payload, status = build_error_response(
        ErrorCode.DATABASE_ERROR,
        "Query failed",
        details={
            "enum": ErrorCode.DATABASE_ERROR,
            "tags": {"b", "a"},
            "tuple": (1, 2, 3),
            "obj": CustomObj(),
            "nan": float("nan"),
            "inf": float("inf"),
            "none": None,
            "flag": True,
        },
        request_id="req-json",
    )

    assert status == 500
    dumped = json.dumps(payload, allow_nan=False)
    parsed = json.loads(dumped)
    assert parsed["error"]["details"]["enum"] == "DATABASE_ERROR"
    assert parsed["error"]["details"]["tags"] == ["a", "b"]
    assert parsed["error"]["details"]["tuple"] == [1, 2, 3]
    assert parsed["error"]["details"]["obj"] == "custom-value"
    assert parsed["error"]["details"]["nan"] is None
    assert parsed["error"]["details"]["inf"] is None
    assert parsed["error"]["details"]["none"] is None
    assert parsed["error"]["details"]["flag"] is True
