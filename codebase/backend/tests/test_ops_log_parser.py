"""Unit tests for ops/parse_logs.py Nginx & API JSON log diagnostics CLI."""

from __future__ import annotations

import importlib.util
import json
from datetime import UTC, datetime, timedelta
from pathlib import Path

OPS_PARSER_PATH = Path(__file__).resolve().parents[3] / "ops" / "parse_logs.py"
_SPEC = importlib.util.spec_from_file_location("parse_logs", OPS_PARSER_PATH)
assert _SPEC is not None and _SPEC.loader is not None
parse_logs = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(parse_logs)


def _write_lines(path: Path, lines: list[str]) -> None:
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")


def test_clean_2xx_traffic_and_latency_percentiles(tmp_path: Path) -> None:
    now = datetime(2026, 12, 16, 12, 0, 0, tzinfo=UTC)
    access_log = tmp_path / "access.json.log"
    error_log = tmp_path / "error.log"

    entries = [
        {
            "timestamp": (now - timedelta(minutes=2)).isoformat(),
            "remote_addr": "127.0.0.1",
            "request_method": "GET",
            "request_uri": "/health",
            "status": 200,
            "body_bytes_sent": 92,
            "request_time": latency,
            "upstream_response_time": str(latency),
            "upstream_status": "200",
            "http_user_agent": "curl/8.5.0",
        }
        for latency in (0.010, 0.020, 0.030, 0.040, 0.200)
    ]
    _write_lines(access_log, [json.dumps(e) for e in entries])
    error_log.write_text("", encoding="utf-8")

    summary = parse_logs.build_summary(
        access_log,
        error_log,
        slow_threshold_ms=500.0,
        now_utc=now,
    )

    assert summary["overall_health"] == "[OK]"
    assert summary["total_requests"] == 5
    assert summary["status_buckets"]["2xx"] == 5
    assert summary["status_buckets"]["5xx"] == 0
    assert summary["error_rate_pct"] == 0.0
    assert summary["latency_ms"]["p95"] == 200.0
    assert summary["latency_ms"]["max"] == 200.0
    assert summary["latency_ms"]["slow_request_count"] == 0
    assert summary["top_failing_endpoints"] == []


def test_5xx_aggregation_error_log_and_fail_flag(tmp_path: Path) -> None:
    now = datetime(2026, 12, 16, 12, 0, 0, tzinfo=UTC)
    access_log = tmp_path / "access.json.log"
    error_log = tmp_path / "error.log"
    output_json = tmp_path / "reports" / "summary.json"

    _write_lines(
        access_log,
        [
            json.dumps(
                {
                    "timestamp": (now - timedelta(minutes=5)).isoformat(),
                    "request_method": "POST",
                    "request_uri": "/api/v1/flow",
                    "status": 502,
                    "request_time": 0.65,
                }
            ),
            json.dumps(
                {
                    "timestamp": (now - timedelta(minutes=4)).isoformat(),
                    "request_method": "POST",
                    "request_uri": "/api/v1/flow",
                    "status": 502,
                    "request_time": 0.12,
                }
            ),
            json.dumps(
                {
                    "timestamp": (now - timedelta(minutes=3)).isoformat(),
                    "request_method": "GET",
                    "request_uri": "/api/v1/scenarios/missing",
                    "status": 404,
                    "request_time": 0.015,
                }
            ),
            "not-valid-json-line",
        ],
    )
    _write_lines(
        error_log,
        [
            '2026/12/16 11:55:01 [error] 12#12: *4 connect() failed (111: Connection refused) while connecting to upstream, request: "POST /api/v1/flow HTTP/1.1"',
            "2026/12/16 11:56:00 [warn] 12#12: *5 a client request body is buffered to a temporary file",
        ],
    )

    exit_code = parse_logs.main(
        [
            "--access-log",
            str(access_log),
            "--error-log",
            str(error_log),
            "--output",
            str(output_json),
            "--fail-on-5xx",
        ]
    )

    assert exit_code == 1
    assert output_json.exists()

    summary = json.loads(output_json.read_text(encoding="utf-8"))
    assert summary["overall_health"] == "[FAIL]"
    assert summary["total_requests"] == 3
    assert summary["malformed_access_lines"] == 1
    assert summary["status_buckets"]["5xx"] == 2
    assert summary["status_buckets"]["4xx"] == 1
    assert summary["latency_ms"]["slow_request_count"] == 1
    assert summary["top_failing_endpoints"][0] == {
        "method": "POST",
        "uri": "/api/v1/flow",
        "status": 502,
        "count": 2,
    }
    err_summary = summary["nginx_error_log_summary"]
    assert err_summary["total_entries"] == 2
    assert err_summary["by_level"] == {"error": 1, "warn": 1}
    assert err_summary["upstream_errors_count"] == 1


def test_since_minutes_time_window_filtering(tmp_path: Path) -> None:
    now = datetime(2026, 12, 16, 12, 0, 0, tzinfo=UTC)
    access_log = tmp_path / "access.json.log"
    error_log = tmp_path / "error.log"

    _write_lines(
        access_log,
        [
            json.dumps(
                {
                    "timestamp": (now - timedelta(minutes=120)).isoformat(),
                    "request_method": "GET",
                    "request_uri": "/api/v1/old-error",
                    "status": 500,
                    "request_time": 0.1,
                }
            ),
            json.dumps(
                {
                    "timestamp": (now - timedelta(minutes=10)).isoformat(),
                    "request_method": "GET",
                    "request_uri": "/health",
                    "status": 200,
                    "request_time": 0.02,
                }
            ),
        ],
    )
    _write_lines(
        error_log,
        [
            "2026/12/16 09:00:00 [error] 12#12: *1 old error outside window",
        ],
    )

    summary = parse_logs.build_summary(
        access_log,
        error_log,
        since_minutes=60,
        now_utc=now,
    )

    assert summary["total_requests"] == 1
    assert summary["status_buckets"]["2xx"] == 1
    assert summary["status_buckets"]["5xx"] == 0
    assert summary["nginx_error_log_summary"]["total_entries"] == 0
    assert summary["overall_health"] == "[OK]"
