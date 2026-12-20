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
        "bg": "#f8f5ef",
        "surface": "#fffdf9",
        "border": "#ded5d9",
        "ink": "#241e23",
        "muted": "#5e525d",
        "accent": "#654771",
        "tint": "#efe4f1",
        "bar": "#ad88b8",
    },
    "dark": {
        "bg": "#211d22",
        "surface": "#2b252d",
        "border": "#493f49",
        "ink": "#f8f0e9",
        "muted": "#d0c2cd",
        "accent": "#e2c6eb",
        "tint": "#423048",
        "bar": "#916e9c",
    },
}

DISPLAY_FONT = "Georgia, 'Times New Roman', serif"
UI_FONT = "system-ui, 'Segoe UI', sans-serif"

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


def render_hero_svg(config: dict[str, Any], theme_name: str) -> str:
    """Render the profile masthead. The README carries the selectable identity."""
    t = THEMES[theme_name]
    identity = config["identity"]
    monogram = esc(identity["monogram"])
    handle = esc(identity["handle"])
    location = esc(identity["short_location"])

    svg = f"""<svg xmlns="http://www.w3.org/2000/svg" width="720" height="146" viewBox="0 0 720 146" fill="none">
  <rect x=".5" y=".5" width="719" height="145" rx="16" fill="{t["bg"]}" stroke="{t["border"]}" />
  <rect x="24" y="24" width="108" height="98" rx="12" fill="{t["tint"]}" />
  <text x="78" y="89" fill="{t["accent"]}" text-anchor="middle" font-family="{DISPLAY_FONT}" font-size="48">{monogram}</text>
  <path d="M158 24v98m0-49h186m46 0h306" stroke="{t["border"]}" />
  <circle cx="367" cy="73" r="8" fill="{t["accent"]}" />
  <text x="690" y="59" fill="{t["ink"]}" text-anchor="end" font-family="{UI_FONT}" font-size="32" font-weight="600">@{handle}</text>
  <text x="690" y="108" fill="{t["muted"]}" text-anchor="end" font-family="{UI_FONT}" font-size="22" letter-spacing="1.5">{location}</text>
</svg>
"""
    return validate_svg(svg, f"hero-{theme_name}.svg")


def telemetry_metrics(metrics: ProfileMetrics) -> list[tuple[str, str, int]]:
    return [
        ("Contributions", "Contributions (12 months)", metrics.total_contributions_12m),
        ("Public repos", "Public repositories", metrics.public_repos),
        ("Pull requests", "Pull requests (12 months)", metrics.pull_requests_12m),
        ("Repo stars", "Repository stars", metrics.total_stars),
    ]


def weekly_contributions(metrics: ProfileMetrics) -> list[int]:
    counts = metrics.weekly_counts[-12:]
    return [0] * (12 - len(counts)) + counts


def render_telemetry_svg(config: dict[str, Any], metrics: ProfileMetrics, theme_name: str) -> str:
    """Lay out metrics, weekly contributions, and language mix at phone width."""
    t = THEMES[theme_name]
    name = esc(config["identity"]["name"])
    counts = weekly_contributions(metrics)
    peak = max(counts)
    baseline = 354
    languages = metrics.top_languages[:6]
    height = 492 + max(len(languages), 1) * 26

    tiles = []
    for idx, (label, _, value) in enumerate(telemetry_metrics(metrics)):
        x = 20 + (idx % 2) * 184
        y = 54 + (idx // 2) * 88
        number = f"{value:,}"
        font_size = min(30, 235 // len(number))
        tiles.append(
            f'<rect x="{x}" y="{y}" width="176" height="80" rx="10" fill="{t["surface"]}" />'
            f'<text x="{x + 12}" y="{y + 38}" font-size="{font_size}" fill="{t["ink"]}">{number}</text>'
            f'<text x="{x + 12}" y="{y + 63}" font-size="17" fill="{t["muted"]}">{label}</text>'
        )

    bars = []
    for idx, count in enumerate(counts):
        size = max(3, round(count / max(peak, 1) * 76))
        fill = t["bar"] if count else t["border"]
        if count == peak and peak > 0:
            fill = t["accent"]
        bars.append(
            f'<rect x="{23 + idx * 30}" y="{baseline - size}" width="23" height="{size}" rx="3" fill="{fill}">'
            f'<title>Week {idx + 1}: {count:,} contributions</title></rect>'
        )

    segments = []
    legend = []
    total_pct = sum(language.pct for language in languages) or 1
    x = 20.0
    for idx, language in enumerate(languages):
        size = 360 * language.pct / total_pct
        color = esc(language.color)
        label = language.name if len(language.name) <= 23 else f"{language.name[:22]}…"
        y = 490 + idx * 26
        segments.append(f'<rect x="{x:.2f}" y="443" width="{size:.2f}" height="10" fill="{color}" />')
        legend.append(
            f'<circle cx="27" cy="{y - 5}" r="5" fill="{color}" />'
            f'<text x="42" y="{y}" font-size="17" fill="{t["ink"]}">{esc(label)}</text>'
            f'<text x="380" y="{y}" text-anchor="end" font-size="17" fill="{t["muted"]}">{language.pct:.1f}%</text>'
        )
        x += size
    if not languages:
        legend.append(
            f'<text x="20" y="490" font-size="17" fill="{t["muted"]}">No language telemetry available yet.</text>'
        )

    svg = f"""<svg xmlns="http://www.w3.org/2000/svg" width="400" height="{height}" viewBox="0 0 400 {height}" role="img" aria-labelledby="telemetry-title" font-family="{UI_FONT}">
  <title id="telemetry-title">{name}’s GitHub engineering activity</title>
  <defs><clipPath id="language-bar"><rect x="20" y="443" width="360" height="10" rx="5" /></clipPath></defs>
  <rect x=".5" y=".5" width="399" height="{height - 1}" rx="16" fill="{t["bg"]}" stroke="{t["border"]}" />
  <text x="20" y="35" font-size="22" fill="{t["ink"]}" font-family="{DISPLAY_FONT}">GitHub at a glance</text>
  <text x="380" y="35" text-anchor="end" font-size="16" fill="{t["muted"]}">12-month activity</text>
  {''.join(tiles)}
  <path d="M20 240h360M20 395h360" stroke="{t["border"]}" />
  <text x="20" y="270" font-size="21" fill="{t["ink"]}" font-family="{DISPLAY_FONT}">Weekly contributions</text>
  <text x="380" y="270" text-anchor="end" font-size="16" fill="{t["muted"]}">Peak {peak:,}</text>
  <path d="M20 {baseline}h360" stroke="{t["border"]}" />
  {''.join(bars)}
  <text x="20" y="378" font-size="16" fill="{t["muted"]}">Oldest week</text>
  <text x="380" y="378" text-anchor="end" font-size="16" fill="{t["muted"]}">Latest week</text>
  <text x="20" y="423" font-size="21" fill="{t["ink"]}" font-family="{DISPLAY_FONT}">Language mix</text>
  <text x="380" y="423" text-anchor="end" font-size="16" fill="{t["muted"]}">Top languages by bytes</text>
  <rect x="20" y="443" width="360" height="10" rx="5" fill="{t["border"]}" />
  <g clip-path="url(#language-bar)">{''.join(segments)}</g>
  {''.join(legend)}
</svg>
"""
    return validate_svg(svg, f"telemetry-{theme_name}.svg")


def render_selected_systems_html(config: dict[str, Any], metrics: ProfileMetrics) -> str:
    """Render single-column GitHub headings with project details and links."""
    entries = []
    for item in config.get("featured_systems", []):
        name = esc(item["name"])
        url = item.get("url")
        title = f'<a href="{esc(url)}">{name}</a>' if url else name
        stars = metrics.repo_stars.get((item.get("repo") or "").lower(), 0)
        tags = " ".join(f"<code>{esc(tag)}</code>" for tag in item.get("tags", []))
        links = [
            f'<a href="{esc(link["url"])}">{esc(link["label"])}</a>'
            for link in item.get("links", [])
        ]
        metadata = [*links, tags]
        if stars:
            metadata.append(f"{stars:,} {'star' if stars == 1 else 'stars'}")
        entries.append(
            f"<h3>{title}</h3>\n"
            f"<p><strong>{esc(item['tagline'])}</strong> {esc(item['summary'])}</p>\n"
            f"<p>{' · '.join(filter(None, metadata))}</p>"
        )
    return "\n\n".join(entries)


def render_recent_activity_html(metrics: ProfileMetrics) -> str:
    """Render a wrap-friendly feed of recently active public repositories."""
    if not metrics.recent_repos:
        return "_Recent public repository telemetry will populate on the next scheduled sync._"

    entries = []
    for repo in metrics.recent_repos:
        description = f"<br />{esc(' '.join(repo.description.split()))}" if repo.description else ""
        updated = format_month_year(repo.pushed_at)
        details = " · ".join(filter(None, (repo.language, updated)))
        metadata = f"<br /><sub>{esc(details)}</sub>" if details else ""
        entries.append(
            f'  <li><a href="{esc(repo.url)}"><strong>{esc(repo.name)}</strong></a>'
            f"{description}{metadata}</li>"
        )
    return "\n".join(["<ul>", *entries, "</ul>"])


def render_telemetry_details(root: Path, metrics: ProfileMetrics) -> str:
    """Include the underlying chart data and available Actions graphics."""
    totals = " · ".join(f"{label}: {value:,}" for _, label, value in telemetry_metrics(metrics))
    weeks = " → ".join(f"{count:,}" for count in weekly_contributions(metrics))
    languages = " · ".join(
        f"{language.name}: {language.pct:.1f}%" for language in metrics.top_languages[:6]
    ) or "No language telemetry available yet."
    blocks = [
        "<details>\n<summary>Detailed activity</summary>",
        f"<p>{esc(totals)}</p>",
        f"<p><strong>Weekly contributions, oldest to latest</strong><br />{esc(weeks)}</p>",
        f"<p><strong>Top languages by bytes in owned public repositories</strong><br />{esc(languages)}</p>",
    ]

    if (root / "profile/metrics-isocalendar.svg").exists():
        blocks.append('<p><img alt="Isometric contribution calendar" src="./profile/metrics-isocalendar.svg" /></p>')

    for filename, alt in (
        ("4-productive-time.svg", "Productive coding hours (Asia/Jakarta)"),
        ("2-most-commit-language.svg", "Most commits by language"),
    ):
        light = f"profile/summary-light/{filename}"
        dark = f"profile/summary-dark/{filename}"
        if (root / light).exists() and (root / dark).exists():
            blocks.append(
                "<p><picture>\n"
                f'  <source media="(prefers-color-scheme: dark)" srcset="./{dark}" />\n'
                f'  <img alt="{alt}" src="./{light}" />\n'
                "</picture></p>"
            )

    return "\n\n".join([*blocks, "</details>"])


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
            "HERO_LINE": identity["hero_line"],
            "SELECTED_SYSTEMS": render_selected_systems_html(config, metrics),
            "RECENT_ACTIVITY": render_recent_activity_html(metrics),
            "DEEP_DIVE_ANALYTICS": render_telemetry_details(root, metrics),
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
        root / "profile" / "hero-light.svg": render_hero_svg(config, "light"),
        root / "profile" / "hero-dark.svg": render_hero_svg(config, "dark"),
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
