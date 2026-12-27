#!/usr/bin/env python3
"""Daily MUSE chart collector.

Collects Korean music video candidates from YouTube,
stores daily view-count snapshots, and builds a provisional TOP 50.

Ranking:
- Initial: cumulative views
- After 7 days: 7-day view growth
- After 30 days: 7-day growth 70% + 30-day growth 30%

Album artwork:
- Best-effort Apple iTunes catalog matching
- Successful results are cached
- Failed lookups are retried on future runs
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


# --------------------------------------------------
# CONFIGURATION
# --------------------------------------------------

API_URL = "https://youtube.googleapis.com/youtube/v3/videos"
SEARCH_API_URL = "https://youtube.googleapis.com/youtube/v3/search"
ITUNES_API_URL = "https://itunes.apple.com/search"

ROOT = Path(__file__).resolve().parent
HISTORY_PATH = ROOT / "data" / "history.json"
CHART_PATH = ROOT / "chart.json"

KST = ZoneInfo("Asia/Seoul")

MAX_PAGES = 3
PAGE_SIZE = 50
MIN_DURATION_SECONDS = 120
TOP_N = 50
HISTORY_DAYS_TO_KEEP = 45

USER_AGENT = "MUSE-Chart-Collector/1.0"


EXCLUDE_TERMS = [
    "직캠", "fancam", "fan cam", "무대", "stage mix", "stage",
    "cover", "커버", "리액션", "reaction", "댄스 커버",
    "dance cover", "쇼츠", "shorts", "teaser", "티저",
    "연습실", "practice", "안무 영상", "dance practice",
    "라이브 클립", "live clip", "콘서트", "concert",
]


REMOVE_PATTERNS = [
    r"\[.*?\]",
    r"\(.*?\)",
    r"\{.*?\}",
    r"\bofficial\s*(music\s*)?video\b",
    r"\bofficial\s*mv\b",
    r"\bmv\b",
    r"\blyrics?\b",
    r"\blyric\s*video\b",
    r"\baudio\b",
    r"\bvisuali[sz]er\b",
    r"\bofficial\b",
    r"공식\s*(뮤직비디오|음원|영상)",
    r"뮤직비디오",
    r"가사\s*영상",
    r"비주얼라이저",
    r"오디오",
]


# --------------------------------------------------
# API REQUEST FUNCTIONS
# --------------------------------------------------

def request_json(url: str, timeout: int = 30) -> dict:
    req = Request(
        url,
        headers={
            "Accept": "application/json",
            "User-Agent": USER_AGENT,
        },
    )

    try:
        with urlopen(req, timeout=timeout) as response:
            return json.loads(
                response.read().decode("utf-8")
            )

    except HTTPError as exc:
        detail = exc.read().decode(
            "utf-8",
            errors="replace"
        )
        raise RuntimeError(
            f"HTTP {exc.code}: {detail[:800]}"
        ) from exc

    except URLError as exc:
        raise RuntimeError(
            f"Network error: {exc}"
        ) from exc


def api_get(params: dict) -> dict:
    query = urlencode(params)
    return request_json(f"{API_URL}?{query}")


def search_api_get(params: dict) -> dict:
    query = urlencode(params)
    return request_json(f"{SEARCH_API_URL}?{query}")


# --------------------------------------------------
# BASIC UTILITIES
# --------------------------------------------------

def parse_duration(value: str) -> int:
    match = re.fullmatch(
        r"PT(?:(\d+)H)?(?:(\d+)M)?(?:(\d+)S)?",
        value or ""
    )

    if not match:
        return 0

    hours, minutes, seconds = (
        int(x or 0) for x in match.groups()
    )

    return hours * 3600 + minutes * 60 + seconds


def song_key(title: str) -> str:
    value = (title or "").lower()

    for pattern in REMOVE_PATTERNS:
        value = re.sub(
            pattern,
            " ",
            value,
            flags=re.IGNORECASE
        )

    value = re.sub(
        r"[^0-9a-z가-힣]+",
        " ",
        value
    )

    value = re.sub(r"\s+", " ", value).strip()

    return value


def normalize_scores(values: list[float]) -> list[float]:
    if not values:
        return []

    low = min(values)
    high = max(values)

    if high == low:
        return [0.0 for _ in values]

    return [
        (value - low) / (high - low) * 100.0
        for value in values
    ]


# --------------------------------------------------
# ALBUM ART SEARCH
# --------------------------------------------------

def lookup_album_art(
    title: str,
    channel: str
) -> str | None:

    term = re.sub(
        r"\[[^]]*\]|\([^)]*\)",
        " ",
        title or ""
    )

    term = re.sub(
        r"\b(official|mv|music video|lyrics?|audio)\b",
        " ",
        term,
        flags=re.IGNORECASE
    )

    term = re.sub(
        r"\s+",
        " ",
        term
    ).strip()

    if not term:
        return None

    params = urlencode({
        "term": term[:100],
        "entity": "song",
        "country": "kr",
        "limit": 8,
    })

    try:
        payload = request_json(
            f"{ITUNES_API_URL}?{params}",
            timeout=8
        )

        results = payload.get("results", [])

    except Exception:
        return None

    def normalize_tokens(value: str) -> set[str]:
        return set(
            re.findall(
                r"[0-9a-z가-힣]+",
                (value or "").lower()
            )
        )

    wanted = normalize_tokens(term)

    ranked = []

    for result in results:
        track = normalize_tokens(
            result.get("trackName", "")
        )

        overlap = (
            len(wanted & track) /
            max(1, len(wanted))
        )

        if overlap >= 0.6:
            artwork = (
                result.get("artworkUrl600")
                or result.get("artworkUrl100")
            )

            if artwork:
                ranked.append((overlap, artwork))

    ranked.sort(
        key=lambda item: item[0],
        reverse=True
    )

    if not ranked:
        return None

    # Avoid returning artwork when the top matches are equally likely.
    if (
        len(ranked) > 1
        and ranked[0][0] == ranked[1][0]
    ):
        return None

    return ranked[0][1]
    

# --------------------------------------------------
# CANDIDATE COLLECTION
# --------------------------------------------------

def get_candidates(api_key: str) -> list[dict]:

    videos_by_id = {}

    # 1. YouTube popular music videos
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

        for item in payload.get("items", []):
            video_id = item.get("id")

            if video_id:
                videos_by_id[video_id] = item

        page_token = payload.get("nextPageToken")

        if not page_token:
            break

        time.sleep(0.15)

    # 2. Genre-based candidate searches
    search_queries = [
        "국내 인기 가요 신곡",
        "국내 발라드 인기곡",
        "국내 힙합 인기곡",
        "국내 R&B 인기곡",
        "국내 밴드 록 음악",
        "국내 드라마 OST 인기곡",
    ]

    discovered_ids = set(videos_by_id.keys())

    for search_query in search_queries:

        params = {
            "part": "snippet",
            "q": search_query,
            "type": "video",
            "regionCode": "KR",
            "videoCategoryId": "10",
            "order": "viewCount",
            "maxResults": 50,
            "key": api_key,
        }

        payload = search_api_get(params)

        for item in payload.get("items", []):

            video_id = item.get(
                "id", {}
            ).get("videoId")

            if video_id:
                discovered_ids.add(video_id)

        time.sleep(0.2)

    # 3. Fetch detailed information
    missing_ids = list(
        discovered_ids - set(videos_by_id.keys())
    )

    for start in range(0, len(missing_ids), 50):

        batch = missing_ids[start:start + 50]

        payload = api_get({
            "part": "snippet,statistics,contentDetails",
            "id": ",".join(batch),
            "maxResults": 50,
            "key": api_key,
        })

        for item in payload.get("items", []):

            video_id = item.get("id")

            if video_id:
                videos_by_id[video_id] = item

        time.sleep(0.15)

    # 4. Apply filters
    results = []

    for item in videos_by_id.values():

        snippet = item.get("snippet", {})
        stats = item.get("statistics", {})
        details = item.get("contentDetails", {})

        title = snippet.get("title", "").strip()
        description = snippet.get("description", "")

        searchable = (
            f"{title} {description[:500]}"
        ).lower()

        duration = parse_duration(
            details.get("duration", "")
        )

        if duration < MIN_DURATION_SECONDS:
            continue

        if snippet.get("liveBroadcastContent") == "live":
            continue

        if any(
            term.lower() in searchable
            for term in EXCLUDE_TERMS
        ):
            continue

        try:
            views = int(
                stats.get("viewCount", 0)
            )
        except (TypeError, ValueError):
            views = 0

        results.append({
            "videoId": item.get("id"),
            "title": title,
            "channelTitle": snippet.get(
                "channelTitle", ""
            ),
            "publishedAt": snippet.get(
                "publishedAt", ""
            ),
            "durationSeconds": duration,
            "viewCount": views,
            "url": (
                "https://www.youtube.com/watch?v="
                f"{item.get('id')}"
            ),
        })

    return results


# --------------------------------------------------
# HISTORY MANAGEMENT
# --------------------------------------------------

def load_history() -> dict:

    if not HISTORY_PATH.exists():
        return {"videos": {}}

    try:
        data = json.loads(
            HISTORY_PATH.read_text(
                encoding="utf-8"
            )
        )

        if (
            isinstance(data, dict)
            and isinstance(data.get("videos"), dict)
        ):
            return data

    except (json.JSONDecodeError, OSError):
        pass

    raise RuntimeError(
        "data/history.json is unreadable; "
        "refusing to overwrite it."
    )


def save_json(path: Path, data: dict) -> None:

    path.parent.mkdir(
        parents=True,
        exist_ok=True
    )

    temp = path.with_suffix(
        path.suffix + ".tmp"
    )

    temp.write_text(
        json.dumps(
            data,
            ensure_ascii=False,
            indent=2
        ) + "\n",
        encoding="utf-8"
    )

    temp.replace(path)


def record_snapshots(
    candidates: list[dict],
    history: dict,
    today: date
) -> None:

    videos = history.setdefault("videos", {})
    day_key = today.isoformat()

    cutoff = (
        today - timedelta(days=HISTORY_DAYS_TO_KEEP)
    ).isoformat()

    for item in candidates:

        video_id = item["videoId"]

        entry = videos.setdefault(
            video_id,
            {"snapshots": []}
        )

        snapshots = [
            snapshot
            for snapshot in entry.get("snapshots", [])
            if snapshot.get("date") != day_key
        ]

        snapshots.append({
            "date": day_key,
            "views": item["viewCount"],
        })

        snapshots.sort(
            key=lambda snapshot: snapshot["date"]
        )

        entry["snapshots"] = [
            snapshot
            for snapshot in snapshots
            if snapshot.get("date", "") >= cutoff
        ]


def increase_from_days(
    snapshots: list[dict],
    today: date,
    days: int,
    current_views: int
):

    target = (
        today - timedelta(days=days)
    ).isoformat()

    eligible = [
        snapshot
        for snapshot in snapshots
        if snapshot.get("date", "") <= target
    ]

    if not eligible:
        return None

    baseline = max(
        eligible,
        key=lambda snapshot: snapshot["date"]
    )

    try:
        return max(
            0,
            current_views - int(baseline["views"])
        )

    except (KeyError, TypeError, ValueError):
        return None


# --------------------------------------------------
# CHART GENERATION
# --------------------------------------------------

def build_chart(
    candidates: list[dict],
    history: dict,
    today: date
) -> dict:

    rows = []
    videos = history.get("videos", {})

    all_dates = []

    for entry in videos.values():

        for snapshot in entry.get("snapshots", []):

            try:
                all_dates.append(
                    date.fromisoformat(
                        snapshot.get("date", "")
                    )
                )

            except (TypeError, ValueError):
                pass

    history_age = (
        (today - min(all_dates)).days
        if all_dates else 0
    )

    # Calculate view growth
    for item in candidates:

        entry = videos.get(
            item["videoId"],
            {}
        )

        snapshots = entry.get("snapshots", [])

        views7d = increase_from_days(
            snapshots,
            today,
            7,
            item["viewCount"]
        )

        views30d = increase_from_days(
            snapshots,
            today,
            30,
            item["viewCount"]
        )

        rows.append({
            **item,
            "views7d": views7d,
            "views30d": views30d,
        })

    weekly = [
        row
        for row in rows
        if row["views7d"] is not None
    ]

    final_ready = (
        history_age >= 30
        and any(
            row["views30d"] is not None
            for row in weekly
        )
    )

    # Select ranking formula
    if final_ready:

        stage = "final"

        eligible = [
            row
            for row in weekly
            if row["views30d"] is not None
        ]

        normalized7 = normalize_scores([
            float(row["views7d"])
            for row in eligible
        ])

        normalized30 = normalize_scores([
            float(row["views30d"])
            for row in eligible
        ])

        for row, score7, score30 in zip(
            eligible,
            normalized7,
            normalized30
        ):

            row["score7d"] = round(score7, 2)
            row["score30d"] = round(score30, 2)

            row["score"] = round(
                score7 * 0.70 + score30 * 0.30,
                2
            )

        eligible.sort(
            key=lambda row: (
                row["score"],
                row["views7d"],
                row["views30d"]
            ),
            reverse=True
        )

        formula = (
            "7-day growth 70% + 30-day growth 30%"
        )

    elif weekly:

        stage = "weekly"
        eligible = weekly

        eligible.sort(
            key=lambda row: (
                row["views7d"],
                row["viewCount"]
            ),
            reverse=True
        )

        formula = "7-day growth only (provisional)"

    else:

        stage = "cumulative"
        eligible = list(rows)

        eligible.sort(
            key=lambda row: row["viewCount"],
            reverse=True
        )

        formula = (
            "current cumulative views "
            "(initial provisional chart)"
        )

    # Remove duplicate songs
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

    # Album artwork cache
    art_cache = history.setdefault(
        "albumArt",
        {}
    )

    for row in unique:

        cache_key = song_key(row["title"])

        # Retry unsuccessful artwork lookups
        if not art_cache.get(cache_key):

            album_art = lookup_album_art(
                row["title"],
                row.get("channelTitle", "")
            )

            if album_art:
                art_cache[cache_key] = album_art

            time.sleep(0.12)

        row["albumArt"] = art_cache.get(
            cache_key
        )

    # Assign ranks
    for index, row in enumerate(
        unique,
        start=1
    ):
        row["rank"] = index

    # Build chart JSON
    return {
        "service": "MUSE",
        "chartName": "MUSE KOREA TOP 50",
        "updatedAt": datetime.now(
            KST
        ).isoformat(timespec="seconds"),
        "region": "KR",
        "status": "ready" if unique else "collecting",
        "stage": stage,
        "stageLabel": formula,
        "historyAgeDays": history_age,
        "scoreWeights": {
            "views7d": 70,
            "views30d": 30
        },
        "historyDaysRequired": 30,
        "candidateCount": len(candidates),
        "eligibleCount": len(eligible),
        "chartCount": len(unique),
        "note": (
            "초기에는 누적 조회수, 이후 7일 증가량, "
            "30일 기록이 쌓이면 7일 70%+30일 30%를 사용합니다. "
            "앨범 커버는 Apple/iTunes 검색 결과의 추정 매칭이며 "
            "찾지 못하면 표시하지 않습니다. "
            "후보 범위·공식 업로더 판별·동일 곡 판별에는 한계가 있습니다."
        ),
        "items": unique,
    }


# --------------------------------------------------
# MAIN
# --------------------------------------------------

def main() -> int:

    api_key = os.environ.get(
        "YOUTUBE_API_KEY",
        ""
    ).strip()

    if not api_key:

        print(
            "ERROR: YOUTUBE_API_KEY secret is missing.",
            file=sys.stderr
        )

        return 1

    today = datetime.now(KST).date()

    print(
        "Collecting Korea music candidates for "
        f"{today.isoformat()}..."
    )

    try:
        candidates = get_candidates(api_key)

    except Exception as exc:

        print(
            f"ERROR collecting candidates: {exc}",
            file=sys.stderr
        )

        return 1

    print(
        f"Received {len(candidates)} candidates "
        "after basic filters."
    )

    try:
        history = load_history()

        record_snapshots(
            candidates,
            history,
            today
        )

        previous_chart = {}

               if CHART_PATH.exists():

            try:
                previous_chart = json.loads(
                    CHART_PATH.read_text(
                        encoding="utf-8"
                    )
                )

            except (OSError, json.JSONDecodeError):
                previous_chart = {}

        if not isinstance(previous_chart, dict):
            previous_chart = {}

        chart = build_chart(
            candidates,
            history,
            today
        )

        # Compare against yesterday's completed chart
        previous_is_yesterday = False

        try:

            previous_date = datetime.fromisoformat(
                previous_chart.get("updatedAt", "")
            ).astimezone(KST).date()

            previous_is_yesterday = (
                previous_date == today - timedelta(days=1)
            )

        except (TypeError, ValueError):
            previous_is_yesterday = False

        comparable_chart = (
            chart.get("status") == "ready"
            and previous_chart.get("status") == "ready"
            and previous_chart.get("stage") == chart.get("stage")
            and previous_is_yesterday
        )

        if comparable_chart:

            previous_by_key = {
                song_key(item.get("title", "")): item
                for item in previous_chart.get("items", [])
                if item.get("title")
            }

            for row in chart.get("items", []):

                old = previous_by_key.get(
                    song_key(row.get("title", ""))
                )

                if old:

                    old_rank = int(
                        old.get("rank", 0) or 0
                    )

                    row["previousRank"] = (
                        old_rank or None
                    )

                    delta = (
                        old_rank
                        - int(row.get("rank", 0) or 0)
                    )

                    row["rankChange"] = delta

                    if delta > 0:
                        row["movement"] = f"▲ {delta}"

                    elif delta < 0:
                        row["movement"] = f"▼ {abs(delta)}"

                    else:
                        row["movement"] = "-"

                else:

                    row["previousRank"] = None
                    row["rankChange"] = None
                    row["movement"] = "NEW"

        else:

            for row in chart.get("items", []):

                row["previousRank"] = None
                row["rankChange"] = None
                row["movement"] = "—"

        # Save data
        save_json(
            HISTORY_PATH,
            history
        )

        save_json(
            CHART_PATH,
            chart
        )

        print(
            f"Saved chart.json: "
            f"status={chart['status']}, "
            f"candidates={chart['candidateCount']}, "
            f"eligible={chart['eligibleCount']}, "
            f"chartCount={chart['chartCount']}"
        )

        if chart["status"] != "ready":

            print(
                f"Chart stage: {chart.get('stage')} "
                f"({chart.get('stageLabel')}); "
                "continue collecting daily."
            )

        return 0

    except Exception as exc:

        print(
            f"ERROR building chart: {exc}",
            file=sys.stderr
        )

        return 1


if __name__ == "__main__":
    raise SystemExit(main())
