#!/usr/bin/env python3
"""Generate dual-theme profile SVGs, README.md, and llms.txt from profile.config.json."""

from __future__ import annotations

import argparse
import dataclasses
import datetime as dt
import html
import json
import os
import re
import sys
import urllib.error
import urllib.request
import xml.etree.ElementTree as ET
from pathlib import Path
from typing import Any

GRAPHQL_ENDPOINT = "https://api.github.com/graphql"
EXCLUDED_LANGUAGES = {"HTML", "CSS", "Jupyter Notebook"}

THEMES: dict[str, dict[str, str]] = {
    "light": {
        "bg": "#fbfbfd",
        "surface": "#ffffff",
        "border": "#e5e5ea",
        "grid": "#ebebf0",
        "ink": "#1d1d1f",
        "muted": "#6e6e73",
        "subtle": "#86868b",
        "accent": "#0071e3",
        "accent_soft": "#e8f2fd",
        "bar_bg": "#ececf1",
        "spark_dim": "#c5dffb",
        "pill_bg": "#f2f2f7",
    },
    "dark": {
        "bg": "#0d1117",
        "surface": "#161b22",
        "border": "#30363d",
        "grid": "#21262d",
        "ink": "#f5f5f7",
        "muted": "#a1a1a6",
        "subtle": "#8b949e",
        "accent": "#2997ff",
        "accent_soft": "#13293d",
        "bar_bg": "#21262d",
        "spark_dim": "#1c3a5e",
        "pill_bg": "#1f242c",
    },
}

FALLBACK_LANG_COLORS = [
    "#0071e3",
    "#3572A5",
    "#3178c6",
    "#dea584",
    "#F05138",
    "#00ADD8",
]

USER_QUERY = """
query($login: String!, $cursor: String) {
  user(login: $login) {
    contributionsCollection {
      totalCommitContributions
      restrictedContributionsCount
      totalPullRequestContributions
      totalIssueContributions
      totalRepositoryContributions
      contributionCalendar {
        totalContributions
        weeks {
          contributionDays {
            date
            contributionCount
          }
        }
      }
    }
    repositories(
      ownerAffiliations: OWNER
      isFork: false
      privacy: PUBLIC
      first: 100
      after: $cursor
      orderBy: {field: PUSHED_AT, direction: DESC}
    ) {
      totalCount
      pageInfo {
        hasNextPage
        endCursor
      }
      nodes {
        name
        nameWithOwner
        description
        url
        homepageUrl
        stargazerCount
        isArchived
        pushedAt
        primaryLanguage {
          name
          color
        }
        languages(first: 6, orderBy: {field: SIZE, direction: DESC}) {
          edges {
            size
            node {
              name
              color
            }
          }
        }
      }
    }
  }
}
"""


@dataclasses.dataclass(frozen=True)
class LanguageStat:
    name: str
    color: str
    pct: float


@dataclasses.dataclass(frozen=True)
class RepoSummary:
    name: str
    name_with_owner: str
    description: str
    url: str
    stars: int
    language: str
    pushed_at: str


@dataclasses.dataclass(frozen=True)
class ProfileMetrics:
    total_contributions_12m: int
    restricted_contributions_12m: int
    public_repos: int
    pull_requests_12m: int
    total_stars: int
    weekly_counts: list[int]
    top_languages: list[LanguageStat]
    repo_stars: dict[str, int]
    recent_repos: list[RepoSummary]


def esc(value: Any) -> str:
    """XML/HTML-escape any dynamic string."""
    return html.escape(str(value), quote=True)


def sanitize_cell(text: str) -> str:
    """Sanitize text for Markdown table cells."""
    collapsed = " ".join(text.split())
    return collapsed.replace("|", "\\|")


def format_month_year(iso_ts: str) -> str:
    """Format an ISO timestamp into 'Mon YYYY'."""
    if not iso_ts:
        return "—"
    try:
        parsed = dt.datetime.fromisoformat(iso_ts.replace("Z", "+00:00"))
        return parsed.strftime("%b %Y")
    except ValueError:
        return iso_ts[:7]


def graphql_request(query: str, variables: dict[str, Any], token: str) -> dict[str, Any]:
    """Execute a GitHub GraphQL request using stdlib urllib."""
    payload = json.dumps({"query": query, "variables": variables}).encode("utf-8")
    req = urllib.request.Request(
        GRAPHQL_ENDPOINT,
        data=payload,
        headers={
            "Authorization": f"Bearer {token}",
            "Content-Type": "application/json",
            "User-Agent": "will702-profile-builder/1.0",
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=20) as resp:
            body = json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as err:
        detail = err.read().decode("utf-8", errors="replace")
        raise RuntimeError(f"GitHub GraphQL HTTP {err.code}: {detail}") from err
    except urllib.error.URLError as err:
        raise RuntimeError(f"GitHub GraphQL network error: {err.reason}") from err

    if body.get("errors"):
        raise RuntimeError(f"GitHub GraphQL errors: {body['errors']}")
    return body["data"]


def build_metrics_from_graphql(
    config: dict[str, Any],
    contrib_data: dict[str, Any],
    repo_nodes: list[dict[str, Any]],
    public_repo_count: int,
) -> ProfileMetrics:
    """Normalize raw GitHub GraphQL responses into ProfileMetrics."""
    calendar = contrib_data.get("contributionCalendar") or {}
    total_contributions = int(calendar.get("totalContributions") or 0)
    restricted_contributions = int(contrib_data.get("restrictedContributionsCount") or 0)
    pull_requests = int(contrib_data.get("totalPullRequestContributions") or 0)

    weeks = calendar.get("weeks") or []
    recent_weeks = weeks[-12:] if weeks else []
    weekly_counts = [
        sum(int(day.get("contributionCount") or 0) for day in week.get("contributionDays", []))
        for week in recent_weeks
    ]
    while len(weekly_counts) < 12:
        weekly_counts.insert(0, 0)

    lang_bytes: dict[str, int] = {}
    lang_colors: dict[str, str] = {}
    total_stars = 0
    repo_stars: dict[str, int] = {}

    featured_repos = {
        item["repo"].lower()
        for item in config.get("featured_systems", [])
        if item.get("repo")
    }
    recent_cfg = config.get("recent_activity", {})
    excluded_names = {name.lower() for name in recent_cfg.get("exclude_repos", [])}
    require_desc = bool(recent_cfg.get("require_description", True))
    recent_limit = int(recent_cfg.get("limit", 5))
    recent_repos: list[RepoSummary] = []

    for node in repo_nodes:
        stars = int(node.get("stargazerCount") or 0)
        total_stars += stars
        name_with_owner = node.get("nameWithOwner") or ""
        if name_with_owner:
            repo_stars[name_with_owner.lower()] = stars

        if node.get("isArchived"):
            continue

        for edge in (node.get("languages") or {}).get("edges", []):
            lang_node = edge.get("node") or {}
            lang_name = lang_node.get("name") or ""
            size = int(edge.get("size") or 0)
            if not lang_name or lang_name in EXCLUDED_LANGUAGES or size <= 0:
                continue
            lang_bytes[lang_name] = lang_bytes.get(lang_name, 0) + size
            if lang_node.get("color"):
                lang_colors[lang_name] = lang_node["color"]

        repo_name = node.get("name") or ""
        description = (node.get("description") or "").strip()
        if (
            len(recent_repos) < recent_limit
            and repo_name.lower() not in excluded_names
            and name_with_owner.lower() not in featured_repos
            and (not require_desc or bool(description))
        ):
            primary_lang = (node.get("primaryLanguage") or {}).get("name") or "—"
            recent_repos.append(
                RepoSummary(
                    name=repo_name,
                    name_with_owner=name_with_owner,
                    description=description,
                    url=node.get("url") or f"https://github.com/{name_with_owner}",
                    stars=stars,
                    language=primary_lang,
                    pushed_at=node.get("pushedAt") or "",
                )
            )

    sorted_langs = sorted(lang_bytes.items(), key=lambda kv: kv[1], reverse=True)[:6]
    total_lang_bytes = sum(size for _, size in sorted_langs) or 1
    top_languages = [
        LanguageStat(
            name=name,
            color=lang_colors.get(name, FALLBACK_LANG_COLORS[idx % len(FALLBACK_LANG_COLORS)]),
            pct=round((size / total_lang_bytes) * 100, 1),
        )
        for idx, (name, size) in enumerate(sorted_langs)
    ]

    return ProfileMetrics(
        total_contributions_12m=total_contributions,
        restricted_contributions_12m=restricted_contributions,
        public_repos=public_repo_count,
        pull_requests_12m=pull_requests,
        total_stars=total_stars,
        weekly_counts=weekly_counts,
        top_languages=top_languages,
        repo_stars=repo_stars,
        recent_repos=recent_repos,
    )


def fetch_github_data(config: dict[str, Any], token: str) -> ProfileMetrics:
    """Fetch profile metrics from GitHub GraphQL API across all owned public repos."""
    username = config["identity"]["handle"]
    cursor: str | None = None
    repo_nodes: list[dict[str, Any]] = []
    contrib_data: dict[str, Any] = {}
    public_repo_count = 0

    while True:
        data = graphql_request(USER_QUERY, {"login": username, "cursor": cursor}, token)
        user = data.get("user")
        if not user:
            raise RuntimeError(f"GitHub user '{username}' not found")
        if not contrib_data:
            contrib_data = user.get("contributionsCollection") or {}
        repos = user.get("repositories") or {}
        public_repo_count = int(repos.get("totalCount") or 0)
        repo_nodes.extend(repos.get("nodes") or [])
        page_info = repos.get("pageInfo") or {}
        if not page_info.get("hasNextPage"):
            break
        cursor = page_info.get("endCursor")

    return build_metrics_from_graphql(config, contrib_data, repo_nodes, public_repo_count)


def mock_metrics(config: dict[str, Any]) -> ProfileMetrics:
    """Deterministic fixture metrics for offline rendering and tests."""
    return ProfileMetrics(
        total_contributions_12m=2794,
        restricted_contributions_12m=2424,
        public_repos=222,
        pull_requests_12m=31,
        total_stars=20,
        weekly_counts=[34, 48, 41, 63, 52, 74, 59, 68, 82, 61, 77, 89],
        top_languages=[
            LanguageStat("Python", "#3572A5", 34.2),
            LanguageStat("TypeScript", "#3178c6", 28.4),
            LanguageStat("Dart", "#00B4AB", 14.1),
            LanguageStat("Rust", "#dea584", 10.6),
            LanguageStat("Swift", "#F05138", 7.4),
            LanguageStat("Go", "#00ADD8", 5.3),
        ],
        repo_stars={
            "will702/mlx-vision": 1,
            "will702/small-rust-pdf-opener": 5,
            "will702/unlimited-ocr-mlx": 3,
            "will702/statement-to-tikz": 1,
        },
        recent_repos=[
            RepoSummary(
                name="midtrans-kit",
                name_with_owner="will702/midtrans-kit",
                description="CLI + MCP server for seamless Midtrans payment integrations — create payments, test webhooks locally, scaffold integrations",
                url="https://github.com/will702/midtrans-kit",
                stars=0,
                language="TypeScript",
                pushed_at="2026-11-06T18:19:01Z",
            ),
            RepoSummary(
                name="secondbrain",
                name_with_owner="will702/secondbrain",
                description="A private, single-owner workspace for connected notes, tasks, deadlines, planning, and evidence-backed answers.",
                url="https://github.com/will702/secondbrain",
                stars=0,
                language="Python",
                pushed_at="2026-11-04T04:02:19Z",
            ),
            RepoSummary(
                name="pmax",
                name_with_owner="will702/pmax",
                description="Approve-everything Mac productivity CLI — stage, review per item, undo. Go + optional MLX/laya AI for semantic search.",
                url="https://github.com/will702/pmax",
                stars=0,
                language="Go",
                pushed_at="2026-11-04T03:56:53Z",
            ),
            RepoSummary(
                name="latex-curriculum",
                name_with_owner="will702/latex-curriculum",
                description="Agent skill + LaTeX design system for publication-quality mathematics olympiad curricula with QA-gated builds.",
                url="https://github.com/will702/latex-curriculum",
                stars=0,
                language="TeX",
                pushed_at="2026-10-31T18:00:00Z",
            ),
            RepoSummary(
                name="homebrew-gui-manager",
                name_with_owner="will702/homebrew-gui-manager",
                description="Native macOS SwiftUI GUI for Homebrew — install, upgrade, cleanup, autoremove, taps, services, doctor, live console.",
                url="https://github.com/will702/homebrew-gui-manager",
                stars=1,
                language="Swift",
                pushed_at="2026-08-04T06:37:55Z",
            ),
        ],
    )


def validate_svg(svg_text: str, name: str) -> str:
    """Validate that generated SVG parses cleanly as XML."""
    try:
        ET.fromstring(svg_text)
    except ET.ParseError as err:
        raise ValueError(f"Generated invalid XML for {name}: {err}") from err
    return svg_text


def render_hero_svg(config: dict[str, Any], metrics: ProfileMetrics, theme_name: str) -> str:
    """Render an editorial dual-theme hero SVG banner."""
    t = THEMES[theme_name]
    identity = config["identity"]
    monogram = esc(identity["monogram"])
    handle_upper = esc(identity["handle"].upper())
    name = esc(identity["name"])
    role = esc(identity["role"])
    hero_line = esc(identity["hero_line"])
    pill_text = esc(f"{identity['short_location']} · {metrics.public_repos:,} PUBLIC REPOS")

    # Subtle architectural dot grid in the right margin
    dots: list[str] = []
    for row in range(5):
        for col in range(8):
            cx = 674 + col * 20
            cy = 70 + row * 18
            opacity = 0.55 if (row + col) % 2 == 0 else 0.28
            dots.append(
                f'<circle cx="{cx}" cy="{cy}" r="1.5" fill="{t["grid"]}" opacity="{opacity}" />'
            )

    svg = f"""<svg xmlns="http://www.w3.org/2000/svg" width="860" height="176" viewBox="0 0 860 176" fill="none" role="img" aria-label="{name} — {role}">
  <rect x="0.5" y="0.5" width="859" height="175" rx="14" fill="{t["bg"]}" stroke="{t["border"]}" />
  <line x1="28" y1="60" x2="832" y2="60" stroke="{t["border"]}" stroke-width="1" />
  <g>{''.join(dots)}</g>
  <rect x="28" y="20" width="28" height="28" rx="7" fill="{t["accent"]}" />
  <text x="42" y="38.5" text-anchor="middle" font-family="ui-monospace, SFMono-Regular, Menlo, Consolas, monospace" font-size="11.5" font-weight="700" fill="#ffffff" letter-spacing="0.06em">{monogram}</text>
  <text x="68" y="38.5" font-family="ui-monospace, SFMono-Regular, Menlo, Consolas, monospace" font-size="11" font-weight="500" fill="{t["muted"]}" letter-spacing="0.1em">{handle_upper} / PROFILE</text>
  <rect x="596" y="21" width="236" height="26" rx="13" fill="{t["pill_bg"]}" stroke="{t["border"]}" />
  <text x="714" y="38" text-anchor="middle" font-family="ui-monospace, SFMono-Regular, Menlo, Consolas, monospace" font-size="10.5" font-weight="500" fill="{t["muted"]}" letter-spacing="0.06em">{pill_text}</text>
  <text x="28" y="100" font-family="-apple-system, BlinkMacSystemFont, 'SF Pro Display', 'Segoe UI', Helvetica, Arial, sans-serif" font-size="28" font-weight="700" fill="{t["ink"]}" letter-spacing="-0.02em">{name}</text>
  <text x="28" y="126" font-family="-apple-system, BlinkMacSystemFont, 'SF Pro Text', 'Segoe UI', Helvetica, Arial, sans-serif" font-size="14" font-weight="500" fill="{t["accent"]}">{role}</text>
  <text x="28" y="150" font-family="-apple-system, BlinkMacSystemFont, 'SF Pro Text', 'Segoe UI', Helvetica, Arial, sans-serif" font-size="12.5" font-weight="400" fill="{t["muted"]}">{hero_line}</text>
</svg>
"""
    return validate_svg(svg, f"hero-{theme_name}.svg")


def render_telemetry_svg(config: dict[str, Any], metrics: ProfileMetrics, theme_name: str) -> str:
    """Render an editorial dual-theme telemetry & language mix SVG card."""
    t = THEMES[theme_name]
    identity = config["identity"]
    name = esc(identity["name"])

    kpis = [
        (f"{metrics.total_contributions_12m:,}", "12m contributions"),
        (f"{metrics.public_repos:,}", "Public repos"),
        (f"{metrics.pull_requests_12m:,}", "Pull requests"),
        (f"{metrics.total_stars:,}", "Repo stars"),
    ]
    kpi_svg: list[str] = []
    for idx, (val, label) in enumerate(kpis):
        x = 28 + idx * 96
        kpi_svg.append(
            f'<text x="{x}" y="66" font-family="-apple-system, BlinkMacSystemFont, \'SF Pro Display\', \'Segoe UI\', Helvetica, Arial, sans-serif" font-size="20" font-weight="700" fill="{t["ink"]}" letter-spacing="-0.02em">{esc(val)}</text>'
        )
        kpi_svg.append(
            f'<text x="{x}" y="82" font-family="-apple-system, BlinkMacSystemFont, \'SF Pro Text\', \'Segoe UI\', Helvetica, Arial, sans-serif" font-size="10.5" font-weight="500" fill="{t["muted"]}">{esc(label)}</text>'
        )

    # 12-week cadence bar chart
    counts = metrics.weekly_counts[-12:] if metrics.weekly_counts else [0] * 12
    max_week = max(counts) if counts else 0
    scale_max = max(max_week, 1)
    baseline_y = 186
    max_bar_h = 54
    bars_svg: list[str] = []
    for idx, count in enumerate(counts):
        bx = 28 + idx * 32
        bar_h = max(4, round((count / scale_max) * max_bar_h)) if count > 0 else 3
        by = baseline_y - bar_h
        if count == 0:
            fill = t["bar_bg"]
        elif count == max_week:
            fill = t["accent"]
        else:
            fill = t["spark_dim"]
        bars_svg.append(
            f'<rect x="{bx}" y="{by}" width="20" height="{bar_h}" rx="4" fill="{fill}"><title>Week {idx + 1}: {count} contributions</title></rect>'
        )

    peak_label = esc(f"peak {max_week}/wk")

    # Right panel: language mix segmented bar + 2x3 legend
    langs = metrics.top_languages[:6]
    bar_x = 458
    bar_y = 54
    bar_w = 374
    bar_h = 10
    clip_id = f"lang-clip-{theme_name}"

    segments_svg: list[str] = []
    legend_svg: list[str] = []
    if langs:
        total_pct = sum(lang.pct for lang in langs) or 100.0
        cur_x = float(bar_x)
        for idx, lang in enumerate(langs):
            if idx == len(langs) - 1:
                seg_w = max(0.0, (bar_x + bar_w) - cur_x)
            else:
                seg_w = (lang.pct / total_pct) * bar_w
            segments_svg.append(
                f'<rect x="{cur_x:.1f}" y="{bar_y}" width="{seg_w:.1f}" height="{bar_h}" fill="{esc(lang.color)}" />'
            )
            cur_x += seg_w

            col = idx % 2
            row = idx // 2
            lx = 458 + col * 194
            ly = 98 + row * 36
            pct_x = lx + 178
            legend_svg.append(
                f'<circle cx="{lx + 5}" cy="{ly - 4}" r="4.5" fill="{esc(lang.color)}" />'
                f'<text x="{lx + 16}" y="{ly}" font-family="-apple-system, BlinkMacSystemFont, \'SF Pro Text\', \'Segoe UI\', Helvetica, Arial, sans-serif" font-size="12.5" font-weight="500" fill="{t["ink"]}">{esc(lang.name)}</text>'
                f'<text x="{pct_x}" y="{ly}" text-anchor="end" font-family="ui-monospace, SFMono-Regular, Menlo, Consolas, monospace" font-size="11.5" fill="{t["muted"]}">{lang.pct:.1f}%</text>'
                f'<line x1="{lx}" y1="{ly + 11}" x2="{pct_x}" y2="{ly + 11}" stroke="{t["grid"]}" stroke-width="1" />'
            )
    else:
        segments_svg.append(
            f'<rect x="{bar_x}" y="{bar_y}" width="{bar_w}" height="{bar_h}" fill="{t["bar_bg"]}" />'
        )
        legend_svg.append(
            f'<text x="{bar_x}" y="104" font-family="-apple-system, BlinkMacSystemFont, \'SF Pro Text\', \'Segoe UI\', Helvetica, Arial, sans-serif" font-size="12" fill="{t["muted"]}">No language telemetry available yet.</text>'
        )

    svg = f"""<svg xmlns="http://www.w3.org/2000/svg" width="860" height="228" viewBox="0 0 860 228" fill="none" role="img" aria-label="{name}'s GitHub telemetry">
  <defs>
    <clipPath id="{clip_id}">
      <rect x="{bar_x}" y="{bar_y}" width="{bar_w}" height="{bar_h}" rx="5" />
    </clipPath>
  </defs>
  <rect x="0.5" y="0.5" width="859" height="227" rx="14" fill="{t["bg"]}" stroke="{t["border"]}" />
  <line x1="430" y1="22" x2="430" y2="206" stroke="{t["border"]}" stroke-width="1" />
  <text x="28" y="34" font-family="ui-monospace, SFMono-Regular, Menlo, Consolas, monospace" font-size="10.5" font-weight="600" fill="{t["muted"]}" letter-spacing="0.08em">ENGINEERING ACTIVITY · 12M</text>
  {''.join(kpi_svg)}
  <text x="28" y="114" font-family="ui-monospace, SFMono-Regular, Menlo, Consolas, monospace" font-size="10" font-weight="500" fill="{t["subtle"]}" letter-spacing="0.08em">12-WEEK CADENCE</text>
  <text x="400" y="114" text-anchor="end" font-family="ui-monospace, SFMono-Regular, Menlo, Consolas, monospace" font-size="10" fill="{t["subtle"]}">{peak_label}</text>
  <line x1="28" y1="{baseline_y}" x2="400" y2="{baseline_y}" stroke="{t["border"]}" stroke-width="1" />
  {''.join(bars_svg)}
  <text x="28" y="204" font-family="ui-monospace, SFMono-Regular, Menlo, Consolas, monospace" font-size="10" fill="{t["subtle"]}">12w ago</text>
  <text x="400" y="204" text-anchor="end" font-family="ui-monospace, SFMono-Regular, Menlo, Consolas, monospace" font-size="10" fill="{t["subtle"]}">now</text>
  <text x="458" y="34" font-family="ui-monospace, SFMono-Regular, Menlo, Consolas, monospace" font-size="10.5" font-weight="600" fill="{t["muted"]}" letter-spacing="0.08em">LANGUAGE MIX · OWNED REPOS</text>
  <rect x="{bar_x}" y="{bar_y}" width="{bar_w}" height="{bar_h}" rx="5" fill="{t["bar_bg"]}" />
  <g clip-path="url(#{clip_id})">{''.join(segments_svg)}</g>
  {''.join(legend_svg)}
</svg>
"""
    return validate_svg(svg, f"telemetry-{theme_name}.svg")


def render_selected_systems_html(config: dict[str, Any], metrics: ProfileMetrics) -> str:
    """Render the 2-column GitHub-safe HTML grid of selected systems."""
    systems = config.get("featured_systems", [])
    rows: list[str] = ["<table>"]

    for i in range(0, len(systems), 2):
        rows.append("  <tr>")
        for j in range(2):
            if i + j >= len(systems):
                rows.append('    <td width="50%" valign="top"></td>')
                continue
            item = systems[i + j]
            name = esc(item["name"])
            url = item.get("url")
            title_html = (
                f'<a href="{esc(url)}"><strong>{name}</strong></a>'
                if url
                else f"<strong>{name}</strong>"
            )
            repo_key = (item.get("repo") or "").lower()
            stars = metrics.repo_stars.get(repo_key, 0)
            star_html = f" <sup>★ {stars}</sup>" if stars > 0 else ""

            extra_links = item.get("links") or []
            links_html = ""
            if extra_links:
                parts = [
                    f'<a href="{esc(lnk["url"])}">{esc(lnk["label"])}</a>'
                    for lnk in extra_links
                ]
                links_html = f"<br /><sub>{' · '.join(parts)}</sub>"

            tags_html = " ".join(f"<code>{esc(tag)}</code>" for tag in item.get("tags", []))
            tagline = esc(item["tagline"])
            summary = esc(item["summary"])

            rows.append(
                '    <td width="50%" valign="top">\n'
                f"      {title_html}{star_html}<br />\n"
                f"      <strong>{tagline}</strong> {summary}{links_html}<br /><br />\n"
                f"      {tags_html}\n"
                "    </td>"
            )
        rows.append("  </tr>")

    rows.append("</table>")
    return "\n".join(rows)


def render_recent_activity_md(metrics: ProfileMetrics) -> str:
    """Render the compact Markdown table of recently active public repos."""
    if not metrics.recent_repos:
        return "_Recent public repository telemetry will populate on the next scheduled sync._"

    lines = [
        "| Repository | Focus | Language | Updated |",
        "| :--- | :--- | :--- | :--- |",
    ]
    for repo in metrics.recent_repos:
        name = sanitize_cell(repo.name)
        desc = sanitize_cell(repo.description)
        lang = sanitize_cell(repo.language)
        updated = format_month_year(repo.pushed_at)
        lines.append(f"| [{name}]({repo.url}) | {desc} | `{lang}` | {updated} |")
    return "\n".join(lines)


def render_deep_dive_analytics_md(root: Path) -> str:
    """Include Actions-generated metrics/summary cards when present on disk."""
    blocks: list[str] = []

    iso_path = root / "profile" / "metrics-isocalendar.svg"
    if iso_path.exists():
        blocks.append(
            '<div align="center">\n\n'
            '<img width="100%" alt="Isometric contribution calendar" src="./profile/metrics-isocalendar.svg" />\n\n'
            "</div>"
        )

    prod_light = root / "profile" / "summary-light" / "4-productive-time.svg"
    prod_dark = root / "profile" / "summary-dark" / "4-productive-time.svg"
    lang_light = root / "profile" / "summary-light" / "2-most-commit-language.svg"
    lang_dark = root / "profile" / "summary-dark" / "2-most-commit-language.svg"

    if prod_light.exists() and prod_dark.exists() and lang_light.exists() and lang_dark.exists():
        blocks.append(
            "<details>\n"
            "<summary><strong>Commit cadence &amp; productive hours (UTC+7 / Jakarta)</strong></summary>\n"
            "<br />\n"
            '<p align="center">\n'
            "  <picture>\n"
            '    <source media="(prefers-color-scheme: dark)" srcset="./profile/summary-dark/4-productive-time.svg" />\n'
            '    <img height="185" alt="Productive coding hours (Asia/Jakarta)" src="./profile/summary-light/4-productive-time.svg" />\n'
            "  </picture>\n"
            "  <picture>\n"
            '    <source media="(prefers-color-scheme: dark)" srcset="./profile/summary-dark/2-most-commit-language.svg" />\n'
            '    <img height="185" alt="Most commits by language" src="./profile/summary-light/2-most-commit-language.svg" />\n'
            "  </picture>\n"
            "</p>\n"
            "</details>"
        )

    return "\n\n".join(blocks)


def render_toolbox_md(config: dict[str, Any]) -> str:
    """Render the engineering toolbox Markdown table."""
    lines = ["| Area | Technologies |", "| :--- | :--- |"]
    for row in config.get("toolbox", []):
        lines.append(f"| **{sanitize_cell(row['area'])}** | {sanitize_cell(row['technologies'])} |")
    return "\n".join(lines)


def render_recognition_md(config: dict[str, Any]) -> str:
    """Render selected recognition bullets."""
    return "\n".join(
        f"- **{item['title']}:** {item['detail']}"
        for item in config.get("recognition", [])
    )


def render_llms_systems(config: dict[str, Any]) -> str:
    """Render selected systems for llms.txt."""
    lines: list[str] = []
    for item in config.get("featured_systems", []):
        if item.get("url"):
            lines.append(f"- [{item['name']}]({item['url']}): {item['tagline']} {item['summary']}")
        else:
            lines.append(f"- {item['name']}: {item['tagline']} {item['summary']}")
    return "\n".join(lines)


def apply_placeholders(template: str, mapping: dict[str, str]) -> str:
    """Replace {{KEY}} placeholders and collapse excess blank lines."""
    rendered = template
    for key, val in mapping.items():
        rendered = rendered.replace(f"{{{{{key}}}}}", val)
    unresolved = re.findall(r"\{\{[A-Z0-9_]+\}\}", rendered)
    if unresolved:
        raise ValueError(f"Unresolved template placeholders: {sorted(set(unresolved))}")
    rendered = re.sub(r"\n{3,}", "\n\n", rendered).strip() + "\n"
    return rendered


def render_all(root: Path, metrics: ProfileMetrics) -> dict[Path, str]:
    """Render all output files in memory mapped by destination Path."""
    config = json.loads((root / "profile.config.json").read_text(encoding="utf-8"))
    readme_tmpl = (root / "templates" / "README.md.tmpl").read_text(encoding="utf-8")
    llms_tmpl = (root / "templates" / "llms.txt.tmpl").read_text(encoding="utf-8")

    identity = config["identity"]
    links = identity["links"]

    shared_tokens = {
        "NAME": identity["name"],
        "HANDLE": identity["handle"],
        "ROLE": identity["role"],
        "LOCATION": identity["location"],
        "PORTFOLIO_URL": links["portfolio"],
        "LLMS_URL": links["llms"],
        "GITHUB_URL": links["github"],
        "LINKEDIN_URL": links["linkedin"],
        "EMAIL_URL": links["email"],
        "GOOGLE_PLAY_URL": links["google_play"],
    }

    readme_content = apply_placeholders(
        readme_tmpl,
        {
            **shared_tokens,
            "SELECTED_SYSTEMS": render_selected_systems_html(config, metrics),
            "RECENT_ACTIVITY": render_recent_activity_md(metrics),
            "DEEP_DIVE_ANALYTICS": render_deep_dive_analytics_md(root),
            "TOOLBOX": render_toolbox_md(config),
            "RECOGNITION": render_recognition_md(config),
        },
    )

    llms_content = apply_placeholders(
        llms_tmpl,
        {
            **shared_tokens,
            "LLMS_SYSTEMS": render_llms_systems(config),
            "LLMS_TOOLBOX": "\n".join(
                f"- {row['area']}: {row['technologies']}" for row in config.get("toolbox", [])
            ),
            "LLMS_RECOGNITION": render_recognition_md(config),
        },
    )

    outputs: dict[Path, str] = {
        root / "profile" / "hero-light.svg": render_hero_svg(config, metrics, "light"),
        root / "profile" / "hero-dark.svg": render_hero_svg(config, metrics, "dark"),
        root / "profile" / "telemetry-light.svg": render_telemetry_svg(config, metrics, "light"),
        root / "profile" / "telemetry-dark.svg": render_telemetry_svg(config, metrics, "dark"),
        root / "README.md": readme_content,
        root / "llms.txt": llms_content,
    }
    return outputs


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Build GitHub profile SVGs, README, and llms.txt")
    parser.add_argument(
        "--root",
        type=Path,
        default=Path(__file__).resolve().parent.parent,
        help="Repository root directory",
    )
    parser.add_argument(
        "--mock",
        action="store_true",
        help="Use deterministic mock telemetry instead of querying GitHub GraphQL",
    )
    parser.add_argument(
        "--check",
        action="store_true",
        help="Verify generated files match disk without writing changes",
    )
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    root = args.root.resolve()
    config = json.loads((root / "profile.config.json").read_text(encoding="utf-8"))

    if args.mock:
        metrics = mock_metrics(config)
    else:
        token = os.environ.get("GITHUB_TOKEN") or os.environ.get("PROFILE_PAT") or ""
        if not token:
            print(
                "Error: GITHUB_TOKEN or PROFILE_PAT environment variable is required unless --mock is used.",
                file=sys.stderr,
            )
            return 1
        metrics = fetch_github_data(config, token)

    outputs = render_all(root, metrics)

    if args.check:
        mismatches: list[str] = []
        for path, content in outputs.items():
            if not path.exists() or path.read_text(encoding="utf-8") != content:
                mismatches.append(str(path.relative_to(root)))
        if mismatches:
            print(f"Out of sync files: {', '.join(mismatches)}", file=sys.stderr)
            return 1
        print("All generated profile files are up to date.")
        return 0

    for path, content in outputs.items():
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")
        print(f"Wrote {path.relative_to(root)}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
