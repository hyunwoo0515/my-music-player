#!/usr/bin/env python3
"""Daily MUSE chart collector.

Collects Korea's YouTube Music-category most-popular videos, stores daily
view-count snapshots, and builds a provisional TOP 50 using 7-day/30-day
view increases (70:30).

Important limitations:
- YouTube's mostPopular endpoint is a candidate source, not a complete music chart.
- The API does not reliably certify that a video is an official release.
- Same-song detection is title-based and therefore approximate.
- A full 70:30 chart is only available after enough history exists (30 days).
"""

from __future__ import annotations

import json
import os
import re
import sys
import time
from datetime import date, datetime, timedelta
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import Request, urlopen
from zoneinfo import ZoneInfo

API_URL = "https://youtube.googleapis.com/youtube/v3/videos"
ROOT = Path(__file__).resolve().parent
HISTORY_PATH = ROOT / "data" / "history.json"
CHART_PATH = ROOT / "chart.json"
KST = ZoneInfo("Asia/Seoul")
MAX_PAGES = 3
PAGE_SIZE = 50
MIN_DURATION_SECONDS = 120
TOP_N = 50
HISTORY_DAYS_TO_KEEP = 45

EXCLUDE_TERMS = [
    "직캠", "fancam", "fan cam", "무대", "stage mix", "stage", "cover",
    "커버", "리액션", "reaction", "댄스 커버", "dance cover", "쇼츠",
    "shorts", "teaser", "티저", "연습실", "practice", "안무 영상",
    "dance practice", "라이브 클립", "live clip", "콘서트", "concert",
]

# Remove common release labels and formatting to improve duplicate matching.
REMOVE_PATTERNS = [
    r"\[.*?\]", r"\(.*?\)", r"\{.*?\}",
    r"\bofficial\s*(music\s*)?video\b", r"\bofficial\s*mv\b",
    r"\bmv\b", r"\blyrics?\b", r"\blyric\s*video\b",
    r"\baudio\b", r"\bvisuali[sz]er\b", r"\bofficial\b",
    r"공식\s*(뮤직비디오|음원|영상)", r"뮤직비디오", r"가사\s*영상",
    r"비주얼라이저", r"오디오",
]

def api_get(params: dict) -> dict:
    query = urlencode(params)
    req = Request(
        f"{API_URL}?{query}",
        headers={"Accept": "application/json", "User-Agent": "MUSE-Chart-Collector/1.0"},
    )
    try:
        with urlopen(req, timeout=30) as response:
            return json.loads(response.read().decode("utf-8"))
    except HTTPError as exc:
        detail = exc.read().decode("utf-8", errors="replace")
        raise RuntimeError(f"YouTube API HTTP {exc.code}: {detail[:800]}") from exc
    except URLError as exc:
        raise RuntimeError(f"Network error calling YouTube API: {exc}") from exc

def parse_duration(value: str) -> int:
    match = re.fullmatch(r"PT(?:(\d+)H)?(?:(\d+)M)?(?:(\d+)S)?", value or "")
    if not match:
        return 0
    hours, minutes, seconds = (int(x or 0) for x in match.groups())
    return hours * 3600 + minutes * 60 + seconds

def get_candidates(api_key: str) -> list[dict]:
    videos: list[dict] = []
    page_token = None
    for _ in range(MAX_PAGES):
        params = {
            "part": "snippet,statistics,contentDetails",
            "chart": "mostPopular",
            "regionCode": "KR",
            "videoCategoryId": "10",
            "maxResults": PAGE_SIZE,
            "key": api_key,
        }
        if page_token:
            params["pageToken"] = page_token
        payload = api_get(params)
        videos.extend(payload.get("items", []))
        page_token = payload.get("nextPageToken")
        if not page_token:
            break
        time.sleep(0.15)

    results = []
    for item in videos:
        snippet = item.get("snippet", {})
        stats = item.get("statistics", {})
        details = item.get("contentDetails", {})
        title = snippet.get("title", "").strip()
        description = snippet.get("description", "")
        searchable = f"{title} {description[:500]}".lower()

        if parse_duration(details.get("duration", "")) < MIN_DURATION_SECONDS:
            continue
        if snippet.get("liveBroadcastContent") == "live":
            continue
        if any(term.lower() in searchable for term in EXCLUDE_TERMS):
            continue

        # The category and text filters narrow candidates but do not prove
        # that the uploader owns the recording or that the video is official.
        try:
            views = int(stats.get("viewCount", 0))
        except (TypeError, ValueError):
            views = 0

        results.append({
            "videoId": item.get("id"),
            "title": title,
            "channelTitle": snippet.get("channelTitle", ""),
            "publishedAt": snippet.get("publishedAt", ""),
            "durationSeconds": parse_duration(details.get("duration", "")),
            "viewCount": views,
            "url": f"https://www.youtube.com/watch?v={item.get('id')}",
        })
    return results

def load_history() -> dict:
    if not HISTORY_PATH.exists():
        return {"videos": {}}
    try:
        data = json.loads(HISTORY_PATH.read_text(encoding="utf-8"))
        if isinstance(data, dict) and isinstance(data.get("videos"), dict):
            return data
    except (json.JSONDecodeError, OSError):
        pass
    raise RuntimeError("data/history.json is unreadable; refusing to overwrite it.")

def save_json(path: Path, data: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_suffix(path.suffix + ".tmp")
    temp.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    temp.replace(path)

def record_snapshots(candidates: list[dict], history: dict, today: date) -> None:
    videos = history.setdefault("videos", {})
    day_key = today.isoformat()
    for item in candidates:
        video_id = item["videoId"]
        entry = videos.setdefault(video_id, {"snapshots": []})
        snapshots = [s for s in entry.get("snapshots", []) if s.get("date") != day_key]
        snapshots.append({"date": day_key, "views": item["viewCount"]})
        snapshots.sort(key=lambda x: x["date"])
        cutoff = (today - timedelta(days=HISTORY_DAYS_TO_KEEP)).isoformat()
        entry["snapshots"] = [s for s in snapshots if s.get("date", "") >= cutoff]

def increase_from_days(snapshots: list[dict], today: date, days: int, current_views: int):
    target = (today - timedelta(days=days)).isoformat()
    eligible = [s for s in snapshots if s.get("date", "") <= target]
    if not eligible:
        return None
    baseline = max(eligible, key=lambda s: s["date"])
    try:
        return max(0, current_views - int(baseline["views"]))
    except (KeyError, TypeError, ValueError):
        return None

def normalize_scores(values: list[float]) -> list[float]:
    if not values:
        return []
    low, high = min(values), max(values)
    if high == low:
        return [0.0 for _ in values]
    return [(v - low) / (high - low) * 100.0 for v in values]

def song_key(title: str) -> str:
    value = title.lower()
    for pattern in REMOVE_PATTERNS:
        value = re.sub(pattern, " ", value, flags=re.IGNORECASE)
    value = re.sub(r"[^0-9a-z가-힣]+", " ", value)
    value = re.sub(r"\s+", " ", value).strip()
    return value

def build_chart(candidates: list[dict], history: dict, today: date) -> dict:
    rows = []
    videos = history.get("videos", {})
    for item in candidates:
        entry = videos.get(item["videoId"], {})
        snapshots = entry.get("snapshots", [])
        v7 = increase_from_days(snapshots, today, 7, item["viewCount"])
        v30 = increase_from_days(snapshots, today, 30, item["viewCount"])
        rows.append({**item, "views7d": v7, "views30d": v30})

    eligible = [r for r in rows if r["views7d"] is not None and r["views30d"] is not None]
    ready = len(eligible) > 0
    if eligible:
        n7 = normalize_scores([float(r["views7d"]) for r in eligible])
        n30 = normalize_scores([float(r["views30d"]) for r in eligible])
        for row, score7, score30 in zip(eligible, n7, n30):
            row["score7d"] = round(score7, 2)
            row["score30d"] = round(score30, 2)
            row["score"] = round(score7 * 0.70 + score30 * 0.30, 2)

        eligible.sort(key=lambda r: (r["score"], r["views7d"], r["views30d"]), reverse=True)

    # Keep only one video per approximate normalized title, retaining the
    # highest-scoring occurrence. This is not perfect artist+track matching.
    unique = []
    seen = set()
    for row in eligible:
        key = song_key(row["title"])
        if not key or key in seen:
            continue
        seen.add(key)
        unique.append(row)
        if len(unique) >= TOP_N:
            break

    for index, row in enumerate(unique, start=1):
        row["rank"] = index

    return {
        "service": "MUSE",
        "chartName": "MUSE KOREA YOUTUBE MUSIC TOP 50",
        "updatedAt": datetime.now(KST).isoformat(timespec="seconds"),
        "region": "KR",
        "status": "ready" if ready else "collecting",
        "scoreWeights": {"views7d": 70, "views30d": 30},
        "historyDaysRequired": 30,
        "candidateCount": len(candidates),
        "eligibleCount": len(eligible),
        "chartCount": len(unique),
        "note": (
            "후보는 YouTube 인기 음악 카테고리에서 수집합니다. "
            "공식 업로더 여부와 동일 곡 판별은 자동 추정이므로 완벽하지 않을 수 있습니다."
        ),
        "items": unique,
    }

def main() -> int:
    api_key = os.environ.get("YOUTUBE_API_KEY", "").strip()
    if not api_key:
        print("ERROR: YOUTUBE_API_KEY secret is missing.", file=sys.stderr)
        return 1

    today = datetime.now(KST).date()
    print(f"Collecting Korea music candidates for {today.isoformat()}...")
    candidates = get_candidates(api_key)
    print(f"Received {len(candidates)} candidates after basic filters.")

    history = load_history()
    record_snapshots(candidates, history, today)
    previous_chart = {}
    if CHART_PATH.exists():
        try:
            previous_chart = json.loads(CHART_PATH.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            previous_chart = {}
    chart = build_chart(candidates, history, today)

    # Compare only against the immediately previous completed chart. During
    # initial collection, do not label every first-ever entry as NEW.
    previous_is_yesterday = False
    try:
        previous_date = datetime.fromisoformat(previous_chart.get("updatedAt", "")).astimezone(KST).date()
        previous_is_yesterday = previous_date == today - timedelta(days=1)
    except (TypeError, ValueError):
        previous_is_yesterday = False
    if chart.get("status") == "ready" and previous_chart.get("status") == "ready" and previous_is_yesterday:
        previous_by_key = {song_key(x.get("title", "")): x for x in previous_chart.get("items", []) if x.get("title")}
        for row in chart.get("items", []):
            old = previous_by_key.get(song_key(row.get("title", "")))
            if old:
                old_rank = int(old.get("rank", 0) or 0)
                row["previousRank"] = old_rank or None
                delta = old_rank - int(row.get("rank", 0) or 0)
                row["rankChange"] = delta
                row["movement"] = f"▲ {delta}" if delta > 0 else (f"▼ {abs(delta)}" if delta < 0 else "-")
            else:
                row["previousRank"] = None
                row["rankChange"] = None
                row["movement"] = "NEW"
    else:
        for row in chart.get("items", []):
            row["previousRank"] = None
            row["rankChange"] = None
            row["movement"] = "—"

    save_json(HISTORY_PATH, history)
    save_json(CHART_PATH, chart)
    print(
        f"Saved chart.json: status={chart['status']}, "
        f"candidates={chart['candidateCount']}, eligible={chart['eligibleCount']}, "
        f"chartCount={chart['chartCount']}"
    )
    if chart["status"] != "ready":
        print("A full 7-day/30-day score is not ready yet; continue collecting daily.")
    return 0

if __name__ == "__main__":
    raise SystemExit(main())
