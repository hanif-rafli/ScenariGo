#!/usr/bin/env python3
"""ScenariGo Nginx & API Log Diagnostics Parser.

Parses structured JSON Nginx access logs and standard Nginx error logs to produce
automated JSON error summaries, latency percentiles, and failing endpoint rankings
for Linux cron/systemd monitoring and CI quality gates.
"""

from __future__ import annotations

import argparse
import json
import math
import re
import sys
from collections import Counter
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

NGINX_ERROR_LINE_RE = re.compile(
    r"^(?P<timestamp>\d{4}/\d{2}/\d{2} \d{2}:\d{2}:\d{2}) "
    r"\[(?P<level>[a-z]+)\] "
    r"(?P<pid>\d+)#(?P<tid>\d+): "
    r"(?:\*\d+ )?(?P<message>.*)$"
)

CRITICAL_NGINX_LEVELS = {"crit", "alert", "emerg"}
UPSTREAM_ERROR_PATTERNS = (
    "connect() failed",
    "upstream timed out",
    "upstream prematurely closed",
    "no live upstreams",
    "bad gateway",
)


def _parse_iso_timestamp(raw: str | None) -> datetime | None:
    """Parses ISO-8601 Nginx access timestamps into timezone-aware UTC datetimes."""
    if not raw:
        return None
    cleaned = raw.strip()
    if cleaned.endswith("Z"):
        cleaned = f"{cleaned[:-1]}+00:00"
    try:
        parsed = datetime.fromisoformat(cleaned)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=UTC)
    return parsed.astimezone(UTC)


def _parse_nginx_error_timestamp(raw: str) -> datetime | None:
    """Parses standard Nginx error log timestamps (YYYY/MM/DD HH:MM:SS) as UTC."""
    try:
        return datetime.strptime(raw, "%Y/%m/%d %H:%M:%S").replace(tzinfo=UTC)
    except ValueError:
        return None


def _percentile(values: list[float], pct: float) -> float:
    """Computes nearest-rank percentile on a non-empty sorted list of floats."""
    if not values:
        return 0.0
    ordered = sorted(values)
    idx = max(0, min(len(ordered) - 1, math.ceil((pct / 100.0) * len(ordered)) - 1))
    return round(ordered[idx], 2)


def parse_access_log(
    access_log_path: Path,
    *,
    cutoff_utc: datetime | None = None,
    slow_threshold_ms: float = 500.0,
) -> dict[str, Any]:
    """Parses Nginx JSON access log lines into request, status, and latency metrics."""
    status_buckets: dict[str, int] = {"2xx": 0, "3xx": 0, "4xx": 0, "5xx": 0, "other": 0}
    latencies_ms: list[float] = []
    failing_endpoints: Counter[tuple[str, str, int]] = Counter()
    total_requests = 0
    malformed_lines = 0
    slow_request_count = 0

    if not access_log_path.exists():
        return {
            "log_exists": False,
            "total_requests": 0,
            "malformed_lines": 0,
            "status_buckets": status_buckets,
            "error_rate_pct": 0.0,
            "latency_ms": {
                "avg": 0.0,
                "p95": 0.0,
                "max": 0.0,
                "slow_threshold_ms": slow_threshold_ms,
                "slow_request_count": 0,
            },
            "top_failing_endpoints": [],
        }

    for raw_line in access_log_path.read_text(encoding="utf-8", errors="replace").splitlines():
        line = raw_line.strip()
        if not line:
            continue

        try:
            record = json.loads(line)
        except json.JSONDecodeError:
            malformed_lines += 1
            continue

        if not isinstance(record, dict):
            malformed_lines += 1
            continue

        ts = _parse_iso_timestamp(str(record.get("timestamp", "")))
        if cutoff_utc is not None and ts is not None and ts < cutoff_utc:
            continue

        try:
            status_code = int(record.get("status", 0))
            req_time_sec = float(record.get("request_time", 0.0))
        except (TypeError, ValueError):
            malformed_lines += 1
            continue

        total_requests += 1
        req_time_ms = round(req_time_sec * 1000.0, 2)
        latencies_ms.append(req_time_ms)
        if req_time_ms >= slow_threshold_ms:
            slow_request_count += 1

        if 200 <= status_code < 300:
            status_buckets["2xx"] += 1
        elif 300 <= status_code < 400:
            status_buckets["3xx"] += 1
        elif 400 <= status_code < 500:
            status_buckets["4xx"] += 1
        elif 500 <= status_code < 600:
            status_buckets["5xx"] += 1
        else:
            status_buckets["other"] += 1

        if status_code >= 400:
            method = str(record.get("request_method", "UNKNOWN")).upper()
            uri = str(record.get("request_uri", "/"))
            failing_endpoints[(method, uri, status_code)] += 1

    error_total = status_buckets["4xx"] + status_buckets["5xx"]
    error_rate_pct = round((error_total / total_requests) * 100.0, 2) if total_requests > 0 else 0.0
    avg_ms = round(sum(latencies_ms) / len(latencies_ms), 2) if latencies_ms else 0.0
    max_ms = round(max(latencies_ms), 2) if latencies_ms else 0.0

    top_failing = [
        {"method": method, "uri": uri, "status": code, "count": count}
        for (method, uri, code), count in failing_endpoints.most_common(10)
    ]

    return {
        "log_exists": True,
        "total_requests": total_requests,
        "malformed_lines": malformed_lines,
        "status_buckets": status_buckets,
        "error_rate_pct": error_rate_pct,
        "latency_ms": {
            "avg": avg_ms,
            "p95": _percentile(latencies_ms, 95.0),
            "max": max_ms,
            "slow_threshold_ms": slow_threshold_ms,
            "slow_request_count": slow_request_count,
        },
        "top_failing_endpoints": top_failing,
    }


def parse_error_log(
    error_log_path: Path,
    *,
    cutoff_utc: datetime | None = None,
) -> dict[str, Any]:
    """Parses Nginx error log lines by severity level and upstream failure patterns."""
    by_level: Counter[str] = Counter()
    recent_errors: list[dict[str, str]] = []
    upstream_errors_count = 0
    total_entries = 0

    if not error_log_path.exists():
        return {
            "log_exists": False,
            "total_entries": 0,
            "by_level": {},
            "upstream_errors_count": 0,
            "recent_errors": [],
        }

    for raw_line in error_log_path.read_text(encoding="utf-8", errors="replace").splitlines():
        line = raw_line.strip()
        if not line:
            continue

        match = NGINX_ERROR_LINE_RE.match(line)
        if not match:
            continue

        ts = _parse_nginx_error_timestamp(match.group("timestamp"))
        if cutoff_utc is not None and ts is not None and ts < cutoff_utc:
            continue

        level = match.group("level").lower()
        message = match.group("message").strip()
        total_entries += 1
        by_level[level] += 1

        lower_msg = message.lower()
        if any(pat in lower_msg for pat in UPSTREAM_ERROR_PATTERNS):
            upstream_errors_count += 1

        recent_errors.append(
            {
                "timestamp_utc": ts.isoformat() if ts else match.group("timestamp"),
                "level": level,
                "message": message[:300],
            }
        )

    return {
        "log_exists": True,
        "total_entries": total_entries,
        "by_level": dict(sorted(by_level.items())),
        "upstream_errors_count": upstream_errors_count,
        "recent_errors": recent_errors[-10:],
    }


def build_summary(
    access_log_path: Path,
    error_log_path: Path,
    *,
    since_minutes: int | None = None,
    slow_threshold_ms: float = 500.0,
    now_utc: datetime | None = None,
) -> dict[str, Any]:
    """Builds the unified JSON diagnostic summary from Nginx access and error logs."""
    current_time = now_utc or datetime.now(UTC)
    cutoff_utc = (
        current_time - timedelta(minutes=since_minutes) if since_minutes is not None else None
    )

    access_summary = parse_access_log(
        access_log_path,
        cutoff_utc=cutoff_utc,
        slow_threshold_ms=slow_threshold_ms,
    )
    error_summary = parse_error_log(error_log_path, cutoff_utc=cutoff_utc)

    five_xx = access_summary["status_buckets"]["5xx"]
    four_xx = access_summary["status_buckets"]["4xx"]
    slow_count = access_summary["latency_ms"]["slow_request_count"]
    err_levels = error_summary["by_level"]
    has_critical_nginx_error = any(err_levels.get(lvl, 0) > 0 for lvl in CRITICAL_NGINX_LEVELS)

    if five_xx > 0 or has_critical_nginx_error or error_summary["upstream_errors_count"] > 0:
        overall_health = "[FAIL]"
    elif (
        four_xx > 0
        or slow_count > 0
        or err_levels.get("error", 0) > 0
        or access_summary["malformed_lines"] > 0
    ):
        overall_health = "[WARN]"
    else:
        overall_health = "[OK]"

    return {
        "generated_at_utc": current_time.isoformat(),
        "overall_health": overall_health,
        "window_minutes": since_minutes,
        "sources": {
            "access_log": str(access_log_path),
            "error_log": str(error_log_path),
        },
        "total_requests": access_summary["total_requests"],
        "malformed_access_lines": access_summary["malformed_lines"],
        "status_buckets": access_summary["status_buckets"],
        "error_rate_pct": access_summary["error_rate_pct"],
        "latency_ms": access_summary["latency_ms"],
        "top_failing_endpoints": access_summary["top_failing_endpoints"],
        "nginx_error_log_summary": error_summary,
    }


def build_parser() -> argparse.ArgumentParser:
    """Constructs CLI argument parser for ScenariGo log diagnostics."""
    parser = argparse.ArgumentParser(
        prog="parse_logs.py",
        description="Parse ScenariGo Nginx JSON access logs and error logs into a JSON summary.",
    )
    parser.add_argument(
        "--access-log",
        type=Path,
        default=Path("logs/nginx/access.json.log"),
        help="Path to Nginx JSON access log file",
    )
    parser.add_argument(
        "--error-log",
        type=Path,
        default=Path("logs/nginx/error.log"),
        help="Path to Nginx error log file",
    )
    parser.add_argument(
        "--since-minutes",
        type=int,
        default=None,
        help="Only include log entries within the last N minutes",
    )
    parser.add_argument(
        "--slow-threshold-ms",
        type=float,
        default=500.0,
        help="Latency threshold in milliseconds to flag slow requests (default: 500)",
    )
    parser.add_argument(
        "--output",
        type=Path,
        default=None,
        help="Optional output path to write the JSON summary report",
    )
    parser.add_argument(
        "--fail-on-5xx",
        action="store_true",
        help="Return exit code 1 if any HTTP 5xx or critical/upstream Nginx errors are detected",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    """CLI entrypoint returning POSIX exit status."""
    args = build_parser().parse_args(argv)
    summary = build_summary(
        access_log_path=args.access_log,
        error_log_path=args.error_log,
        since_minutes=args.since_minutes,
        slow_threshold_ms=args.slow_threshold_ms,
    )

    rendered = json.dumps(summary, indent=2)
    print(rendered)

    if args.output is not None:
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(f"{rendered}\n", encoding="utf-8")

    if args.fail_on_5xx and summary["overall_health"] == "[FAIL]":
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
