#!/usr/bin/env python3
"""Generate sanitized Sub2API activity cards from dashboard snapshot-v2 JSON.

The raw admin response is reduced to a small allowlisted data model before any
SVG is built.  Only calendar dates, request counts, and token counts survive
that boundary; account, model, group, balance, and billing details are ignored.
"""

from __future__ import annotations

import argparse
import json
import math
import os
import socket
import ssl
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any, Mapping, Sequence


if __package__:
    from . import activity
else:
    import activity

ActivityCardError = activity.ActivityCardError
ActivityPoint = activity.ActivityPoint
ActivitySnapshot = activity.ActivitySnapshot
DISPLAY_TIMEZONE = activity.DISPLAY_TIMEZONE
MAX_COUNTER = activity.MAX_COUNTER
OUTPUT_FILENAMES = activity.OUTPUT_FILENAMES
_utc_now = activity._utc_now
_parse_counter = activity._parse_counter
build_cards = activity.build_cards
write_cards_atomically = activity.write_cards_atomically
format_compact = activity.format_compact
render_svg = activity.render_svg
window_series = activity.window_series
weekly_daily_averages = activity.weekly_daily_averages

USER_AGENT = "sub2api-activity-card/1.0 profile"
MAX_RESPONSE_BYTES = 2 * 1024 * 1024
MAX_ERROR_RESPONSE_BYTES = 16 * 1024
MAX_RAW_POINTS = 1_000
ROLLING_DAYS = 90
MAX_UNIQUE_POINTS = ROLLING_DAYS
DEFAULT_TIMEOUT_SECONDS = 15
TOKEN_FIELDS = (
    "input_tokens",
    "output_tokens",
    "cache_creation_tokens",
    "cache_read_tokens",
    "total_tokens",
)


class FetchError(ActivityCardError):
    def __init__(self, message: str, category: str, *, retryable: bool = False, status: int = 0):
        super().__init__(message)
        self.category = category
        self.retryable = retryable
        self.status = status


def _network_error(error: BaseException) -> FetchError:
    reason = error.reason if isinstance(error, urllib.error.URLError) else error
    if isinstance(reason, ssl.SSLError):
        return FetchError("snapshot fetch failed", "tls")
    if isinstance(reason, TimeoutError):
        return FetchError("snapshot fetch failed", "timeout", retryable=True)
    if isinstance(reason, socket.gaierror):
        return FetchError("snapshot fetch failed", "dns", retryable=True)
    return FetchError("snapshot fetch failed", "network", retryable=True)


class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Prevent a privileged API key from being forwarded through redirects."""

    def redirect_request(
        self,
        req: urllib.request.Request,
        fp: Any,
        code: int,
        msg: str,
        headers: Mapping[str, str],
        newurl: str,
    ) -> None:
        return None


def _reject_duplicate_keys(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise ActivityCardError("snapshot response is invalid")
        result[key] = value
    return result


def _decode_json(raw: bytes) -> Mapping[str, Any]:
    if len(raw) > MAX_RESPONSE_BYTES:
        raise ActivityCardError("snapshot response is too large")
    try:
        decoded = raw.decode("utf-8", errors="strict")
        payload = json.loads(decoded, object_pairs_hook=_reject_duplicate_keys)
    except ActivityCardError:
        raise
    except (UnicodeError, json.JSONDecodeError, ValueError):
        raise ActivityCardError("snapshot response is invalid") from None
    if not isinstance(payload, dict):
        raise ActivityCardError("snapshot response is invalid")
    return payload


def load_snapshot_file(path: Path) -> Mapping[str, Any]:
    """Load a bounded local fixture or captured snapshot."""

    try:
        if not path.is_file():
            raise ActivityCardError("snapshot input is unavailable")
        with path.open("rb") as stream:
            raw = stream.read(MAX_RESPONSE_BYTES + 1)
    except ActivityCardError:
        raise
    except OSError:
        raise ActivityCardError("snapshot input is unavailable") from None
    return _decode_json(raw)


def _validate_snapshot_url(value: str) -> urllib.parse.SplitResult:
    if (
        not isinstance(value, str)
        or not value
        or value != value.strip()
        or any(ord(character) < 32 for character in value)
    ):
        raise ActivityCardError("SUB2API_SNAPSHOT_URL is missing or invalid")

    try:
        parsed = urllib.parse.urlsplit(value)
        port = parsed.port
    except ValueError:
        raise ActivityCardError("SUB2API_SNAPSHOT_URL is missing or invalid") from None

    if (
        parsed.scheme != "https"
        or not parsed.hostname
        or parsed.username is not None
        or parsed.password is not None
        or parsed.query
        or parsed.fragment
        or (parsed.path and not parsed.path.startswith("/"))
        or (port is not None and not 1 <= port <= 65_535)
    ):
        raise ActivityCardError("SUB2API_SNAPSHOT_URL is missing or invalid")
    return parsed


def build_snapshot_url(snapshot_url: str, *, as_of: date | None = None) -> str:
    """Build the fixed, privacy-minimal rolling-window dashboard query."""

    parsed = _validate_snapshot_url(snapshot_url)
    path = parsed.path
    if path in ("", "/"):
        path = "/api/v1/admin/dashboard/snapshot-v2"
    user_id = os.environ.get("SUB2API_USER_ID", "")
    if not 1 <= len(user_id) <= 19 or not user_id.isascii() or not user_id.isdecimal() or not 0 < int(user_id) < 2**63:
        raise ActivityCardError("SUB2API_USER_ID is missing or invalid")
    reference_day = as_of or _utc_now().astimezone(DISPLAY_TIMEZONE).date()
    if isinstance(reference_day, datetime) or not isinstance(reference_day, date):
        raise ActivityCardError("snapshot date is invalid")

    end_day = reference_day - timedelta(days=1)
    start_day = reference_day - timedelta(days=ROLLING_DAYS)
    query = urllib.parse.urlencode(
        (
            ("start_date", start_day.isoformat()),
            ("end_date", end_day.isoformat()),
            ("granularity", "day"),
            ("timezone", "Asia/Shanghai"),
            ("user_id", user_id),
            ("include_stats", "false"),
            ("include_trend", "true"),
            ("include_model_stats", "false"),
            ("include_group_stats", "false"),
            ("include_users_trend", "false"),
        )
    )
    return urllib.parse.urlunsplit(parsed._replace(path=path, query=query))


def _validate_api_key(value: str | None) -> str:
    if (
        not isinstance(value, str)
        or not value
        or len(value) > 4_096
        or "\r" in value
        or "\n" in value
    ):
        raise ActivityCardError("SUB2API_ADMIN_API_KEY is missing or invalid")
    return value


def _validate_timeout(value: float) -> float:
    if (
        isinstance(value, bool)
        or not isinstance(value, (int, float))
        or not math.isfinite(value)
        or value <= 0
        or value > 60
    ):
        raise ActivityCardError("timeout is invalid")
    return float(value)


def build_user_agent(waf_bypass_token: str | None = None) -> str:
    """Use an optional secret suffix while existing ESA rules are migrated."""

    if waf_bypass_token in (None, ""):
        return USER_AGENT
    if (
        not isinstance(waf_bypass_token, str)
        or not 32 <= len(waf_bypass_token) <= 256
        or any(
            not (c.isascii() and (c.isalnum() or c in "_-"))
            for c in waf_bypass_token
        )
    ):
        raise ActivityCardError("SUB2API_WAF_BYPASS_TOKEN is invalid")
    return f"{USER_AGENT}/{waf_bypass_token}"


def _read_safe_http_error_code(error: urllib.error.HTTPError) -> str | None:
    """Read only a bounded, allowlisted error code for safe diagnostics."""

    try:
        raw = error.read(MAX_ERROR_RESPONSE_BYTES + 1)
        if len(raw) > MAX_ERROR_RESPONSE_BYTES:
            return None
        payload = json.loads(raw.decode("utf-8", errors="strict"))
    except (AttributeError, OSError, UnicodeError, json.JSONDecodeError, ValueError):
        return None
    if not isinstance(payload, dict):
        return None
    code = payload.get("code")
    if isinstance(code, str) and code in {
        "ADMIN_COMPLIANCE_ACK_REQUIRED",
        "FORBIDDEN",
        "INVALID_ADMIN_KEY",
        "UNAUTHORIZED",
    }:
        return code
    return None


def _safe_http_error_message(error: urllib.error.HTTPError) -> str:
    code = _read_safe_http_error_code(error)
    if code == "INVALID_ADMIN_KEY":
        return "snapshot administrator key was rejected"
    if code == "UNAUTHORIZED":
        return "snapshot authentication header was not received"
    if code == "ADMIN_COMPLIANCE_ACK_REQUIRED" or error.code == 423:
        return "snapshot administrator compliance acknowledgement is required"
    if error.code == 401:
        return "snapshot authentication failed"
    if error.code == 403:
        return "snapshot request was forbidden"
    if error.code == 404:
        return "snapshot endpoint was not found"
    if error.code == 429:
        return "snapshot request was rate limited"
    return "snapshot fetch failed"


def _fetch_snapshot_once(
    snapshot_url: str,
    api_key: str | None,
    timeout_seconds: float = DEFAULT_TIMEOUT_SECONDS,
    opener: Any | None = None,
    *,
    as_of: date | None = None,
    waf_bypass_token: str | None = None,
) -> Mapping[str, Any]:
    """Fetch one bounded snapshot-v2 response without exposing credentials."""

    url = build_snapshot_url(snapshot_url, as_of=as_of)
    key = _validate_api_key(api_key)
    timeout = _validate_timeout(timeout_seconds)
    headers = {
        "Accept": "application/json",
        "Accept-Encoding": "identity",
        "User-Agent": build_user_agent(waf_bypass_token),
        "x-api-key": key,
    }
    request = urllib.request.Request(
        url,
        headers=headers,
        method="GET",
    )
    client = opener or urllib.request.build_opener(_NoRedirectHandler())

    try:
        with client.open(request, timeout=timeout) as response:
            status = getattr(response, "status", None)
            if status is None:
                status = response.getcode()
            if status != 200:
                raise FetchError("snapshot endpoint returned an invalid response", "http")
            if response.headers.get_content_type() != "application/json":
                raise FetchError("snapshot endpoint returned an invalid response", "content_type")

            content_length = response.headers.get("Content-Length")
            if content_length is not None:
                try:
                    parsed_length = int(content_length)
                except ValueError:
                    raise ActivityCardError(
                        "snapshot endpoint returned an invalid response"
                    ) from None
                if parsed_length < 0 or parsed_length > MAX_RESPONSE_BYTES:
                    raise ActivityCardError("snapshot response is too large")

            raw = response.read(MAX_RESPONSE_BYTES + 1)
    except ActivityCardError:
        raise
    except urllib.error.HTTPError as error:
        message = _safe_http_error_message(error)
        error.close()
        raise FetchError(message, "http", status=error.code,
                         retryable=error.code in {408, 429, 500, 502, 503, 504}
                         and message in {"snapshot fetch failed", "snapshot request was rate limited"}) from None
    except (urllib.error.URLError, TimeoutError, OSError) as error:
        raise _network_error(error) from None
    except Exception:
        raise FetchError("snapshot fetch failed", "internal") from None

    try:
        return _decode_json(raw)
    except ActivityCardError as error:
        category = "response_size" if len(raw) > MAX_RESPONSE_BYTES else "json"
        raise FetchError(str(error), category) from None


def fetch_snapshot(
    snapshot_url: str,
    api_key: str | None,
    timeout_seconds: float = DEFAULT_TIMEOUT_SECONDS,
    opener: Any | None = None,
    *,
    as_of: date | None = None,
    waf_bypass_token: str | None = None,
) -> Mapping[str, Any]:
    """Retry only transient read failures, emitting fixed-category diagnostics."""
    # Freeze the calendar across retries, including a local-midnight rollover.
    as_of = as_of or _utc_now().astimezone(DISPLAY_TIMEZONE).date()
    for attempt in range(1, 4):
        started = time.monotonic()
        category, status, retry = "success", 200, False
        try:
            return _fetch_snapshot_once(snapshot_url, api_key, timeout_seconds, opener,
                                        as_of=as_of, waf_bypass_token=waf_bypass_token)
        except FetchError as error:
            category, status = error.category, error.status
            retry = error.retryable and attempt < 3
            if not retry:
                raise
        except ActivityCardError:
            category, status = "validation", 0
            raise
        finally:
            elapsed = min(999999, max(0, int((time.monotonic() - started) * 1000)))
            print(f"card-diag source=sub2api attempt={attempt} category={category} "
                  f"http={status} elapsed_ms={elapsed} retry={int(retry)}", file=sys.stderr)
        time.sleep(2 ** attempt)
    raise ActivityCardError("snapshot fetch failed")


def _checked_sum(left: int, right: int) -> int:
    total = left + right
    if total > MAX_COUNTER:
        raise ActivityCardError("snapshot response is invalid")
    return total


def _parse_day(value: Any) -> date:
    if not isinstance(value, str) or len(value) != 10:
        raise ActivityCardError("snapshot response is invalid")
    try:
        parsed = date.fromisoformat(value)
    except ValueError:
        raise ActivityCardError("snapshot response is invalid") from None
    if parsed.isoformat() != value:
        raise ActivityCardError("snapshot response is invalid")
    return parsed


def _parse_point(raw: Any) -> ActivityPoint:
    if not isinstance(raw, Mapping):
        raise ActivityCardError("snapshot response is invalid")

    day = _parse_day(raw.get("date"))
    requests = _parse_counter(raw.get("requests"))
    token_values: dict[str, int] = {}
    for key in TOKEN_FIELDS[:-1]:
        token_values[key] = _parse_counter(raw.get(key, 0))

    if "total_tokens" in raw:
        token_values["total_tokens"] = _parse_counter(raw["total_tokens"])
    else:
        total = 0
        for key in TOKEN_FIELDS[:-1]:
            total = _checked_sum(total, token_values[key])
        token_values["total_tokens"] = total

    return ActivityPoint(day=day, requests=requests, **token_values)


def _merge_points(left: ActivityPoint, right: ActivityPoint) -> ActivityPoint:
    if left.day != right.day:
        raise ActivityCardError("snapshot response is invalid")
    return ActivityPoint(
        day=left.day,
        requests=_checked_sum(left.requests, right.requests),
        input_tokens=_checked_sum(left.input_tokens, right.input_tokens),
        output_tokens=_checked_sum(left.output_tokens, right.output_tokens),
        cache_creation_tokens=_checked_sum(
            left.cache_creation_tokens, right.cache_creation_tokens
        ),
        cache_read_tokens=_checked_sum(
            left.cache_read_tokens, right.cache_read_tokens
        ),
        total_tokens=_checked_sum(left.total_tokens, right.total_tokens),
    )


def parse_snapshot(payload: Mapping[str, Any]) -> ActivitySnapshot:
    """Validate snapshot-v2 and return only allowlisted aggregate activity."""

    if (
        not isinstance(payload, Mapping)
        or isinstance(payload.get("code"), bool)
        or payload.get("code") != 0
    ):
        raise ActivityCardError("snapshot response is invalid")
    data = payload.get("data")
    if not isinstance(data, Mapping):
        raise ActivityCardError("snapshot response is invalid")
    raw_trend = data.get("trend")
    if not isinstance(raw_trend, list) or len(raw_trend) > MAX_RAW_POINTS:
        raise ActivityCardError("snapshot response is invalid")

    by_day: dict[date, ActivityPoint] = {}
    for raw_point in raw_trend:
        point = _parse_point(raw_point)
        existing = by_day.get(point.day)
        by_day[point.day] = point if existing is None else _merge_points(existing, point)

    if len(by_day) > MAX_UNIQUE_POINTS:
        raise ActivityCardError("snapshot response is invalid")
    points = tuple(by_day[day] for day in sorted(by_day))

    derived_requests = 0
    derived_tokens = 0
    for point in points:
        derived_requests = _checked_sum(derived_requests, point.requests)
        derived_tokens = _checked_sum(derived_tokens, point.total_tokens)

    return ActivitySnapshot(
        total_requests=derived_requests,
        total_tokens=derived_tokens,
        points=points,
    )


def generate_cards_from_payload(
    payload: Mapping[str, Any],
    output_dir: Path,
    *,
    generated_at: datetime | None = None,
) -> ActivitySnapshot:
    rendered_at = generated_at or _utc_now()
    snapshot = parse_snapshot(payload)
    cards = build_cards(snapshot, generated_at=rendered_at)
    write_cards_atomically(cards, output_dir)
    return snapshot


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Generate sanitized light and dark Sub2API activity cards."
    )
    parser.add_argument(
        "--input-json",
        type=Path,
        help="Read a local snapshot-v2 JSON fixture instead of HTTPS.",
    )
    parser.add_argument(
        "--output-dir",
        type=Path,
        default=Path("assets/status"),
        help="Directory for generated SVG files (default: assets/status)",
    )
    parser.add_argument(
        "--timeout-seconds",
        type=float,
        default=DEFAULT_TIMEOUT_SECONDS,
        help="HTTPS request timeout (default: 15)",
    )
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    args = _build_parser().parse_args(argv)
    try:
        generated_at = _utc_now()
        if args.input_json is not None:
            payload = load_snapshot_file(args.input_json)
        else:
            payload = fetch_snapshot(
                os.environ.get("SUB2API_SNAPSHOT_URL", ""),
                os.environ.get("SUB2API_ADMIN_API_KEY"),
                timeout_seconds=args.timeout_seconds,
                waf_bypass_token=os.environ.get("SUB2API_WAF_BYPASS_TOKEN"),
                as_of=generated_at.astimezone(DISPLAY_TIMEZONE).date(),
            )
        snapshot = generate_cards_from_payload(payload, args.output_dir, generated_at=generated_at)
    except ActivityCardError as error:
        print(f"activity-card: {error}", file=sys.stderr)
        return 1

    print(
        "activity-card: generated 2 sanitized cards "
        f"from {len(snapshot.points)} daily samples"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
