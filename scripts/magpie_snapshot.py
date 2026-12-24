"""Versioned contract between the private Magpie exporter and the profile job."""

from datetime import datetime, timedelta
import json
import re
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler

from .activity import ActivityPoint, ActivitySnapshot, DISPLAY_TIMEZONE

LIMIT = 64 * 1024
PUBLIC_NAMES = {
    "astra": "GPT · Astra",
    "sol": "GPT · Sol",
    "terra": "GPT · Terra",
    "luna": "GPT · Luna",
    "neon": "Gemini · Neon",
    "carbon": "Gemini · Carbon",
    "argon": "Gemini · Argon",
    "opus": "Claude Opus",
    "sonnet": "Claude Sonnet",
    "deepseek-flash": "DeepSeek Flash",
    "other": "Other",
}


class SnapshotError(ValueError):
    """Only fixed diagnostic codes may reach stderr."""


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


def check_https(url):
    parsed = urlsplit(url)
    if (parsed.scheme != "https" or not parsed.hostname or parsed.username is not None
            or parsed.query or parsed.fragment or not parsed.path.startswith("/")
            or re.search(r"[\x00-\x20\\]", url) or parsed.port == 0):
        raise SnapshotError("configuration")


def _unique(pairs):
    obj = dict(pairs)
    if len(pairs) != len(obj):
        raise SnapshotError("schema")
    return obj


def decode(raw):
    if not 0 < len(raw) <= LIMIT:
        raise SnapshotError("size")
    try:
        return json.loads(raw.decode("utf-8"), object_pairs_hook=_unique)
    except (ValueError, RecursionError):
        raise SnapshotError("schema") from None


def _fields(obj, keys):
    if type(obj) is not dict or set(obj) != set(keys):
        raise SnapshotError("schema")


def _counts(obj):
    calls, tokens = obj["calls"], obj["tokens"]
    if (type(calls) is not int or type(tokens) is not int
            or not 0 <= calls <= 10**9 or not calls <= tokens <= 10**16
            or bool(calls) != bool(tokens)):
        raise SnapshotError("counters")
    return calls, tokens


def parse(data, now):
    _fields(data, ("schema_version", "timezone", "generated_at", "through", "days", "families_30d"))
    if (type(data["schema_version"]) is not int or data["schema_version"] != 1
            or data["timezone"] != "Asia/Shanghai" or type(data["generated_at"]) is not str):
        raise SnapshotError("schema")
    today = now.astimezone(DISPLAY_TIMEZONE).date()
    try:
        stamp = datetime.fromisoformat(data["generated_at"])
    except ValueError:
        raise SnapshotError("schema") from None
    if (stamp.utcoffset() != timedelta(hours=8) or stamp.date() != today
            or stamp > now + timedelta(minutes=5)
            or data["through"] != (today - timedelta(days=1)).isoformat()):
        raise SnapshotError("stale")
    days = data["days"]
    if type(days) is not list or len(days) != 90:
        raise SnapshotError("coverage")
    points = []
    for i, obj in enumerate(days):
        _fields(obj, ("date", "calls", "tokens"))
        day = today - timedelta(days=90 - i)
        if obj["date"] != day.isoformat():
            raise SnapshotError("coverage")
        calls, tokens = _counts(obj)
        points.append(ActivityPoint(day, calls, 0, 0, 0, 0, tokens))
    if not any(p.requests for p in points):
        raise SnapshotError("empty")
    families = data["families_30d"]
    if type(families) is not dict or not families.keys() <= PUBLIC_NAMES.keys():
        raise SnapshotError("families")
    rows = []
    for family, obj in families.items():
        _fields(obj, ("calls", "tokens"))
        calls, tokens = _counts(obj)
        if not calls:
            raise SnapshotError("counters")
        rows.append((PUBLIC_NAMES[family], calls, tokens))
    if (sum(r[1] for r in rows) != sum(p.requests for p in points[-30:])
            or sum(r[2] for r in rows) != sum(p.total_tokens for p in points[-30:])):
        raise SnapshotError("totals")
    ranked = sorted((r for r in rows if r[0] != "Other"), key=lambda r: (-r[1], -r[2], r[0]))[:5]
    rest = [r for r in rows if r not in ranked]
    if rest:
        ranked.append(("Other", sum(r[1] for r in rest), sum(r[2] for r in rest)))
    return ActivitySnapshot(sum(p.requests for p in points), sum(p.total_tokens for p in points),
                            tuple(points), tuple(ranked))
