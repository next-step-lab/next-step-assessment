#!/usr/bin/env python3
"""Refresh README download badges and star-growth charts from GitHub's REST API.

The script is self-contained (Python 3.9+ standard library only) and is meant to
run inside each repository's GitHub Actions workflow. It:

  * sums `download_count` for every asset across all published releases;
  * reads every stargazer's `starred_at` timestamp;
  * writes theme-aware badge and chart SVGs plus machine-readable JSON;
  * replaces the `repo-metrics` block inside root README*.md files.

No clone or source-archive download counters are exposed by GitHub's API, so the
download metric is explicitly labelled "Release downloads" (release assets).
"""

from __future__ import annotations

import html
import json
import math
import os
import re
import shutil
import ssl
import subprocess
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
METRICS_DIR = ROOT / "metrics"
REPO = os.environ.get("GITHUB_REPOSITORY", "").strip()
TOKEN = (os.environ.get("GITHUB_TOKEN") or os.environ.get("GH_TOKEN") or "").strip()
API = os.environ.get("GITHUB_API_URL", "https://api.github.com").rstrip("/")
CURL_BIN = os.environ.get("CURL_BIN") or shutil.which("curl") or shutil.which("curl.exe")
FORCE_CURL = os.environ.get("REPO_METRICS_USE_CURL", "").strip().lower() in {"1", "true", "yes"}
START_MARKER = "<!-- repo-metrics:start -->"
END_MARKER = "<!-- repo-metrics:end -->"
BLOCK_RE = re.compile(r"<!--\s*repo-metrics:start\s*-->.*?<!--\s*repo-metrics:end\s*-->", re.DOTALL)

if not REPO or "/" not in REPO:
    raise SystemExit("GITHUB_REPOSITORY must be set to 'owner/repo'")
if not TOKEN:
    raise SystemExit("GITHUB_TOKEN (or GH_TOKEN) is required")

OWNER, REPO_NAME = REPO.split("/", 1)
_FORCE_CURL_ACTIVE = FORCE_CURL and bool(CURL_BIN)


# ---------------------------------------------------------------------------
# GitHub REST helpers
# ---------------------------------------------------------------------------


def _headers(accept: str = "application/vnd.github+json") -> dict[str, str]:
    return {
        "Authorization": f"Bearer {TOKEN}",
        "Accept": accept,
        "X-GitHub-Api-Version": "2022-11-28",
        "User-Agent": "repo-metrics-readme-bot",
    }


def _curl_json(url: str, accept: str, retries: int = 4) -> Any:
    if not CURL_BIN:
        raise RuntimeError("curl is not available as a fallback transport")
    # Pass headers through stdin so the token never appears in process args.
    config_lines = [
        'silent',
        'show-error',
        'location',
        'connect-timeout = 15',
        'max-time = 60',
    ]
    config_lines += [
        f'header = "{key}: {value}"' for key, value in _headers(accept).items()
    ]
    config = "\n".join(config_lines) + "\n"
    cmd = [
        CURL_BIN,
        "-K",
        "-",
        "-w",
        "\n%{http_code}",
        url,
    ]
    # Do not ask curl itself to retry: a retry writes another response to stdout,
    # which can concatenate two JSON bodies and corrupt the payload. Retry here
    # instead and only accept one complete, parseable response.
    last_error: Exception | None = None
    for attempt in range(retries + 1):
        proc = subprocess.run(
            cmd,
            input=config,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=120,
        )
        if proc.returncode != 0:
            last_error = RuntimeError(
                f"curl transport failed for {url}: {proc.stderr.strip()[:300]}"
            )
        else:
            body, _, status_text = proc.stdout.rpartition("\n")
            try:
                status = int(status_text.strip())
            except ValueError as exc:
                last_error = RuntimeError(
                    f"curl returned an invalid HTTP status for {url}: {status_text!r}"
                )
            else:
                if status == 404:
                    return None
                if 200 <= status < 300:
                    try:
                        return json.loads(body) if body.strip() else None
                    except json.JSONDecodeError as exc:
                        last_error = RuntimeError(
                            f"curl returned incomplete JSON for {url}: {exc}"
                        )
                elif status in {403, 429, 500, 502, 503, 504}:
                    last_error = RuntimeError(f"GitHub API {status} for {url}: {body[:300]}")
                else:
                    raise RuntimeError(f"GitHub API {status} for {url}: {body[:300]}")
        if attempt < retries:
            time.sleep(1.5 * (attempt + 1))
    assert last_error is not None
    raise last_error


def _urllib_json(url: str, accept: str) -> Any:
    req = urllib.request.Request(url, headers=_headers(accept))
    try:
        with urllib.request.urlopen(req, timeout=45) as response:
            payload = response.read().decode("utf-8")
            return json.loads(payload) if payload.strip() else None
    except urllib.error.HTTPError as exc:
        if exc.code == 404:
            return None
        detail = exc.read().decode("utf-8", errors="replace")[:300]
        if exc.code in {403, 429} and exc.headers.get("X-RateLimit-Remaining") == "0":
            reset = exc.headers.get("X-RateLimit-Reset", "?")
            raise RuntimeError(f"GitHub API rate limit exhausted (reset={reset}) for {url}") from exc
        raise RuntimeError(f"GitHub API {exc.code} for {url}: {detail}") from exc


def request_json(path: str, accept: str = "application/vnd.github+json") -> Any:
    global _FORCE_CURL_ACTIVE
    url = path if path.startswith("https://") else f"{API}{path}"
    last_error: Exception | None = None
    for attempt in range(3):
        if _FORCE_CURL_ACTIVE:
            return _curl_json(url, accept)
        try:
            return _urllib_json(url, accept)
        except RuntimeError:
            raise
        except (urllib.error.URLError, ssl.SSLError, TimeoutError, ConnectionError, OSError) as exc:
            last_error = exc
            if attempt < 2:
                time.sleep(1.5 * (attempt + 1))
                continue
            if CURL_BIN:
                _FORCE_CURL_ACTIVE = True
                return _curl_json(url, accept)
            raise RuntimeError(f"GitHub request failed for {url}: {exc}") from exc
    raise RuntimeError(f"GitHub request failed for {url}: {last_error}")


def get_paginated(path: str, accept: str = "application/vnd.github+json", max_pages: int = 60) -> list[Any]:
    results: list[Any] = []
    sep = "&" if "?" in path else "?"
    for page in range(1, max_pages + 1):
        page_data = request_json(f"{path}{sep}per_page=100&page={page}", accept)
        if not isinstance(page_data, list) or not page_data:
            break
        results.extend(page_data)
        if len(page_data) < 100:
            break
    return results


# ---------------------------------------------------------------------------
# Data collection
# ---------------------------------------------------------------------------


def utc_now() -> datetime:
    return datetime.now(timezone.utc).replace(microsecond=0)


def to_iso(value: datetime) -> str:
    return value.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


def parse_iso(value: str) -> datetime:
    return datetime.fromisoformat(value.replace("Z", "+00:00")).astimezone(timezone.utc)


def load_json(path: Path) -> Any:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (FileNotFoundError, json.JSONDecodeError):
        return None


def build_release_summary(raw_release: dict[str, Any]) -> dict[str, Any]:
    assets = []
    for asset in raw_release.get("assets") or []:
        assets.append(
            {
                "name": asset.get("name") or "",
                "size": int(asset.get("size") or 0),
                "downloads": int(asset.get("download_count") or 0),
                "content_type": asset.get("content_type") or "",
            }
        )
    assets.sort(key=lambda item: item["name"].lower())
    return {
        "tag_name": raw_release.get("tag_name") or "",
        "name": raw_release.get("name") or raw_release.get("tag_name") or "",
        "published_at": raw_release.get("published_at") or raw_release.get("created_at") or "",
        "created_at": raw_release.get("created_at") or "",
        "prerelease": bool(raw_release.get("prerelease")),
        "html_url": raw_release.get("html_url") or "",
        "asset_count": len(assets),
        "downloads": sum(item["downloads"] for item in assets),
        "assets": assets,
    }


def collect_document(cached: dict[str, Any] | None) -> dict[str, Any]:
    repo_info = request_json(f"/repos/{REPO}")
    if not isinstance(repo_info, dict):
        raise RuntimeError(f"Repository {REPO} was not found via the GitHub API")

    raw_releases = get_paginated(f"/repos/{REPO}/releases")
    releases = [build_release_summary(item) for item in raw_releases if isinstance(item, dict)]
    releases.sort(key=lambda item: (item["published_at"] or item["created_at"] or "", item["tag_name"]), reverse=True)
    latest_release = next((item for item in releases if not item["prerelease"]), releases[0] if releases else None)

    stars = int(repo_info.get("stargazers_count") or 0)
    cached_stars = cached.get("star_history") if isinstance(cached, dict) else None
    cached_star_count = cached.get("stars") if isinstance(cached, dict) else None
    star_history: list[str]
    if (
        cached is not None
        and cached_star_count == stars
        and isinstance(cached_stars, list)
        and len(cached_stars) == stars
        and all(isinstance(item, str) for item in cached_stars)
    ):
        star_history = sorted(cached_stars)
    elif stars == 0:
        star_history = []
    else:
        raw_stars = get_paginated(
            f"/repos/{REPO}/stargazers",
            accept="application/vnd.github.star+json",
        )
        star_history = sorted(
            item["starred_at"]
            for item in raw_stars
            if isinstance(item, dict) and item.get("starred_at")
        )
        if len(star_history) != stars:
            print(
                f"[metrics] warning: GitHub reports {stars} stars but returned {len(star_history)} timestamps",
                file=sys.stderr,
            )

    total_downloads = sum(item["downloads"] for item in releases)
    return {
        "schema": 1,
        "repo": REPO,
        "html_url": repo_info.get("html_url") or f"https://github.com/{REPO}",
        "description": repo_info.get("description") or "",
        "created_at": repo_info.get("created_at") or "",
        "default_branch": repo_info.get("default_branch") or "main",
        "stars": stars,
        "forks": int(repo_info.get("forks_count") or 0),
        "releases_count": len(releases),
        "total_downloads": total_downloads,
        "latest_release": latest_release,
        "latest_release_downloads": latest_release["downloads"] if latest_release else 0,
        "releases": releases,
        "star_history": star_history,
        "metric_sources": {
            "downloads": "GitHub REST API: releases[].assets[].download_count (release attachments only)",
            "stars": "GitHub REST API: stargazers with media type application/vnd.github.star+json",
        },
    }


def fingerprint(document: dict[str, Any]) -> str:
    keys = (
        "repo",
        "html_url",
        "created_at",
        "default_branch",
        "stars",
        "forks",
        "releases_count",
        "total_downloads",
        "latest_release",
        "latest_release_downloads",
        "releases",
        "star_history",
    )
    return json.dumps({key: document.get(key) for key in keys}, ensure_ascii=False, sort_keys=True)


# ---------------------------------------------------------------------------
# SVG rendering
# ---------------------------------------------------------------------------

FONT_STACK = (
    "-apple-system,BlinkMacSystemFont,'Segoe UI','Noto Sans',Helvetica,Arial,sans-serif"
)

THEMES: dict[str, dict[str, str]] = {
    "light": {
        "badge_label": "#24292f",
        "badge_total": "#0969da",
        "badge_latest": "#1a7f37",
        "badge_muted": "#6e7781",
        "badge_text": "#ffffff",
        "bg": "#ffffff",
        "border": "#d0d7de",
        "grid": "#eaeef2",
        "axis": "#8c959f",
        "text": "#1f2328",
        "muted": "#656d76",
        "accent": "#0969da",
        "star": "#bf8700",
        "plot_bg": "#f6f8fa",
    },
    "dark": {
        "badge_label": "#30363d",
        "badge_total": "#1f6feb",
        "badge_latest": "#238636",
        "badge_muted": "#484f58",
        "badge_text": "#f0f6fc",
        "bg": "#0d1117",
        "border": "#30363d",
        "grid": "#21262d",
        "axis": "#6e7681",
        "text": "#e6edf3",
        "muted": "#8b949e",
        "accent": "#58a6ff",
        "star": "#e3b341",
        "plot_bg": "#0b0f14",
    },
}


def fmt_count(value: int) -> str:
    return f"{int(value):,}"


def short_tag(tag: str, limit: int = 22) -> str:
    return tag if len(tag) <= limit else tag[: limit - 1] + "…"


def text_width(text: str, font_size: float) -> float:
    # Good enough for the short ASCII labels/values used in the badge strip.
    return sum(font_size * (0.62 if ch in "ilI.,:;|!' " else 0.72) for ch in text)


def make_downloads_svg(theme_name: str, document: dict[str, Any]) -> str:
    theme = THEMES[theme_name]
    total_value = fmt_count(document["total_downloads"])
    latest = document.get("latest_release")
    if latest:
        latest_label = f"Latest · {short_tag(latest['tag_name'])}"
        latest_value = fmt_count(latest["downloads"])
        latest_color = theme["badge_latest"]
    else:
        latest_label = "Latest release"
        latest_value = "No releases yet"
        latest_color = theme["badge_muted"]

    items = [
        ("Release downloads", total_value, theme["badge_total"]),
        (latest_label, latest_value, latest_color),
    ]
    height = 32
    radius = 7
    gap = 10
    label_font = 11.25
    value_font = 12.0
    parts: list[str] = []
    widths: list[tuple[float, float]] = []
    for label, value, _ in items:
        label_width = 28 + text_width(label, label_font) + 10
        value_width = max(30.0, text_width(value, value_font) + 20)
        widths.append((math.ceil(label_width), math.ceil(value_width)))
    total_width = int(sum(lw + vw for lw, vw in widths) + gap * (len(items) - 1))

    x = 0.0
    for idx, (label, value, value_color) in enumerate(items):
        label_width, value_width = widths[idx]
        parts.append(f'<g transform="translate({x:.0f} 0)">')
        parts.append(f"<title>{html.escape(label)}: {html.escape(value)}</title>")
        parts.append(
            f'<clipPath id="badge-{theme_name}-{idx}"><rect x="0" y="0" width="{label_width + value_width}" '
            f'height="{height}" rx="{radius}"/></clipPath>'
        )
        parts.append(f'<g clip-path="url(#badge-{theme_name}-{idx})">')
        parts.append(
            f'<rect x="0" y="0" width="{label_width}" height="{height}" fill="{theme["badge_label"]}"/>'
        )
        parts.append(
            f'<rect x="{label_width}" y="0" width="{value_width}" height="{height}" fill="{value_color}"/>'
        )
        parts.append("</g>")
        parts.append(
            f'<rect x="0.5" y="0.5" width="{label_width + value_width - 1}" height="{height - 1}" '
            f'rx="{radius - 0.5}" fill="none" stroke="#ffffff" stroke-opacity="0.16"/>'
        )
        # Download glyph: arrow into a tray.
        icon_x = 15.5
        parts.append(
            f'<path d="M {icon_x} 8.5 V 18.5 M {icon_x - 4} 14.5 L {icon_x} 18.6 L {icon_x + 4} 14.5 '
            f'M 9.2 22.2 H {icon_x + 8.9}" fill="none" stroke="{theme["badge_text"]}" '
            f'stroke-width="1.7" stroke-linecap="round" stroke-linejoin="round" opacity="0.95"/>'
        )
        parts.append(
            f'<text x="28" y="20.6" fill="{theme["badge_text"]}" font-family="{FONT_STACK}" '
            f'font-size="{label_font}" font-weight="600" letter-spacing="0.1">{html.escape(label)}</text>'
        )
        parts.append(
            f'<text x="{label_width + value_width / 2:.1f}" y="21" text-anchor="middle" '
            f'fill="{theme["badge_text"]}" font-family="{FONT_STACK}" font-size="{value_font}" '
            f'font-weight="700">{html.escape(value)}</text>'
        )
        parts.append("</g>")
        x += label_width + value_width + gap

    return (
        f'<svg xmlns="http://www.w3.org/2000/svg" width="{total_width}" height="{height}" '
        f'viewBox="0 0 {total_width} {height}" role="img" '
        f'aria-label="Release downloads: {total_value}, latest release: {html.escape(latest_value)}">\n'
        f"<title>Release downloads for {html.escape(REPO)}</title>\n"
        + "\n".join(parts)
        + "\n</svg>\n"
    )


def nice_step(max_value: int) -> int:
    if max_value <= 0:
        return 1
    raw = max_value / 4.0
    magnitude = 10 ** math.floor(math.log10(raw)) if raw > 0 else 1
    for multiplier in (1, 2, 5, 10):
        if raw <= multiplier * magnitude:
            return max(1, int(math.ceil(multiplier * magnitude)))
    return max(1, int(math.ceil(raw)))


def star_polygon(cx: float, cy: float, outer: float, inner: float) -> str:
    points: list[str] = []
    for index in range(10):
        angle = -math.pi / 2 + index * math.pi / 5
        radius = outer if index % 2 == 0 else inner
        points.append(f"{cx + math.cos(angle) * radius:.2f},{cy + math.sin(angle) * radius:.2f}")
    return " ".join(points)


def x_tick_label(value: datetime, span_days: float) -> str:
    if span_days <= 3:
        return value.strftime("%m-%d %H:%M")
    if span_days <= 180:
        return value.strftime("%b %d")
    if span_days <= 900:
        return value.strftime("%b %Y")
    return value.strftime("%Y")


def make_star_svg(theme_name: str, document: dict[str, Any]) -> str:
    theme = THEMES[theme_name]
    width, height = 960, 348
    pad_left, pad_right = 62, 30
    plot_top, plot_bottom = 100, 274
    plot_width = width - pad_left - pad_right
    plot_height = plot_bottom - plot_top

    generated = parse_iso(document["generated_at"])
    created = parse_iso(document["created_at"]) if document.get("created_at") else generated - timedelta(days=30)
    x_min_dt = min(created, generated)
    x_max_dt = generated
    if x_max_dt <= x_min_dt:
        x_max_dt = x_min_dt + timedelta(days=1)
    t_min = x_min_dt.timestamp()
    t_max = x_max_dt.timestamp()
    span_seconds = max(1.0, t_max - t_min)
    span_days = span_seconds / 86400.0

    star_dates: list[datetime] = []
    for raw in document.get("star_history") or []:
        try:
            value = parse_iso(raw)
        except ValueError:
            continue
        if value > x_max_dt:
            value = x_max_dt
        if value < x_min_dt:
            value = x_min_dt
        star_dates.append(value)
    star_dates.sort()
    stars = int(document.get("stars") or 0)
    chart_stars = len(star_dates)

    def xpos(moment: datetime) -> float:
        return pad_left + (moment.timestamp() - t_min) / span_seconds * plot_width

    step = nice_step(max(stars, chart_stars, 1))
    y_max = step * 4

    def ypos(value: float) -> float:
        return plot_bottom - (value / y_max) * plot_height

    def fmt(value: float) -> str:
        return f"{value:.1f}".rstrip("0").rstrip(".")

    # Step-after cumulative curve: horizontal until a star arrives, then jump.
    line_parts = [f"M {fmt(xpos(x_min_dt))} {fmt(ypos(0))}"]
    curve_points: list[tuple[float, float]] = []
    for index, moment in enumerate(star_dates, start=1):
        px = xpos(moment)
        line_parts.append(f"H {fmt(px)} V {fmt(ypos(index))}")
        curve_points.append((px, ypos(index)))
    line_parts.append(f"H {fmt(xpos(x_max_dt))}")
    line_path = " ".join(line_parts)
    area_path = (
        f"{line_path} L {fmt(xpos(x_max_dt))} {fmt(ypos(0))} "
        f"L {fmt(xpos(x_min_dt))} {fmt(ypos(0))} Z"
    )

    parts: list[str] = [
        f'<svg xmlns="http://www.w3.org/2000/svg" width="{width}" height="{height}" '
        f'viewBox="0 0 {width} {height}" role="img" aria-labelledby="title desc">',
        f"<title id=\"title\">Star growth for {html.escape(REPO)}</title>",
        f"<desc id=\"desc\">Cumulative GitHub stars over time: {stars} stars as of "
        f"{html.escape(document['generated_at'][:10])}.</desc>",
        "<defs>",
        f'<linearGradient id="area-{theme_name}" x1="0" y1="0" x2="0" y2="1">'
        f'<stop offset="0%" stop-color="{theme["accent"]}" stop-opacity="0.28"/>'
        f'<stop offset="100%" stop-color="{theme["accent"]}" stop-opacity="0.015"/>'
        "</linearGradient>",
        "</defs>",
        f'<rect x="1" y="1" width="{width - 2}" height="{height - 2}" rx="16" fill="{theme["bg"]}" '
        f'stroke="{theme["border"]}" stroke-width="1"/>',
        # Header
        f'<text x="30" y="38" fill="{theme["text"]}" font-family="{FONT_STACK}" font-size="18" '
        f'font-weight="700">Star Growth</text>',
        f'<text x="30" y="61" fill="{theme["muted"]}" font-family="{FONT_STACK}" font-size="12">'
        f'{html.escape(REPO)} · cumulative GitHub stargazers</text>',
    ]

    star_count_text = fmt_count(stars)
    count_width = text_width(star_count_text, 28)
    icon_cx = width - 30 - count_width - 22
    parts.extend(
        [
            f'<polygon points="{star_polygon(icon_cx, 38, 11.5, 5.1)}" fill="{theme["star"]}"/>',
            f'<text x="{width - 30}" y="48" text-anchor="end" fill="{theme["text"]}" '
            f'font-family="{FONT_STACK}" font-size="28" font-weight="750" letter-spacing="-0.4">'
            f"{star_count_text}</text>",
            f'<text x="{width - 30}" y="66" text-anchor="end" fill="{theme["muted"]}" '
            f'font-family="{FONT_STACK}" font-size="9.5" font-weight="600" letter-spacing="1.5">'
            "CURRENT STARS</text>",
        ]
    )

    # Plot surface and horizontal grid.
    parts.append(
        f'<rect x="{pad_left}" y="{plot_top}" width="{plot_width}" height="{plot_height}" '
        f'fill="{theme["plot_bg"]}" fill-opacity="0.72"/>'
    )
    for tick_index in range(5):
        tick_value = tick_index * step
        py = ypos(tick_value)
        stroke_opacity = "0.95" if tick_index == 0 else "0.9"
        dash = "" if tick_index == 0 else ' stroke-dasharray="3 6"'
        parts.append(
            f'<line x1="{pad_left}" y1="{fmt(py)}" x2="{width - pad_right}" y2="{fmt(py)}" '
            f'stroke="{theme["grid"]}" stroke-width="1"{dash} stroke-opacity="{stroke_opacity}"/>'
        )
        parts.append(
            f'<text x="{pad_left - 12}" y="{fmt(py + 4)}" text-anchor="end" fill="{theme["muted"]}" '
            f'font-family="{FONT_STACK}" font-size="11">{fmt_count(tick_value)}</text>'
        )

    # X axis ticks.
    for tick_index in range(5):
        fraction = tick_index / 4.0
        tick_dt = datetime.fromtimestamp(t_min + fraction * span_seconds, tz=timezone.utc)
        tx = pad_left + fraction * plot_width
        parts.append(
            f'<line x1="{fmt(tx)}" y1="{plot_bottom}" x2="{fmt(tx)}" y2="{plot_bottom + 5}" '
            f'stroke="{theme["axis"]}" stroke-width="1" stroke-opacity="0.75"/>'
        )
        anchor = "start" if tick_index == 0 else ("end" if tick_index == 4 else "middle")
        parts.append(
            f'<text x="{fmt(tx)}" y="{plot_bottom + 22}" text-anchor="{anchor}" fill="{theme["muted"]}" '
            f'font-family="{FONT_STACK}" font-size="10.5">{html.escape(x_tick_label(tick_dt, span_days))}</text>'
        )

    # Curve, area and markers.
    if chart_stars > 0:
        parts.append(f'<path d="{area_path}" fill="url(#area-{theme_name})"/>')
        parts.append(
            f'<path d="{line_path}" fill="none" stroke="{theme["accent"]}" stroke-width="2.8" '
            f'stroke-linejoin="round" stroke-linecap="round"/>'
        )
        if chart_stars <= 12:
            for idx, (px, py) in enumerate(curve_points, start=1):
                parts.append(
                    f'<circle cx="{fmt(px)}" cy="{fmt(py)}" r="3" fill="{theme["accent"]}" '
                    f'stroke="{theme["bg"]}" stroke-width="1.5"><title>{idx} star</title></circle>'
                )
        last_x = xpos(x_max_dt)
        last_y = ypos(chart_stars)
        parts.append(
            f'<circle cx="{fmt(last_x)}" cy="{fmt(last_y)}" r="10" fill="{theme["accent"]}" fill-opacity="0.16"/>'
        )
        parts.append(
            f'<circle cx="{fmt(last_x)}" cy="{fmt(last_y)}" r="4.6" fill="{theme["accent"]}" '
            f'stroke="{theme["bg"]}" stroke-width="2"/>'
        )
    else:
        parts.append(
            f'<path d="{line_path}" fill="none" stroke="{theme["axis"]}" stroke-width="1.6" '
            f'stroke-dasharray="4 6" stroke-opacity="0.8"/>'
        )
        parts.append(
            f'<text x="{pad_left + plot_width / 2:.1f}" y="{plot_top + plot_height / 2 + 4:.1f}" '
            f'text-anchor="middle" fill="{theme["muted"]}" font-family="{FONT_STACK}" font-size="12">'
            "No stars yet — the first one starts the curve.</text>"
        )
        parts.append(
            f'<circle cx="{fmt(xpos(x_max_dt))}" cy="{fmt(ypos(0))}" r="4" fill="{theme["axis"]}" '
            f'stroke="{theme["bg"]}" stroke-width="2"/>'
        )

    updated_date = document["generated_at"][:10]
    parts.extend(
        [
            f'<text x="30" y="326" fill="{theme["muted"]}" font-family="{FONT_STACK}" font-size="10.5">'
            f'github.com/{html.escape(REPO)}</text>',
            f'<text x="{width - 30}" y="326" text-anchor="end" fill="{theme["muted"]}" '
            f'font-family="{FONT_STACK}" font-size="10.5">Updated {updated_date} · Source: GitHub REST API</text>',
            "</svg>",
        ]
    )
    return "\n".join(parts) + "\n"


# ---------------------------------------------------------------------------
# README block rendering / editing
# ---------------------------------------------------------------------------


def readme_locale(filename: str, text: str) -> str:
    lowered = filename.lower()
    if any(token in lowered for token in ("_en.", ".en.", "-en.")):
        return "en"
    if any(token in lowered for token in ("_zh.", ".zh.", "-zh.")):
        return "zh"
    cjk = len(re.findall(r"[\u3400-\u9fff]", text))
    return "zh" if cjk >= 80 else "en"


def build_readme_block(locale: str, document: dict[str, Any]) -> str:
    repo_url = document["html_url"]
    total = fmt_count(document["total_downloads"])
    stars = fmt_count(document["stars"])
    latest = document.get("latest_release")
    updated = document["generated_at"][:10]
    if latest:
        latest_dl = fmt_count(latest["downloads"])
        alt_latest_en = f"{latest_dl} on latest release {latest['tag_name']}"
        alt_latest_zh = f"最新版本 {latest['tag_name']} 为 {latest_dl} 次"
    else:
        alt_latest_en = "no releases published yet"
        alt_latest_zh = "尚未发布 Release"
    alt_badge = (
        f"Release downloads: {total} total; {alt_latest_en}"
        if locale == "en"
        else f"Release 附件下载量：共 {total} 次；{alt_latest_zh}"
    )
    alt_chart = (
        f"Star growth curve for {REPO}: {stars} stars, updated {updated}"
        if locale == "en"
        else f"{REPO} 的 Star 增长曲线：当前 {stars} 个 Star，更新于 {updated}"
    )
    if locale == "zh":
        footer = (
            f'Release 附件下载量与 Star 增长曲线由 GitHub Actions 自动拉取更新 · 更新于 {updated} · '
            f'<a href="{html.escape(repo_url)}/releases">Releases</a> · '
            f'<a href="{html.escape(repo_url)}/stargazers">Stargazers</a>'
        )
    else:
        footer = (
            f'Release asset downloads and star history are refreshed automatically by GitHub Actions · '
            f'Updated {updated} · <a href="{html.escape(repo_url)}/releases">Releases</a> · '
            f'<a href="{html.escape(repo_url)}/stargazers">Stargazers</a>'
        )
    return "\n".join(
        [
            START_MARKER,
            '<p align="center">',
            f'  <a href="{html.escape(repo_url)}/releases">',
            "    <picture>",
            '      <source media="(prefers-color-scheme: dark)" srcset="metrics/downloads-dark.svg">',
            '      <source media="(prefers-color-scheme: light)" srcset="metrics/downloads-light.svg">',
            f'      <img alt="{html.escape(alt_badge)}" src="metrics/downloads-light.svg" height="32">',
            "    </picture>",
            "  </a>",
            "</p>",
            "",
            '<p align="center">',
            f'  <a href="{html.escape(repo_url)}/stargazers">',
            "    <picture>",
            '      <source media="(prefers-color-scheme: dark)" srcset="metrics/star-history-dark.svg">',
            '      <source media="(prefers-color-scheme: light)" srcset="metrics/star-history-light.svg">',
            f'      <img alt="{html.escape(alt_chart)}" src="metrics/star-history-light.svg" width="100%">',
            "    </picture>",
            "  </a>",
            "</p>",
            "",
            f'<p align="center"><sub>{footer}</sub></p>',
            END_MARKER,
        ]
    )


def find_first_h2_line(lines: list[str]) -> int | None:
    in_fence = False
    fence_char = ""
    for index, line in enumerate(lines):
        stripped = line.lstrip()
        if stripped.startswith(("```", "~~~")):
            marker = stripped[:3]
            if not in_fence:
                in_fence = True
                fence_char = marker
            elif marker == fence_char:
                in_fence = False
            continue
        if not in_fence and re.match(r"^##\s+\S", line):
            return index
    return None


def insert_block(text: str, block: str) -> str:
    if BLOCK_RE.search(text):
        return BLOCK_RE.sub(lambda _match: block, text, count=1)
    lines = text.splitlines(keepends=True)
    idx = find_first_h2_line(lines)
    if idx is None:
        return text.rstrip("\n") + "\n\n" + block + "\n"
    before = "".join(lines[:idx]).rstrip("\n")
    after = "".join(lines[idx:]).lstrip("\n")
    return (before + "\n\n" if before else "") + block + "\n\n" + after


def readme_paths() -> list[Path]:
    paths = [
        path
        for path in ROOT.iterdir()
        if path.is_file() and re.match(r"^readme.*\.(md|markdown)$", path.name, re.IGNORECASE)
    ]
    return sorted(paths, key=lambda path: path.name.lower())


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------


def write_text(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8", newline="\n")


def json_text(document: dict[str, Any]) -> str:
    return json.dumps(document, ensure_ascii=False, indent=2) + "\n"


def main() -> int:
    sys.stdout.reconfigure(encoding="utf-8")
    METRICS_DIR.mkdir(parents=True, exist_ok=True)
    cached = load_json(METRICS_DIR / "repo-metrics.json")
    if not isinstance(cached, dict):
        cached = None

    document = collect_document(cached)
    now = utc_now()
    if cached is not None and fingerprint(cached) == fingerprint(document):
        document["generated_at"] = cached.get("generated_at") or to_iso(now)
    else:
        document["generated_at"] = to_iso(now)

    # Keep generated_at at the end of the JSON for readable diffs.
    ordered_document = dict(document)
    generated_at = ordered_document.pop("generated_at")
    ordered_document["generated_at"] = generated_at

    downloads_json = {
        "schemaVersion": 1,
        "label": "release downloads",
        "message": fmt_count(ordered_document["total_downloads"]),
        "color": "0969da",
    }

    readmes = readme_paths()
    if not readmes:
        fallback = ROOT / "README.md"
        write_text(
            fallback,
            f"# {REPO_NAME}\n\n{START_MARKER}\n{END_MARKER}\n",
        )
        readmes = readme_paths()

    desired_readmes: dict[Path, str] = {}
    for path in readmes:
        current = path.read_text(encoding="utf-8")
        block = build_readme_block(readme_locale(path.name, current), ordered_document)
        desired_readmes[path] = insert_block(current, block)

    outputs: dict[Path, str] = {
        METRICS_DIR / "repo-metrics.json": json_text(ordered_document),
        METRICS_DIR / "downloads.json": json_text(downloads_json),
        METRICS_DIR / "downloads-light.svg": make_downloads_svg("light", ordered_document),
        METRICS_DIR / "downloads-dark.svg": make_downloads_svg("dark", ordered_document),
        METRICS_DIR / "star-history-light.svg": make_star_svg("light", ordered_document),
        METRICS_DIR / "star-history-dark.svg": make_star_svg("dark", ordered_document),
    }
    outputs.update(desired_readmes)

    pending: dict[Path, str] = {}
    for path, desired in outputs.items():
        try:
            current = path.read_text(encoding="utf-8")
        except FileNotFoundError:
            current = None
        if current != desired:
            pending[path] = desired

    if not pending:
        print(
            f"[metrics] {REPO}: up to date · stars={ordered_document['stars']} · "
            f"release_downloads={fmt_count(ordered_document['total_downloads'])}"
        )
        return 0

    for path, text in pending.items():
        write_text(path, text)
    print(
        f"[metrics] {REPO}: updated {len(pending)} file(s) · stars={ordered_document['stars']} · "
        f"release_downloads={fmt_count(ordered_document['total_downloads'])} · "
        f"latest_release={(ordered_document.get('latest_release') or {}).get('tag_name', 'none')}"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
