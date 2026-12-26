#!/usr/bin/env python3
"""Tự động tổng hợp chỉ số LOC của SQKhanh + toàn bộ dàn AI Agent (loại trừ người thật khác & dependency bots),
ghi lịch sử CSV và cập nhật README.md."""

import csv
import json
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path

USER = os.environ.get("GH_USER", "SQKhanh").strip() or "SQKhanh"
GH_PAT = (os.environ.get("GH_PAT") or "").strip() or None
TOKEN = GH_PAT or (os.environ.get("GITHUB_TOKEN") or "").strip() or None

REPO_ROOT = Path(__file__).resolve().parents[2]
README_PATH = REPO_ROOT / "README.md"
HISTORY_PATH = REPO_ROOT / ".github" / "loc_history.csv"

START_MARKER = "<!-- LOC_BADGES:START -->"
END_MARKER = "<!-- LOC_BADGES:END -->"
VN_TZ = timezone(timedelta(hours=7))
CSV_FIELDS = ["date", "total_loc", "added", "deleted", "delta_net", "commits", "repos", "runs"]

EXCLUDED_BOTS = {
    "dependabot[bot]",
    "dependabot-preview[bot]",
    "renovate[bot]",
    "github-actions[bot]",
    "pre-commit-ci[bot]",
    "snyk-bot",
}


def api(path: str):
    headers = {
        "Accept": "application/vnd.github+json",
        "User-Agent": f"{USER}-loc-bot",
    }
    if TOKEN:
        headers["Authorization"] = f"Bearer {TOKEN}"
    req = urllib.request.Request("https://api.github.com" + path, headers=headers)
    with urllib.request.urlopen(req, timeout=30) as resp:
        if resp.status == 202:
            return None
        if resp.status == 204:
            return []
        body = resp.read()
        return json.loads(body) if body else []


def list_owned_repos() -> list[dict]:
    base = "/user/repos?affiliation=owner" if GH_PAT else f"/users/{USER}/repos?type=owner"
    repos: list[dict] = []
    page = 1
    while True:
        batch = api(f"{base}&per_page=100&page={page}")
        if not isinstance(batch, list) or not batch:
            break
        repos.extend(batch)
        if len(batch) < 100:
            break
        page += 1
    return repos


def fetch_stats_endpoint(repo_names: list[str], endpoint: str) -> dict[str, list]:
    """Kéo endpoint thống kê GitHub (/stats/code_frequency hoặc /stats/contributors) với retry khi HTTP 202."""
    results: dict[str, list] = {}
    pending = list(repo_names)
    deadline = time.time() + 240
    wait = 5

    while pending:
        still: list[str] = []
        for name in pending:
            try:
                data = api(f"/repos/{USER}/{urllib.parse.quote(name)}/stats/{endpoint}")
            except urllib.error.HTTPError as err:
                if err.code in (204, 404, 409, 422, 451):
                    continue
                raise
            if data is None:
                still.append(name)
            elif isinstance(data, list):
                results[name] = data
            else:
                results[name] = []
        pending = still
        if pending and time.time() >= deadline:
            print(f"Cảnh báo: quá thời gian chờ {len(pending)} repo cho stats/{endpoint}.")
            break
        if pending:
            time.sleep(wait)
            wait = min(wait * 2, 30)

    return results


def compute_repo_loc(freq_data: list, contrib_data: list) -> tuple[int, int, int]:
    """
    Tính (commits, added, deleted) của chủ repo + toàn bộ dàn AI Agent:
      total(code_frequency) - other_human_users(contributors) - excluded_dependency_bots(contributors)
    """
    repo_added = sum(max(0, int(w[1])) for w in freq_data if isinstance(w, list) and len(w) >= 3)
    repo_deleted = sum(abs(int(w[2])) for w in freq_data if isinstance(w, list) and len(w) >= 3)

    owner_commits = 0
    owner_added = 0
    owner_deleted = 0
    excluded_added = 0
    excluded_deleted = 0

    for item in contrib_data:
        if not isinstance(item, dict):
            continue
        author = item.get("author") or {}
        login = str(author.get("login", "")).strip()
        login_lower = login.lower()
        author_type = str(author.get("type", "")).strip()
        weeks = item.get("weeks") or []
        c_total = int(item.get("total", 0))
        c_add = sum(int(w.get("a", 0)) for w in weeks)
        c_del = sum(int(w.get("d", 0)) for w in weeks)

        if login_lower == USER.lower():
            owner_commits += c_total
            owner_added += c_add
            owner_deleted += c_del
        elif login_lower in EXCLUDED_BOTS:
            excluded_added += c_add
            excluded_deleted += c_del
        elif author_type == "User" and login:
            # Người thật khác (bạn cùng nhóm / cộng tác viên) -> trừ ra
            excluded_added += c_add
            excluded_deleted += c_del

    if freq_data:
        net_added = max(owner_added, repo_added - excluded_added)
        net_deleted = max(owner_deleted, repo_deleted - excluded_deleted)
    else:
        net_added = owner_added
        net_deleted = owner_deleted

    return owner_commits, net_added, net_deleted


def format_compact(value: int, sign: str) -> str:
    n = abs(value)
    if n >= 1_000_000:
        return f"{sign}{n / 1_000_000:.2f}M"
    if n >= 1_000:
        return f"{sign}{n / 1_000:.1f}K"
    return f"{sign}{n:,}"


def shield_url(label: str, message: str, color: str) -> str:
    params = urllib.parse.urlencode(
        {
            "label": label,
            "message": message,
            "color": color,
            "style": "for-the-badge",
        },
        quote_via=urllib.parse.quote,
    )
    return f"https://img.shields.io/static/v1?{params}"


def update_history(today_iso: str, total_loc: int, added: int, deleted: int, commits: int, repos: int) -> tuple[int, int]:
    rows: list[dict[str, str]] = []
    if HISTORY_PATH.exists():
        with HISTORY_PATH.open("r", encoding="utf-8", newline="") as f:
            reader = csv.DictReader(f)
            for row in reader:
                if row.get("date"):
                    rows.append(row)

    prev_rows = [r for r in rows if r["date"] != today_iso]
    prev_total = int(prev_rows[-1]["total_loc"]) if prev_rows else total_loc
    delta_net = total_loc - prev_total

    existing_today = next((r for r in rows if r["date"] == today_iso), None)
    runs_today = int(existing_today["runs"]) + 1 if existing_today and existing_today.get("runs") else 1

    new_row = {
        "date": today_iso,
        "total_loc": str(total_loc),
        "added": str(added),
        "deleted": str(deleted),
        "delta_net": str(delta_net),
        "commits": str(commits),
        "repos": str(repos),
        "runs": str(runs_today),
    }

    updated_rows = prev_rows + [new_row]
    updated_rows.sort(key=lambda r: r["date"])

    HISTORY_PATH.parent.mkdir(parents=True, exist_ok=True)
    with HISTORY_PATH.open("w", encoding="utf-8", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=CSV_FIELDS)
        writer.writeheader()
        writer.writerows(updated_rows)

    return len(updated_rows), delta_net


def build_badge_block(total_loc: int, added: int, deleted: int, today_vn: str, days_tracked: int) -> str:
    total_img = shield_url("📦 Total LOC", f"{total_loc:,}", "007ec6")
    added_img = shield_url("📈 Added", format_compact(added, "+"), "2ea44f")
    deleted_img = shield_url("📉 Deleted", format_compact(deleted, "-"), "d73a49")
    day_label = f"{today_vn} · #{days_tracked}d"
    updated_img = shield_url("🤖 Bot Updated", day_label, "6f42c1")

    return "\n".join(
        [
            START_MARKER,
            "<p>",
            f'  <img src="{total_img}" alt="Total LOC" />',
            f'  <img src="{added_img}" alt="Added" />',
            f'  <img src="{deleted_img}" alt="Deleted" />',
            '  <a href="./.github/loc_history.csv">',
            f'    <img src="{updated_img}" alt="Bot Updated" />',
            "  </a>",
            "</p>",
            END_MARKER,
        ]
    )


def update_readme(badge_block: str) -> None:
    content = README_PATH.read_text(encoding="utf-8")
    pattern = re.compile(
        re.escape(START_MARKER) + r".*?" + re.escape(END_MARKER),
        flags=re.DOTALL,
    )
    if not pattern.search(content):
        raise RuntimeError("Không tìm thấy cặp thẻ LOC_BADGES trong README.md")
    new_content = pattern.sub(badge_block, content, count=1)
    README_PATH.write_text(new_content, encoding="utf-8", newline="\n")


def main() -> int:
    if not TOKEN:
        print("Lỗi: thiếu GH_PAT hoặc GITHUB_TOKEN trong biến môi trường.", file=sys.stderr)
        return 1

    owned = [r["name"] for r in list_owned_repos() if not r.get("fork")]
    freq_map = fetch_stats_endpoint(owned, "code_frequency")
    contrib_map = fetch_stats_endpoint(owned, "contributors")

    commits = 0
    added = 0
    deleted = 0
    for name in owned:
        c, a, d = compute_repo_loc(freq_map.get(name, []), contrib_map.get(name, []))
        commits += c
        added += a
        deleted += d

    total_loc = added - deleted

    now_vn = datetime.now(VN_TZ)
    today_iso = now_vn.strftime("%Y-%m-%d")
    today_vn = now_vn.strftime("%d/%m/%Y")

    days_tracked, delta_net = update_history(
        today_iso=today_iso,
        total_loc=total_loc,
        added=added,
        deleted=deleted,
        commits=commits,
        repos=len(owned),
    )
    badge_block = build_badge_block(total_loc, added, deleted, today_vn, days_tracked)
    update_readme(badge_block)

    scope_label = "public + private (GH_PAT)" if GH_PAT else "public only (GITHUB_TOKEN)"
    print(f"Scope      : {scope_label} | Mode: owner + all AI agents (excluding other humans)")
    print(f"Repos      : {len(owned)}")
    print(f"Commits    : {commits:,}")
    print(f"LOC added  : {added:,}")
    print(f"LOC del    : {deleted:,}")
    print(f"LOC net    : {total_loc:,} (delta: {delta_net:+,})")
    print(f"History    : {days_tracked} ngày đã lưu trong .github/loc_history.csv")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
