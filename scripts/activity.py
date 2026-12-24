"""Shared, privacy-bounded activity card data and rendering."""

from __future__ import annotations

from html import escape
import os
import tempfile
import xml.etree.ElementTree as ET
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta, timezone
from decimal import Decimal, ROUND_HALF_UP
from pathlib import Path
from typing import Any, Sequence

DISPLAY_TIMEZONE = timezone(timedelta(hours=8))
DISPLAY_WINDOWS = (7, 30, 90)
MAX_COUNTER = 10**30
OUTPUT_FILENAMES = {
    "light": "sub2api-activity-light.svg",
    "dark": "sub2api-activity-dark.svg",
}


class ActivityCardError(RuntimeError):
    """A safe-to-display activity-card generation error."""


@dataclass(frozen=True)
class ActivityPoint:
    day: date
    requests: int
    input_tokens: int
    output_tokens: int
    cache_creation_tokens: int
    cache_read_tokens: int
    total_tokens: int


@dataclass(frozen=True)
class ActivitySnapshot:
    total_requests: int
    total_tokens: int
    points: tuple[ActivityPoint, ...]
    # None selects the original Sub2API layout. Empty means a quiet 30 days.
    ranking: tuple[tuple[str, int, int], ...] | None = None


@dataclass(frozen=True)
class Theme:
    background: str
    border: str
    text: str
    muted: str
    grid: str
    badge_background: str
    badge_text: str
    requests: str
    tokens: str


THEMES = {
    "light": Theme(
        background="#ffffff",
        border="#d0d7de",
        text="#1f2328",
        muted="#656d76",
        grid="#d8dee4",
        badge_background="#ddf4ff",
        badge_text="#0969da",
        requests="#0969da",
        tokens="#8250df",
    ),
    "dark": Theme(
        background="#0d1117",
        border="#30363d",
        text="#e6edf3",
        muted="#8b949e",
        grid="#30363d",
        badge_background="#122d42",
        badge_text="#58a6ff",
        requests="#58a6ff",
        tokens="#bc8cff",
    ),
}


def _parse_counter(value: Any) -> int:
    if (
        isinstance(value, bool)
        or not isinstance(value, int)
        or value < 0
        or value > MAX_COUNTER
    ):
        raise ActivityCardError("snapshot response is invalid")
    return value


def format_compact(value: int) -> str:
    """Format a non-negative counter without converting large integers to float."""

    _parse_counter(value)
    units = (
        (10**15, "Q"),
        (10**12, "T"),
        (10**9, "B"),
        (10**6, "M"),
        (10**3, "K"),
    )
    for threshold, suffix in units:
        if value >= threshold:
            scaled = Decimal(value) / Decimal(threshold)
            decimals = 2 if scaled < 10 else 1 if scaled < 100 else 0
            quantum = Decimal(1).scaleb(-decimals)
            rendered = format(scaled.quantize(quantum, rounding=ROUND_HALF_UP), "f")
            rendered = rendered.rstrip("0").rstrip(".") if "." in rendered else rendered
            return f"{rendered}{suffix}"
    return f"{value:,}"


def _series_coordinates(
    values: Sequence[int | float],
    *,
    left: float,
    top: float,
    width: float,
    height: float,
) -> list[tuple[float, float]]:
    if not values:
        return []
    maximum = max(values)
    if len(values) == 1:
        x_values = [left + width / 2]
    else:
        x_values = [left + width * index / (len(values) - 1) for index in range(len(values))]
    if maximum == 0:
        y_values = [top + height for _ in values]
    else:
        y_values = [top + height - height * value / maximum for value in values]
    return list(zip(x_values, y_values, strict=True))


def _render_chart(
    *,
    label: str,
    values: Sequence[int | float],
    top: int,
    color: str,
    theme: Theme,
    left: float = 246.0,
    width: float = 408.0,
) -> list[str]:
    plot_top = float(top + 12)
    height = 38.0
    bottom = plot_top + height
    maximum = max(values, default=0)
    peak_label = "&lt;1" if 0 < maximum < 1 else format_compact(round(maximum))
    lines = [
        f'<text class="chart-label" x="{left}" y="{top}" fill="{theme.text}">{label}</text>',
        (
            f'<text class="chart-peak" x="{left + width}" y="{top}" text-anchor="end" '
            f'fill="{theme.muted}">peak {peak_label}</text>'
        ),
    ]
    for fraction in (0.0, 0.5, 1.0):
        y = plot_top + height * fraction
        lines.append(
            f'<line x1="{left}" y1="{y:.1f}" x2="{left + width}" y2="{y:.1f}" '
            f'stroke="{theme.grid}" stroke-opacity="0.7"/>'
        )

    coordinates = _series_coordinates(
        values,
        left=left,
        top=plot_top,
        width=width,
        height=height,
    )
    if not coordinates or maximum == 0:
        lines.append(
            f'<text class="empty" x="{left + width / 2}" y="{plot_top + 25:.1f}" '
            f'text-anchor="middle" fill="{theme.muted}">No activity</text>'
        )
        return lines

    points = " ".join(f"{x:.1f},{y:.1f}" for x, y in coordinates)
    if len(coordinates) > 1 and maximum > 0:
        area_points = f"{left:.1f},{bottom:.1f} {points} {left + width:.1f},{bottom:.1f}"
        lines.append(
            f'<polygon points="{area_points}" fill="{color}" fill-opacity="0.12"/>'
        )
    lines.append(
        f'<polyline points="{points}" fill="none" stroke="{color}" '
        'stroke-width="2.4" stroke-linecap="round" stroke-linejoin="round"/>'
    )
    last_x, last_y = coordinates[-1]
    lines.append(
        f'<circle cx="{last_x:.1f}" cy="{last_y:.1f}" r="3.2" '
        f'fill="{theme.background}" stroke="{color}" stroke-width="2"/>'
    )
    return lines


def _utc_now() -> datetime:
    return datetime.now(UTC)


def window_series(snapshot: ActivitySnapshot, as_of: date, days: int) -> tuple[list[int], list[int]]:
    """Use completed UTC+8 days; missing daily rows represent no recorded usage."""

    if days not in DISPLAY_WINDOWS:
        raise ActivityCardError("activity window is invalid")
    by_day = {point.day: point for point in snapshot.points}
    requests, tokens = [], []
    for offset in range(days, 0, -1):
        point = by_day.get(as_of - timedelta(days=offset))
        requests.append(point.requests if point else 0)
        tokens.append(point.total_tokens if point else 0)
    return requests, tokens


def weekly_daily_averages(values: Sequence[int]) -> list[float]:
    """Smooth consecutive seven-day bins without inflating the partial bin."""

    return [sum(values[i:i + 7]) / len(values[i:i + 7]) for i in range(0, len(values), 7)]


def _ranking(rows: tuple[tuple[str, int, int], ...], theme: Theme) -> list[str]:
    """Display the full served model ID, keeping the version visible."""
    lines = [
        f'<line x1="24" y1="306" x2="654" y2="306" stroke="{theme.grid}"/>',
        f'<text x="24" y="327" font-size="12" class="metric" fill="{theme.text}">30D · Top models by calls</text>',
        f'<text x="425" y="327" class="metric-label" text-anchor="end" fill="{theme.requests}">CALLS</text>',
        f'<text x="654" y="327" class="metric-label" text-anchor="end" fill="{theme.tokens}">TOKENS</text>',
    ]
    if not rows:
        lines.append(f'<text x="24" y="351" class="empty" fill="{theme.muted}">No activity</text>')
        return lines
    for i, (label, calls, tokens) in enumerate(rows):
        y = 351 + i * 24
        size = min(12, 163 / (0.66 * len(label)))
        rank = str(i + 1) if label != "Other" else "–"
        lines.extend([
            f'<text x="24" y="{y}" font-size="11" fill="{theme.muted}">{rank}</text>',
            f'<text x="46" y="{y}" font-size="{size:.1f}" class="metric" fill="{theme.text}">{escape(label)}</text>',
        ])
        for col, left, right, color, value in (
            (1, 219, 425, theme.requests, calls), (2, 449, 654, theme.tokens, tokens)
        ):
            width = 138
            bar = max(1, width * value / max(row[col] for row in rows))
            number = f"{value:,}" if col == 1 and value < 1000000 else format_compact(value)
            lines.extend([
                f'<rect x="{left}" y="{y-8}" width="{width}" height="6" rx="3" fill="{theme.grid}" fill-opacity="0.55"/>',
                f'<rect x="{left}" y="{y-8}" width="{bar:.1f}" height="6" rx="3" fill="{color}"/>',
                f'<text x="{right}" y="{y}" text-anchor="end" class="metric" font-size="12" fill="{theme.text}">{number}</text>',
            ])
    return lines


def render_svg(
    snapshot: ActivitySnapshot,
    theme_name: str,
    *,
    generated_at: datetime | None = None,
) -> str:
    if theme_name not in THEMES or not isinstance(snapshot, ActivitySnapshot):
        raise ActivityCardError("could not render activity card")
    rendered_at = generated_at or _utc_now()
    if rendered_at.tzinfo is None:
        raise ActivityCardError("could not render activity card")
    rendered_at = rendered_at.astimezone(DISPLAY_TIMEZONE)
    updated_label = rendered_at.strftime("%Y-%m-%d %H:%M UTC+8")
    theme = THEMES[theme_name]
    magpie = snapshot.ranking is not None
    title = "AI Activity" if magpie else "Self-hosted AI Gateway"
    source = "Magpie" if magpie else "powered by Sub2API"
    units = "Calls" if magpie else "Requests"
    context = "INCLUDES CACHE" if magpie else "PERSONAL"
    extra = 44 + 24 * max(1, len(snapshot.ranking or ())) if magpie else 0
    height = 336 + extra

    lines = [
        '<?xml version="1.0" encoding="UTF-8"?>',
        (
            f'<svg xmlns="http://www.w3.org/2000/svg" width="680" height="{height}" '
            f'viewBox="0 0 680 {height}" role="img" '
            'aria-labelledby="activity-title activity-description">'
        ),
        f'<title id="activity-title">{title if magpie else title + " Activity"}</title>',
        (
            '<desc id="activity-description">'
            f'Personal {units.lower()} and tokens over the last 7, 30, and 90 completed UTC+8 days. '
            f'Each chart is independently scaled. Updated {updated_label}.'
            '</desc>'
        ),
        (
            '<style>'
            'text{font-family:-apple-system,BlinkMacSystemFont,"Segoe UI",sans-serif}'
            '.title{font-size:19px;font-weight:700}'
            '.badge{font-size:12px;font-weight:700}'
            '.metric-label{font-size:10px;font-weight:700}'
            '.metric{font-weight:700}'
            '.chart-label{font-size:10px;font-weight:650}'
            '.chart-peak,.footer,.empty{font-size:10px}'
            '</style>'
        ),
        (
            f'<rect x="0.5" y="0.5" width="679" height="{height - 1}" rx="8" '
            f'fill="{theme.background}" stroke="{theme.border}"/>'
        ),
        (
            f'<text class="title" x="24" y="31" fill="{theme.text}">'
            f'{title}</text>'
        ),
        f'<text class="footer" x="654" y="30" text-anchor="end" fill="{theme.muted}">{context} · UTC+8 DAYS</text>',
        f'<line x1="24" y1="45" x2="654" y2="45" stroke="{theme.grid}"/>',
    ]
    for index, days in enumerate(DISPLAY_WINDOWS):
        left = 24 + index * 220
        request_values, token_values = window_series(snapshot, rendered_at.date(), days)
        request_label = format_compact(sum(request_values))
        token_label = format_compact(sum(token_values))
        request_size = min(25, 180 / max(1, len(request_label)) / 0.65)
        token_size = min(25, 180 / max(1, len(token_label)) / 0.65)
        start = (rendered_at.date() - timedelta(days=days)).strftime("%b %d")
        end = (rendered_at.date() - timedelta(days=1)).strftime("%b %d")
        if index:
            lines.append(f'<line x1="{left - 13}" y1="58" x2="{left - 13}" y2="291" stroke="{theme.grid}"/>')
        lines.extend([
            f'<text class="badge" x="{left}" y="67" fill="{theme.badge_text}">{days}D</text>',
            f'<text class="footer" x="{left + 190}" y="67" text-anchor="end" fill="{theme.muted}">{start} - {end}</text>',
            f'<text class="metric-label" x="{left}" y="94" fill="{theme.muted}">{units.upper()}</text>',
            f'<text class="metric" font-size="{request_size:.1f}" x="{left}" y="120" fill="{theme.text}">{request_label}</text>',
            f'<text class="metric-label" x="{left}" y="200" fill="{theme.muted}">TOKENS</text>',
            f'<text class="metric" font-size="{token_size:.1f}" x="{left}" y="226" fill="{theme.text}">{token_label}</text>',
        ])
        if days == 90:
            request_values = weekly_daily_averages(request_values)
            token_values = weekly_daily_averages(token_values)
        for label, values, top, color in (
            (f"{units} / day", request_values, 137, theme.requests),
            ("Tokens / day", token_values, 243, theme.tokens),
        ):
            lines.extend(_render_chart(label=label, values=values, top=top,
                                       color=color, theme=theme, left=left, width=190))
    if magpie:
        lines.extend(_ranking(snapshot.ranking or (), theme))
    lines.extend(
        [
            (
                f'<text class="footer" x="24" y="{321 + extra}" fill="{theme.muted}">'
                f'{source} · Updated {updated_label}</text>'
            ),
            f'<text class="footer" x="654" y="{321 + extra}" text-anchor="end" fill="{theme.muted}">90D: weekly daily avg · separate scales</text>',
            '</svg>',
        ]
    )
    svg = "\n".join(lines) + "\n"
    try:
        ET.fromstring(svg)
    except ET.ParseError:
        raise ActivityCardError("could not render activity card") from None
    return svg


def build_cards(
    snapshot: ActivitySnapshot,
    *,
    generated_at: datetime | None = None,
) -> dict[str, str]:
    return {
        OUTPUT_FILENAMES[theme_name]: render_svg(
            snapshot,
            theme_name,
            generated_at=generated_at,
        )
        for theme_name in OUTPUT_FILENAMES
    }


def write_cards_atomically(cards: Mapping[str, str], output_dir: Path) -> None:
    staged: dict[Path, Path] = {}
    try:
        output_dir.mkdir(parents=True, exist_ok=True)
        for filename, content in cards.items():
            destination = output_dir / filename
            with tempfile.NamedTemporaryFile(
                mode="w",
                encoding="utf-8",
                newline="\n",
                prefix=f".{filename}.",
                suffix=".tmp",
                dir=output_dir,
                delete=False,
            ) as temporary:
                temporary.write(content)
                temporary.flush()
                os.fsync(temporary.fileno())
                staged[destination] = Path(temporary.name)

        for destination, temporary_path in staged.items():
            os.replace(temporary_path, destination)
            destination.chmod(0o644)
    except Exception:
        raise ActivityCardError("could not write activity cards") from None
    finally:
        for temporary_path in staged.values():
            try:
                temporary_path.unlink(missing_ok=True)
            except OSError:
                pass
