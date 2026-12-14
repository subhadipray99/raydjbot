import asyncio
import glob
import html
import json
import logging
import math
import os
import re
import subprocess
import threading
import time
import urllib.parse
import urllib.request
import uuid
from dataclasses import asdict, dataclass
import config

logger = logging.getLogger("MusicManager")

_DOWNLOAD_LOCKS_GUARD = threading.Lock()
_DOWNLOAD_LOCKS: dict[str, threading.Lock] = {}


def _get_download_lock(video_id: str) -> threading.Lock:
    """Return a per-track mutex so concurrent callers never read or overwrite an in-flight transcode."""
    key = (video_id or "default").strip().lower()
    with _DOWNLOAD_LOCKS_GUARD:
        lock = _DOWNLOAD_LOCKS.get(key)
        if lock is None:
            lock = threading.Lock()
            _DOWNLOAD_LOCKS[key] = lock
        return lock


def _probe_audio_duration_ffmpeg(mp3_path: str, ffmpeg_exe: str) -> int:
    """Probe encoded audio duration in seconds using ffmpeg stderr output."""
    try:
        proc = subprocess.run(
            [ffmpeg_exe, "-hide_banner", "-i", mp3_path],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            timeout=5,
        )
        m = re.search(r"Duration:\s*(\d+):(\d+):(\d+(?:\.\d+)?)", proc.stderr or "")
        if m:
            h, mn, sec = int(m.group(1)), int(m.group(2)), float(m.group(3))
            return int(round(h * 3600 + mn * 60 + sec))
    except Exception:
        pass
    return 0


def _cleanup_temp_prefix(tmp_prefix: str) -> None:
    """Remove any intermediate yt-dlp/ffmpeg files sharing tmp_prefix."""
    for path in glob.glob(f"{tmp_prefix}.*"):
        try:
            os.remove(path)
        except Exception:
            pass


def _publish_temp_mp3(tmp_mp3: str, out_file: str, ffmpeg_exe: str, target_duration: int = 0) -> bool:
    """Validate completed transcode (rejecting short previews for full tracks) and atomically move into cache."""
    if not os.path.exists(tmp_mp3) or os.path.getsize(tmp_mp3) <= 10000:
        return False
    dur = _probe_audio_duration_ffmpeg(tmp_mp3, ffmpeg_exe)
    if target_duration >= 90 and 0 < dur < 45:
        logger.warning(
            f"Discarding truncated preview ({dur}s vs target {target_duration}s) at {tmp_mp3}"
        )
        try:
            os.remove(tmp_mp3)
        except Exception:
            pass
        return False
    os.replace(tmp_mp3, out_file)
    return True

_ytmusic_instance = None

def get_ytmusic():
    global _ytmusic_instance
    if _ytmusic_instance is None:
        try:
            import ytmusicapi
            _ytmusic_instance = ytmusicapi.YTMusic()
        except Exception as e:
            logger.warning(f"Failed to initialize YTMusic: {e}")
            return None
    return _ytmusic_instance

# Stop words ignored during word-overlap matching
STOP_WORDS = {"the", "a", "an", "of", "in", "and", "or", "ft", "feat", "to", "is", "song", "video", "by", "from"}

# Explicit remix/edit phrases requested by a user
USER_VARIANT_WORDS = {
    "remix", "re-mix", "mashup", "lofi", "lo-fi", "slowed", "reverb", "8d", "3d",
    "nightcore", "sped up", "speed up", "spedup", "cover", "live", "acoustic",
    "unplugged", "dj", "instrumental", "karaoke", "bootleg", "rework", "flip",
    "phonk", "reprise", "bass boosted"
}

# Buzzwords that indicate non-standard, altered, cover, or promotional variants
REMIX_INDICATORS = {
    "remix", "re-mix", "mix", "slowed", "reverb", "lofi", "lo-fi", "8d", "3d",
    "bass", "bass boosted", "mashup", "club", "dj", "cover", "acoustic", "unplugged",
    "live", "concert", "reaction", "teaser", "trailer", "status", "ringtone",
    "short", "shorts", "instrumental", "karaoke", "speed up", "sped up", "spedup",
    "nightcore", "bootleg", "rework", "flip", "tribute", "phonk", "reprise",
    "type beat", "prod", "originally performed", "made famous", "in the style of",
    "female version", "male version", "vip mix"
}


def user_requested_variant(query: str) -> bool:
    """Return True only when the user's query explicitly asks for a remix/cover/lofi variant."""
    q_lower = (query or "").lower()
    return any(re.search(r"\b" + re.escape(w) + r"\b", q_lower) for w in USER_VARIANT_WORDS)


def has_unwanted_variant(candidate_text: str, query: str) -> bool:
    """Detect whether candidate metadata contains remix/cover/altered-version markers not present in query."""
    if not candidate_text or user_requested_variant(query):
        return False
    text_lower = html.unescape(candidate_text).lower()
    q_lower = (query or "").lower()
    for ind in REMIX_INDICATORS:
        if re.search(r"\b" + re.escape(ind) + r"\b", text_lower):
            # Allow words like 'club' or 'live' when the song title/query itself contains that word
            if not re.search(r"\b" + re.escape(ind) + r"\b", q_lower):
                return True
    return False


@dataclass
class Track:
    id: str
    title: str
    duration_str: str
    duration_sec: int
    requester: str
    thumbnail: str
    url: str
    query: str = ""
    is_autoplay: bool = False
    artist: str = ""
    album: str = ""

    def to_dict(self):
        return asdict(self)


def parse_duration_str(dur_str: str) -> int:
    """Convert mm:ss or hh:mm:ss string to total seconds."""
    parts = dur_str.strip().split(":")
    try:
        if len(parts) == 2:
            return int(parts[0]) * 60 + int(parts[1])
        elif len(parts) == 3:
            return int(parts[0]) * 3600 + int(parts[1]) * 60 + int(parts[2])
    except ValueError:
        pass
    return 180  # Default fallback 3 minutes


def parse_view_count(text: str) -> int:
    """Parse view count text (e.g. '378,226,830 views', '50M views', '2.8K views') into an integer."""
    if not text:
        return 0
    t = text.lower().replace(",", "").replace("views", "").strip()
    try:
        if "b" in t:
            return int(float(t.replace("b", "").strip()) * 1_000_000_000)
        elif "m" in t:
            return int(float(t.replace("m", "").strip()) * 1_000_000)
        elif "k" in t:
            return int(float(t.replace("k", "").strip()) * 1_000)
        digits = re.sub(r"[^\d]", "", t)
        return int(digits) if digits else 0
    except Exception:
        return 0


def score_youtube_candidate(c: dict, query: str) -> float:
    """Calculate composite canonical score for a candidate video. Higher score = more authentic/accepted."""
    q_lower = query.lower().strip()
    user_wants_remix = user_requested_variant(query)
    
    q_words = set(re.findall(r"\w+", q_lower)) - STOP_WORDS
    if not q_words:
        q_words = set(re.findall(r"\w+", q_lower))

    title = (c.get("title") or "").lower()
    channel = (c.get("channel") or "").lower()
    views = c.get("view_count") or 0
    dur = c.get("duration") or 0

    # 1. Hard filter on extreme durations for standard tracks
    if dur > 0 and (dur < 45 or dur > 750):
        return -999.0

    score = 0.0

    # 2. Query word overlap (0 to 100 points)
    t_words = set(re.findall(r"\w+", title))
    c_words = set(re.findall(r"\w+", channel))
    all_words = t_words.union(c_words)
    matched = q_words.intersection(all_words)
    overlap = len(matched) / max(1, len(q_words))

    # Must match at least 50% of query words (or 100% if single word query)
    if len(q_words) >= 2 and overlap < 0.5:
        return -999.0
    if len(q_words) == 1 and overlap < 1.0:
        return -999.0

    score += overlap * 100.0

    # 3. Channel Credibility (+40 for official labels or verified topic/vevo channels)
    is_official_channel = (
        any(lbl in channel for lbl in OFFICIAL_CHANNELS)
        or "topic" in channel
        or "vevo" in channel
    )
    if is_official_channel:
        score += 40.0

    # 4. Title Quality Markers (+25 for official video/audio, +15 for lyric/full song)
    if any(qm in title for qm in ["official video", "official music video", "official audio"]):
        score += 25.0
    elif any(qm in title for qm in ["lyric", "lyrical", "full song", "original"]):
        score += 15.0

    # 5. Popularity / View Count Bonus (Logarithmic scale)
    if views > 0:
        score += math.log10(views) * 10.0

    # 6. Remix / Unwanted Variant Penalty (-200 points in title or channel)
    if not user_wants_remix and (has_unwanted_variant(title, query) or has_unwanted_variant(channel, query)):
        score -= 200.0

    return score


def _build_direct_url_track(query: str, video_id: str, requester: str = "Anonymous") -> Track:
    """Resolve a direct YouTube URL or 11-char video ID into a Track."""
    search_url = f"https://www.youtube.com/watch?v={video_id}"
    try:
        import yt_dlp
        opts = {"quiet": True, "extract_flat": True}
        with yt_dlp.YoutubeDL(opts) as ydl:
            info = ydl.extract_info(search_url, download=False)
            t_title = info.get("title") or query
            dur_sec = int(info.get("duration") or 210)
            m, s = divmod(dur_sec, 60)
            return Track(
                id=video_id,
                title=t_title,
                duration_str=f"{m}:{s:02d}",
                duration_sec=dur_sec,
                requester=requester,
                thumbnail=f"https://img.youtube.com/vi/{video_id}/hqdefault.jpg",
                url=search_url,
                query=query,
                artist=info.get("artist") or info.get("uploader") or "",
                album=info.get("album") or "",
            )
    except Exception:
        return Track(
            id=video_id,
            title=query,
            duration_str="3:30",
            duration_sec=210,
            requester=requester,
            thumbnail=f"https://img.youtube.com/vi/{video_id}/hqdefault.jpg",
            url=search_url,
            query=query,
        )


def _search_youtube_ranked(query: str, requester: str = "Anonymous") -> list[tuple[float, dict]]:
    """Return scored canonical candidates from YouTube search."""
    candidates = []

    # Strategy A: Use yt-dlp flat search (fast, structured, includes view counts and channels)
    try:
        import yt_dlp
        ydl_search_opts = {
            "quiet": True,
            "no_warnings": True,
            "extract_flat": True,
            "socket_timeout": 6,
        }
        with yt_dlp.YoutubeDL(ydl_search_opts) as ydl:
            res = ydl.extract_info(f"ytsearch10:{query}", download=False)
            entries = res.get("entries") or []
            for e in entries:
                if e and e.get("id"):
                    candidates.append({
                        "id": e.get("id"),
                        "title": e.get("title") or "",
                        "channel": e.get("channel") or e.get("uploader") or "",
                        "view_count": e.get("view_count") or 0,
                        "duration": e.get("duration") or 0,
                        "url": e.get("url") or f"https://www.youtube.com/watch?v={e.get('id')}",
                    })
    except Exception as e:
        logger.debug(f"yt-dlp search error: {e}")

    # Strategy B: Scrape web search results as resilient fallback if yt-dlp yielded few results
    if len(candidates) < 3:
        try:
            query_encoded = urllib.parse.quote_plus(query)
            search_url = f"https://www.youtube.com/results?search_query={query_encoded}"
            req = urllib.request.Request(
                search_url,
                headers={
                    "User-Agent": (
                        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                        "AppleWebKit/537.36 (KHTML, like Gecko) "
                        "Chrome/120.0.0.0 Safari/537.36"
                    )
                },
            )
            with urllib.request.urlopen(req, timeout=6) as response:
                page_html = response.read().decode("utf-8", errors="ignore")
            match = re.search(r"var ytInitialData = ({.*?});</script>", page_html)
            if match:
                data = json.loads(match.group(1))
                contents = data["contents"]["twoColumnSearchResultsRenderer"]["primaryContents"]["sectionListRenderer"]["contents"]
                for section in contents:
                    if "itemSectionRenderer" in section:
                        for item in section["itemSectionRenderer"]["contents"]:
                            if "videoRenderer" in item:
                                vr = item["videoRenderer"]
                                v_id = vr.get("videoId")
                                if not v_id:
                                    continue
                                v_title = vr.get("title", {}).get("runs", [{}])[0].get("text", "")
                                v_channel = vr.get("ownerText", {}).get("runs", [{}])[0].get("text", "")
                                v_views_text = vr.get("viewCountText", {}).get("simpleText", "")
                                v_views = parse_view_count(v_views_text)
                                v_dur_text = vr.get("lengthText", {}).get("simpleText", "3:00")
                                v_dur = parse_duration_str(v_dur_text)
                                candidates.append({
                                    "id": v_id,
                                    "title": v_title,
                                    "channel": v_channel,
                                    "view_count": v_views,
                                    "duration": v_dur,
                                    "url": f"https://www.youtube.com/watch?v={v_id}",
                                })
        except Exception as html_err:
            logger.debug(f"HTML search parsing error: {html_err}")

    if not candidates:
        return []

    scored_candidates = []
    for c in candidates:
        sc = score_youtube_candidate(c, query)
        scored_candidates.append((sc, c))
    scored_candidates.sort(key=lambda x: x[0], reverse=True)
    return scored_candidates


def search_youtube_sync(query: str, requester: str = "Anonymous") -> Track | None:
    """Search YouTube for the widely accepted, canonical version of a track using multi-candidate ranking."""
    query = query.strip()
    if not query:
        return None

    url_match = re.search(r"(?:v=|\/|youtu\.be\/)([0-9A-Za-z_-]{11})", query)
    if url_match:
        return _build_direct_url_track(query, url_match.group(1), requester)

    scored_candidates = _search_youtube_ranked(query, requester)
    if not scored_candidates:
        logger.warning(f"No YouTube candidates found for query: '{query}'")
        return None

    best_score, best_candidate = scored_candidates[0]
    v_id = best_candidate["id"]
    dur_sec = int(best_candidate.get("duration") or 210)
    m, s = divmod(dur_sec, 60)
    dur_str = f"{m}:{s:02d}"

    logger.info(
        f"Canonical track resolved for '{query}': '{best_candidate['title']}' "
        f"[Score: {best_score:.1f}, Channel: {best_candidate.get('channel')}, Views: {best_candidate.get('view_count', 0):,}]"
    )

    return Track(
        id=v_id,
        title=best_candidate["title"],
        duration_str=dur_str,
        duration_sec=dur_sec,
        requester=requester,
        thumbnail=f"https://img.youtube.com/vi/{v_id}/hqdefault.jpg",
        url=f"https://www.youtube.com/watch?v={v_id}",
        query=query,
        artist=best_candidate.get("channel", ""),
    )


def search_track_candidates_sync(query: str, limit: int = 5, requester: str = "Anonymous") -> list[Track]:
    """Return up to `limit` ranked OG studio Track candidates for Search Preview Cards."""
    query = (query or "").strip()
    if not query:
        return []

    limit = max(1, min(10, int(limit or 5)))

    url_match = re.search(r"(?:v=|\/|youtu\.be\/)([0-9A-Za-z_-]{11})", query)
    if url_match:
        return [_build_direct_url_track(query, url_match.group(1), requester)]

    user_wants_remix = user_requested_variant(query)
    results: list[Track] = []
    seen_ids: set[str] = set()
    seen_pairs: set[tuple[str, str]] = set()

    yt = get_ytmusic()
    if yt:
        try:
            q_clean = clean_search_query(query).lower()
            q_words = set(re.findall(r"\w+", q_clean)) - STOP_WORDS
            if not q_words:
                q_words = set(re.findall(r"\w+", query.lower()))

            def _score_ytm_results(results_list: list) -> list:
                scored = []
                for rank, s in enumerate(results_list or []):
                    v_id = s.get("videoId")
                    if not v_id:
                        continue
                    title = (s.get("title") or "").strip()
                    artists_list = [a.get("name") for a in s.get("artists", []) if a.get("name")]
                    artist_str = ", ".join(artists_list)
                    album_str = (s.get("album") or {}).get("name") if isinstance(s.get("album"), dict) else ""
                    dur_sec = s.get("duration_seconds")
                    dur_str = s.get("duration") or "3:30"
                    if not dur_sec:
                        dur_sec = parse_duration_str(dur_str)
                    dur_sec = int(dur_sec or 0)

                    if dur_sec > 0 and (dur_sec < 45 or dur_sec > 750):
                        continue

                    combined_meta = f"{title} {artist_str} {album_str}"
                    if has_unwanted_variant(combined_meta, query) and not user_wants_remix:
                        continue

                    meta_words = set(re.findall(r"\w+", f"{title} {artist_str}".lower()))
                    matched = q_words.intersection(meta_words)
                    overlap = len(matched) / max(1, len(q_words))

                    if len(q_words) >= 2 and overlap < 0.5:
                        continue
                    if len(q_words) == 1 and overlap < 1.0:
                        continue

                    score = overlap * 100.0
                    clean_t = clean_search_query(title).lower()
                    if clean_t == q_clean or (len(q_clean) >= 3 and clean_t.startswith(q_clean)):
                        score += 35.0
                    result_type = (s.get("resultType") or "").lower()
                    if result_type == "song":
                        score += 40.0
                    if 90 <= dur_sec <= 420:
                        score += 10.0
                    score += max(0.0, 12.0 - rank) * 1.5

                    thumb_url = f"https://img.youtube.com/vi/{v_id}/hqdefault.jpg"
                    thumbs = s.get("thumbnails", [])
                    if thumbs:
                        thumb_url = thumbs[-1].get("url") or thumb_url

                    scored.append((score, {
                        "id": v_id,
                        "title": title,
                        "artist": artist_str,
                        "album": album_str or "",
                        "duration_str": dur_str,
                        "duration_sec": dur_sec,
                        "thumbnail": thumb_url,
                        "url": f"https://music.youtube.com/watch?v={v_id}",
                    }))
                scored.sort(key=lambda x: x[0], reverse=True)
                return scored

            candidates = _score_ytm_results(yt.search(query, filter="songs"))
            if len(candidates) < limit:
                extra = _score_ytm_results(yt.search(query))
                candidates.extend(extra)
                candidates.sort(key=lambda x: x[0], reverse=True)

            for sc, item in candidates:
                vid = item["id"]
                pair = (clean_search_query(item["title"]).lower(), (item["artist"] or "").lower())
                if vid in seen_ids or pair in seen_pairs:
                    continue
                seen_ids.add(vid)
                seen_pairs.add(pair)
                primary_artist = (item["artist"] or "").split(",")[0].strip()
                canonical_q = f"{item['title']} {primary_artist}".strip() if primary_artist else item["title"]
                results.append(Track(
                    id=vid,
                    title=item["title"],
                    duration_str=item["duration_str"],
                    duration_sec=item["duration_sec"],
                    requester=requester,
                    thumbnail=item["thumbnail"],
                    url=item["url"],
                    query=canonical_q,
                    artist=item["artist"],
                    album=item["album"],
                ))
                if len(results) >= limit:
                    return results
            # Skip full yt-dlp web scrape whenever YTMusic already gave good results
            if len(results) >= min(3, limit):
                return results
        except Exception as e:
            logger.warning(f"YTMusic candidate search failed for '{query}': {e}")

    # Fill remaining slots from ranked YouTube search only when YTMusic returned < 3 hits
    if len(results) < min(3, limit):
        yt_candidates = _search_youtube_ranked(query, requester)
        for sc, c in yt_candidates:
            if sc <= -990.0 and results:
                continue
            vid = c["id"]
            if vid in seen_ids:
                continue
            seen_ids.add(vid)
            dur_sec = int(c.get("duration") or 210)
            m, s = divmod(dur_sec, 60)
            clean_t = clean_search_query(c["title"])
            results.append(Track(
                id=vid,
                title=clean_t,
                duration_str=f"{m}:{s:02d}",
                duration_sec=dur_sec,
                requester=requester,
                thumbnail=f"https://img.youtube.com/vi/{vid}/hqdefault.jpg",
                url=c["url"],
                query=f"{clean_t} {c.get('channel', '')}".strip(),
                artist=c.get("channel", ""),
                album="",
            ))
            if len(results) >= limit:
                break

    return results


def search_ytmusic_sync(query: str, requester: str = "Anonymous") -> Track | None:
    """Search YouTube Music for canonical studio track, filtering out unwanted remixes and covers."""
    matches = search_track_candidates_sync(query, limit=1, requester=requester)
    return matches[0] if matches else None


def search_track_sync(query: str, requester: str = "Anonymous") -> Track | None:
    """Unified search: prefers ytmusicapi for 100% canonical studio tracks, falls back to YouTube."""
    return search_ytmusic_sync(query, requester)


def clean_search_query(title: str) -> str:
    """Clean video title to produce a high-accuracy search term for audio sources."""
    # Remove bracketed text like [Official Video], (Audio), (Lyrics), (Remix) etc.
    s = re.sub(r"\[.*?\]|\(.*?\)", "", title)
    # Remove common video buzzwords and record label tags
    s = re.sub(
        r"(?i)\b(official\s+video|official\s+audio|music\s+video|lyric\s+video|lyrical\s+video|lyrics|full\s+song|full\s+video|visualizer|audio|hd|4k|svf|t-series|tseries|zee\s+music\s+company|sony\s+music|vevo)\b",
        "",
        s,
    )
    # If title has multiple pipe-delimited segments, the first segment is usually the primary song title
    if "|" in s:
        parts = [p.strip() for p in s.split("|") if p.strip()]
        if parts:
            s = parts[0]
    # Collapse whitespace
    s = re.sub(r"\s+", " ", s).strip()
    return s or title


def rank_soundcloud_candidates(entries: list, search_term: str, target_dur: int = 0, artist: str = "") -> list:
    """Filter and rank SoundCloud search candidates, strictly rejecting remixes/covers/DJ uploads unless requested."""
    raw_q_words = re.findall(r"\w+", search_term.lower())
    q_words = [w for w in raw_q_words if w not in STOP_WORDS] or raw_q_words
    q_set = set(q_words)

    artist_tokens = {
        w for w in re.findall(r"\w+", (artist or "").lower())
        if len(w) >= 3 and w not in STOP_WORDS
    }

    user_wants_remix = user_requested_variant(search_term)

    valid = []
    fallback = []
    for rank, e in enumerate(entries):
        if not e:
            continue
        title = e.get("title") or ""
        uploader = e.get("uploader") or e.get("channel") or ""
        dur = e.get("duration") or 0
        formats = e.get("formats") or []

        # Filter out 30s previews
        if dur > 0 and dur < 45:
            continue
        if formats and all("preview" in str(f.get("format_id", "")).lower() for f in formats):
            continue
        # Filter out loops / long mixes
        if target_dur > 0 and target_dur < 450 and dur > 900:
            continue
        if not user_wants_remix and target_dur > 0 and dur > 0 and abs(dur - target_dur) > 45:
            continue

        is_unwanted = (not user_wants_remix) and (
            has_unwanted_variant(title, search_term) or has_unwanted_variant(uploader, search_term)
        )

        meta_words = set(re.findall(r"\w+", f"{title} {uploader}".lower()))
        matched = q_set.intersection(meta_words)
        overlap = len(matched) / max(1, len(q_set))

        if len(q_set) > 1 and overlap < 0.6:
            continue
        if len(q_set) == 1 and overlap < 1.0:
            continue

        artist_hit = 0 if (not artist_tokens or artist_tokens.intersection(meta_words)) else 1
        dur_diff = abs(dur - target_dur) if target_dur > 0 else 0
        score = (artist_hit, -round(overlap, 2), dur_diff > 30, dur_diff, rank)

        if not is_unwanted:
            valid.append((score, e))
        else:
            fallback.append((score, e))

    if valid:
        valid.sort(key=lambda x: x[0])
        return [x[1] for x in valid]
    if fallback and user_wants_remix:
        fallback.sort(key=lambda x: x[0])
        return [x[1] for x in fallback]
    return []


def search_jiosaavn_sync(title: str, artist: str = "", query: str = "", target_duration: int = 0) -> str | None:
    """Search JioSaavn for official licensed studio tracks with strict title, artist, and anti-remix scoring."""
    try:
        clean_title = clean_search_query(title)
        primary_artist = artist.split(",")[0].strip() if artist else ""

        queries_to_try = []
        if primary_artist and primary_artist.lower() not in clean_title.lower():
            queries_to_try.append(f"{clean_title} {primary_artist}")
        if clean_title:
            queries_to_try.append(clean_title)
        if query and query not in queries_to_try:
            queries_to_try.append(query)

        variant_ctx = query or title
        user_wants_remix = user_requested_variant(variant_ctx)

        title_words = set(re.findall(r"\w+", clean_title.lower())) - STOP_WORDS
        if not title_words:
            title_words = set(re.findall(r"\w+", clean_title.lower()))

        artist_tokens = {
            w for w in re.findall(r"\w+", (artist or "").lower())
            if len(w) >= 3 and w not in STOP_WORDS
        }

        headers = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"}

        for sq in queries_to_try:
            encoded_query = urllib.parse.quote_plus(sq)
            best_song_url = None
            best_score = -999.0

            # 1. Primary: search.getResults gives full artist, album, duration, and play_count metadata
            try:
                search_url = (
                    f"https://www.jiosaavn.com/api.php?__call=search.getResults"
                    f"&_format=json&_marker=0&cc=in&includeMetaTags=1&n=8&q={encoded_query}"
                )
                req = urllib.request.Request(search_url, headers=headers)
                with urllib.request.urlopen(req, timeout=5) as res:
                    data = json.loads(res.read().decode("utf-8", errors="ignore"))
                for item in (data.get("results") or []):
                    song_url = item.get("perma_url") or item.get("url")
                    if not song_url or "jiosaavn.com/song/" not in song_url:
                        continue
                    s_title = html.unescape(item.get("song") or item.get("title") or "").strip()
                    s_artists = html.unescape(
                        ", ".join(filter(None, [item.get("primary_artists"), item.get("singers")]))
                    ).strip()
                    s_album = html.unescape(item.get("album") or "").strip()
                    raw_dur = str(item.get("duration") or "")
                    s_dur = int(raw_dur) if raw_dur.isdigit() else 0
                    raw_plays = str(item.get("play_count") or "")
                    play_count = int(raw_plays) if raw_plays.isdigit() else 0

                    if s_dur > 0 and (s_dur < 45 or s_dur > 750):
                        continue

                    if not user_wants_remix and has_unwanted_variant(f"{s_title} {s_artists} {s_album}", variant_ctx):
                        continue

                    s_title_clean = clean_search_query(s_title).lower()
                    s_title_words = set(re.findall(r"\w+", s_title_clean))
                    t_overlap = len(title_words.intersection(s_title_words)) / max(1, len(title_words))
                    if len(title_words) >= 2 and t_overlap < 0.5:
                        continue
                    if len(title_words) == 1 and t_overlap < 1.0:
                        continue

                    artist_score = 0.0
                    if artist_tokens:
                        sa_words = set(re.findall(r"\w+", f"{s_artists} {s_title}".lower()))
                        if artist_tokens.intersection(sa_words):
                            artist_score = 60.0
                        else:
                            # Reject third-party covers / wrong-artist versions
                            continue

                    dur_penalty = 0.0
                    if target_duration > 0 and s_dur > 0 and abs(s_dur - target_duration) > 90:
                        dur_penalty = -40.0

                    score = t_overlap * 100.0 + artist_score + math.log10(max(1, play_count)) * 10.0 + dur_penalty
                    if s_title_clean == clean_title.lower():
                        score += 25.0
                    if user_wants_remix:
                        for uw in USER_VARIANT_WORDS:
                            if re.search(r"\b" + re.escape(uw) + r"\b", variant_ctx.lower()) and re.search(r"\b" + re.escape(uw) + r"\b", f"{s_title} {s_album}".lower()):
                                score += 90.0
                                break

                    if score > best_score:
                        best_score = score
                        best_song_url = song_url

                if best_song_url and best_score >= 50.0:
                    return best_song_url
            except Exception as saavn_search_err:
                logger.warning(f"JioSaavn search.getResults error for '{sq}': {saavn_search_err}")

            # 2. Secondary: autocomplete.get (strictly validated; never return unvalidated top hit)
            try:
                ac_url = (
                    f"https://www.jiosaavn.com/api.php?__call=autocomplete.get"
                    f"&_format=json&_marker=0&cc=in&includeMetaTags=1&query={encoded_query}"
                )
                req = urllib.request.Request(ac_url, headers=headers)
                with urllib.request.urlopen(req, timeout=5) as res:
                    data = json.loads(res.read().decode("utf-8", errors="ignore"))
                songs = data.get("songs", {}).get("data", [])
                best_ctr = -1
                for song in songs:
                    song_url = song.get("url")
                    if not song_url or "jiosaavn.com/song/" not in song_url:
                        continue
                    s_title = html.unescape(song.get("title") or "").strip()
                    s_more = song.get("more_info") or {}
                    s_singers = html.unescape(
                        (s_more.get("singers") or "") + " " + (s_more.get("primary_artists") or "")
                        if isinstance(s_more, dict) else ""
                    ).strip()
                    if not user_wants_remix and has_unwanted_variant(f"{s_title} {s_singers}", variant_ctx):
                        continue
                    if artist_tokens:
                        sa_words = set(re.findall(r"\w+", f"{s_singers} {s_title}".lower()))
                        if not artist_tokens.intersection(sa_words):
                            continue
                    s_words = set(re.findall(r"\w+", clean_search_query(s_title).lower()))
                    t_overlap = len(title_words.intersection(s_words)) / max(1, len(title_words))
                    if (len(title_words) >= 2 and t_overlap < 0.5) or (len(title_words) == 1 and t_overlap < 1.0):
                        continue
                    ctr = song.get("ctr") or 0
                    if ctr > best_ctr:
                        best_ctr = ctr
                        best_song_url = song_url
                if best_song_url:
                    return best_song_url
            except Exception as saavn_ac_err:
                logger.warning(f"JioSaavn autocomplete error for '{sq}': {saavn_ac_err}")
                continue

    except Exception as e:
        logger.debug(f"JioSaavn search lookup error: {e}")
    return None


def resolve_audio_stream_source_sync(track: Track) -> str | None:
    """Resolve high-quality audio stream source in <1s (Local Cache -> JioSaavn CDN -> YouTube -> SoundCloud)."""
    # 1. Local disk cache check (0.00s latency)
    cache_file = os.path.join("cache", f"{track.id}.mp3")
    if os.path.exists(cache_file) and os.path.getsize(cache_file) > 10000:
        logger.info(f"Using local cached audio for '{track.title}' ({cache_file})")
        return os.path.abspath(cache_file)

    import yt_dlp

    # If the user requested an explicit YouTube URL, prioritize YouTube stream extraction
    is_direct_yt = bool(re.search(r"https?://|(?:v=|\/|youtu\.be\/)[0-9A-Za-z_-]{11}", track.query))
    if is_direct_yt:
        try:
            target_url = track.url or f"https://www.youtube.com/watch?v={track.id}"
            with yt_dlp.YoutubeDL({
                "format": "bestaudio/best",
                "quiet": True,
                "no_warnings": True,
                "socket_timeout": 5,
            }) as ydl:
                info = ydl.extract_info(target_url, download=False)
                stream_url = info.get("url")
                if not stream_url and "formats" in info:
                    for f in info["formats"]:
                        if f.get("acodec") != "none" and f.get("url"):
                            stream_url = f.get("url")
                            break
                if stream_url:
                    logger.info(f"Resolved direct YouTube stream URL for '{track.title}'")
                    return stream_url
        except Exception as e:
            logger.debug(f"Direct YouTube stream extraction failed: {e}")

    # 2. Tier 1: JioSaavn Official Licensed Studio Audio Stream URL
    # Highly resilient, 320kbps CD/studio quality, never blocked by datacenter IPs on Render
    try:
        saavn_url = search_jiosaavn_sync(track.title, track.artist, track.query, track.duration_sec)
        if saavn_url:
            with yt_dlp.YoutubeDL({"quiet": True, "no_warnings": True, "socket_timeout": 5}) as ydl:
                info = ydl.extract_info(saavn_url, download=False)
                stream_url = info.get("url")
                if stream_url:
                    logger.info(f"Resolved JioSaavn studio stream URL for '{track.title}' ({saavn_url})")
                    return stream_url
    except Exception as saavn_err:
        logger.debug(f"JioSaavn stream extraction failed for '{track.title}': {saavn_err}")

    # 3. Tier 2: YouTube Music / YouTube Stream URL
    try:
        target_url = track.url or f"https://music.youtube.com/watch?v={track.id}"
        with yt_dlp.YoutubeDL({
            "format": "bestaudio/best",
            "quiet": True,
            "no_warnings": True,
            "socket_timeout": 5,
        }) as ydl:
            info = ydl.extract_info(target_url, download=False)
            stream_url = info.get("url")
            if not stream_url and "formats" in info:
                for f in info["formats"]:
                    if f.get("acodec") != "none" and f.get("url"):
                        stream_url = f.get("url")
                        break
            if stream_url:
                logger.info(f"Resolved YouTube Music stream URL for '{track.title}'")
                return stream_url
    except Exception as yt_err:
        logger.debug(f"YouTube stream extraction failed for '{track.title}': {yt_err}")

    # 4. Tier 3: SoundCloud Fallback Stream URL (strictly anti-remix filtered)
    try:
        search_term = f"{clean_search_query(track.title)} {track.artist}".strip() or track.title
        with yt_dlp.YoutubeDL({"quiet": True, "no_warnings": True, "socket_timeout": 5}) as ydl:
            info = ydl.extract_info(f"scsearch8:{search_term}", download=False)
            raw_entries = info.get("entries") or []
            ranked = rank_soundcloud_candidates(raw_entries, search_term, track.duration_sec, track.artist)
            for candidate in ranked:
                target_url = candidate.get("webpage_url") or candidate.get("url")
                if not target_url:
                    continue
                sub_info = ydl.extract_info(target_url, download=False)
                stream_url = sub_info.get("url")
                if stream_url:
                    logger.info(f"Resolved SoundCloud fallback stream URL for '{track.title}' ({candidate.get('title')})")
                    return stream_url
    except Exception as sc_err:
        logger.debug(f"SoundCloud fallback stream extraction failed for '{track.title}': {sc_err}")

    logger.error(f"Failed to resolve playable audio stream source for '{track.title}' ({track.id})")
    return None


def _mp3_postprocessor_opts() -> dict:
    """Shared yt-dlp ffmpeg options: 128k CBR MP3 with full Xing/Info header for accurate AVProVideo duration."""
    return {
        "postprocessors": [{
            "key": "FFmpegExtractAudio",
            "preferredcodec": "mp3",
            "preferredquality": "128",
        }],
        "postprocessor_args": {
            "extractaudio": [
                "-b:a", "128k",
                "-write_xing", "1",
            ]
        },
    }


def download_track_audio_sync(
    title: str, video_id: str, query: str = "", target_duration: int = 0, artist: str = ""
) -> str | None:
    """Download audio locally using multi-tier resilient strategy (JioSaavn official -> YouTube -> SoundCloud fallback)."""
    import yt_dlp
    import imageio_ffmpeg

    cache_dir = "cache"
    os.makedirs(cache_dir, exist_ok=True)
    out_file = os.path.join(cache_dir, f"{video_id}.mp3")

    with _get_download_lock(video_id):
        if os.path.exists(out_file) and os.path.getsize(out_file) > 10000:
            return out_file

        ffmpeg_exe = imageio_ffmpeg.get_ffmpeg_exe()
        pp_opts = _mp3_postprocessor_opts()
        is_url = bool(re.search(r"https?://|(?:v=|\/|youtu\.be\/)[0-9A-Za-z_-]{11}", query))
        clean_title = clean_search_query(title)
        primary_artist = artist.split(",")[0].strip() if artist else ""
        if is_url:
            search_term = clean_title
        elif clean_title and primary_artist and primary_artist.lower() not in clean_title.lower():
            search_term = f"{clean_title} {primary_artist}".strip()
        else:
            search_term = clean_title or query.strip()

        def _try_ytdlp_download(url: str, extra_opts: dict | None = None) -> bool:
            tmp_prefix = os.path.join(cache_dir, f".tmp_{video_id}_{uuid.uuid4().hex[:8]}")
            tmp_mp3 = f"{tmp_prefix}.mp3"
            opts = {
                "format": "bestaudio/best",
                "outtmpl": f"{tmp_prefix}.%(ext)s",
                "quiet": True,
                "no_warnings": True,
                "ignoreerrors": True,
                "retries": 2,
                "socket_timeout": 8,
                "ffmpeg_location": ffmpeg_exe,
                **pp_opts,
            }
            if extra_opts:
                opts.update(extra_opts)
            try:
                with yt_dlp.YoutubeDL(opts) as ydl:
                    ydl.download([url])
                return _publish_temp_mp3(tmp_mp3, out_file, ffmpeg_exe, target_duration)
            finally:
                _cleanup_temp_prefix(tmp_prefix)

        # Strategy: If not a direct YouTube link, try JioSaavn FIRST (fastest, unblocked, official studio audio)
        if not is_url:
            saavn_url = search_jiosaavn_sync(title, artist, query, target_duration)
            if not saavn_url and query:
                saavn_url = search_jiosaavn_sync(query, artist, query, target_duration)

            if saavn_url:
                logger.info(f"Attempting official JioSaavn download for '{title}' ({saavn_url})...")
                try:
                    if _try_ytdlp_download(saavn_url):
                        logger.info(f"Successfully downloaded official licensed audio from JioSaavn for '{title}' ({video_id})")
                        return out_file
                except Exception as saavn_err:
                    logger.warning(f"JioSaavn download failed for '{title}': {saavn_err}")

        # Fallback / Direct YouTube Link: Try YouTube (only when video_id is a valid 11-char YT ID)
        if re.fullmatch(r"[0-9A-Za-z_-]{11}", video_id or ""):
            try:
                if _try_ytdlp_download(
                    f"https://www.youtube.com/watch?v={video_id}",
                    {
                        "format": "18/140/251/bestaudio/best",
                        "ignoreerrors": False,
                        "retries": 1,
                        "extractor_retries": 1,
                        "socket_timeout": 6,
                        "js_runtimes": {"node": {}},
                        "extractor_args": {
                            "youtube": {
                                "player_client": ["android_vr", "tv_simply", "ios", "android", "web"]
                            }
                        },
                    },
                ):
                    logger.info(f"Downloaded audio from YouTube for '{title}' ({video_id})")
                    return out_file
            except Exception as e:
                logger.warning(f"YouTube download failed for '{title}': {e}")

        # If it was a direct URL and YouTube failed, now try JioSaavn fallback
        if is_url:
            saavn_url = search_jiosaavn_sync(title, artist, query, target_duration)
            if saavn_url:
                logger.info(f"Attempting JioSaavn download fallback for '{title}'...")
                try:
                    if _try_ytdlp_download(saavn_url):
                        return out_file
                except Exception:
                    pass

        # Tier 3: Resilient SoundCloud search fallback (for indie tracks not on official services)
        logger.info(f"Attempting resilient SoundCloud search fallback for '{search_term}'...")
        try:
            ydl_opts_sc = {
                "format": "bestaudio/best",
                "quiet": True,
                "no_warnings": True,
                "ignoreerrors": True,
                "retries": 2,
                "socket_timeout": 8,
            }
            with yt_dlp.YoutubeDL(ydl_opts_sc) as ydl:
                info = ydl.extract_info(f"scsearch8:{search_term}", download=False)
                raw_entries = info.get("entries") or []
                candidates = rank_soundcloud_candidates(raw_entries, search_term, target_duration, artist)
                for e in candidates:
                    target_url = e.get("webpage_url") or e.get("url")
                    if not target_url:
                        continue
                    dur = e.get("duration") or 0
                    try:
                        logger.info(f"Trying SoundCloud candidate: '{e.get('title')}' ({dur:.0f}s)")
                        if _try_ytdlp_download(target_url):
                            logger.info(f"Successfully downloaded audio from SoundCloud for '{search_term}' ({video_id})")
                            return out_file
                    except Exception as candidate_err:
                        logger.debug(f"Candidate '{e.get('title')}' failed: {candidate_err}. Trying next candidate...")

        except Exception as e:
            logger.warning(f"SoundCloud fallback search failed for '{search_term}': {e}")

    logger.error(f"Failed to download audio for '{title}' ({video_id}) across all available sources.")
    return None


DEFAULT_AUTOPLAY_PLAYLIST = [
    "Arijit Singh Kesariya",
    "Ed Sheeran Shape of You",
    "The Weeknd Starboy",
    "Arijit Singh Apna Bana Le",
    "Alan Walker Faded",
    "Arijit Singh Tum Hi Ho",
    "Dua Lipa Levitating",
    "Sanam Re Arijit Singh",
    "The Weeknd Blinding Lights",
    "Raataan Lambiyan Jubin Nautiyal",
    "Coldplay Hymn for the Weekend",
    "Pritam Shayad Arijit Singh",
    "Post Malone Circles",
    "Mon Bojhe Naa Arijit Singh",
    "Imagine Dragons Believer",
    "Kabira Yeh Jawaani Hai Deewani",
    "Charlie Puth Attention",
    "Channa Mereya Arijit Singh",
    "OneRepublic Counting Stars",
    "Gehra Hua Arijit Singh",
]


class MusicManager:
    """Manages the room music queue for the 24/7 custom live radio."""

    def __init__(self):
        self.queue: list[Track] = []
        self.current: Track | None = None
        self.started_at: float = 0.0
        self.bot = None

        self.autoplay_enabled: bool = config.AUTOPLAY_ENABLED
        self.autoplay_instant_takeover: bool = config.AUTOPLAY_INSTANT_TAKEOVER
        self.autoplay_index: int = 0
        self.autoplay_cache_queue: list[Track] = []

        self._new_track_event = asyncio.Event()
        self._queue_updated_event = asyncio.Event()
        self._download_tasks: dict[str, asyncio.Task] = {}
        self._prefetch_task: asyncio.Task | None = None

    def start(self, bot_instance=None):
        """Start the 24/7 radio broadcast engine and top-3 prefetch worker."""
        if bot_instance:
            self.bot = bot_instance
        try:
            from broadcaster import broadcaster
            broadcaster.start(self.bot)
            logger.info("24/7 Live Radio engine started.")
        except Exception as e:
            logger.error(f"Failed to start audio broadcaster: {e}")

        if not self._prefetch_task or self._prefetch_task.done():
            self._prefetch_task = asyncio.create_task(self._prefetch_worker())
            logger.info("Top-3 queue background prefetcher started.")

    def is_track_cached(self, track: Track | None) -> bool:
        """Check if audio file for a track is already cached on disk."""
        if not track:
            return False
        f = os.path.join("cache", f"{track.id}.mp3")
        return os.path.exists(f) and os.path.getsize(f) > 10000

    def _clean_old_cache(self, keep_limit: int = 25):
        """Keep the cache directory clean by removing tracks that are no longer active or queued."""
        try:
            cache_dir = "cache"
            if not os.path.exists(cache_dir):
                return
            active_ids = set()
            if self.current:
                active_ids.add(f"{self.current.id}.mp3")
            for t in self.queue:
                active_ids.add(f"{t.id}.mp3")
            for t in self.autoplay_cache_queue:
                active_ids.add(f"{t.id}.mp3")

            files = []
            for f in os.listdir(cache_dir):
                if f.endswith(".mp3"):
                    p = os.path.join(cache_dir, f)
                    files.append((p, os.path.getmtime(p), f))

            if len(files) > keep_limit:
                files.sort(key=lambda x: x[1])  # oldest first
                for p, mtime, f in files:
                    if f not in active_ids:
                        try:
                            os.remove(p)
                            logger.info(f"Cleaned up old cached audio: {f}")
                        except Exception:
                            pass
                        if len([x for x in os.listdir(cache_dir) if x.endswith(".mp3")]) <= keep_limit:
                            break
        except Exception as e:
            logger.debug(f"Cache cleanup error: {e}")

    async def _prefetch_worker(self):
        """Continuously pre-downloads top 3 songs in queue (and upcoming autoplay track) to disk."""
        while True:
            try:
                # 1. Prefetch top 3 human-requested tracks in queue
                top_tracks = list(self.queue[:3])
                for t in top_tracks:
                    if self.is_track_cached(t):
                        continue
                    logger.info(f"Pre-buffering user queue track: '{t.title}' ({t.id})...")
                    await self.ensure_track_audio_file(t)
                    await asyncio.sleep(0.5)

                # 2. If user queue has 0-1 tracks and autoplay is enabled, pre-buffer upcoming autoplay song
                if len(self.queue) <= 1 and self.autoplay_enabled:
                    if not self.autoplay_cache_queue:
                        loop = asyncio.get_running_loop()
                        ap_query = DEFAULT_AUTOPLAY_PLAYLIST[self.autoplay_index % len(DEFAULT_AUTOPLAY_PLAYLIST)]
                        self.autoplay_index += 1
                        ap_track = await loop.run_in_executor(None, search_track_sync, ap_query, "RayDJ Radio")
                        if ap_track:
                            ap_track.is_autoplay = True
                            self.autoplay_cache_queue.append(ap_track)

                    for at in list(self.autoplay_cache_queue[:1]):
                        if not self.is_track_cached(at):
                            logger.info(f"Pre-buffering autoplay track: '{at.title}' ({at.id})...")
                            await self.ensure_track_audio_file(at)
                            await asyncio.sleep(0.5)

                self._clean_old_cache(keep_limit=25)

                try:
                    await asyncio.wait_for(self._queue_updated_event.wait(), timeout=5.0)
                    self._queue_updated_event.clear()
                except asyncio.TimeoutError:
                    pass
            except asyncio.CancelledError:
                break
            except Exception as e:
                logger.error(f"Error in queue prefetch worker: {e}")
                await asyncio.sleep(3.0)

    async def get_next_autoplay_track(self) -> Track | None:
        """Get or resolve next track from autoplay station rotation."""
        if self.autoplay_cache_queue:
            track = self.autoplay_cache_queue.pop(0)
            self._queue_updated_event.set()
            return track

        loop = asyncio.get_running_loop()
        query = DEFAULT_AUTOPLAY_PLAYLIST[self.autoplay_index % len(DEFAULT_AUTOPLAY_PLAYLIST)]
        self.autoplay_index += 1

        track = await loop.run_in_executor(None, search_track_sync, query, "RayDJ Radio")
        if track:
            track.is_autoplay = True
            return track
        return None

    async def pop_next_track(self) -> Track | None:
        """Pop next track to play: User queue always takes top priority."""
        # 1. User requests always take top priority
        if self.queue:
            track = self.queue.pop(0)
            self._queue_updated_event.set()
            return track

        # 2. If user queue is empty and autoplay is enabled, pick next autoplay track
        if self.autoplay_enabled:
            return await self.get_next_autoplay_track()

        return None

    async def resolve_audio_stream_source(self, track: Track | None) -> str | None:
        """Resolve audio stream URL or local path asynchronously in <1s."""
        if not track:
            return None
        return await asyncio.to_thread(resolve_audio_stream_source_sync, track)

    async def ensure_track_audio_file(self, track: Track | None) -> str | None:
        """Download or retrieve local cached MP3 audio file for a track (deduplicated)."""
        if not track:
            return None
        out_file = os.path.join("cache", f"{track.id}.mp3")
        if os.path.exists(out_file) and os.path.getsize(out_file) > 10000:
            return out_file

        if track.id in self._download_tasks:
            return await self._download_tasks[track.id]

        task = asyncio.create_task(
            asyncio.to_thread(
                download_track_audio_sync,
                track.title,
                track.id,
                track.query,
                track.duration_sec,
                track.artist,
            )
        )
        self._download_tasks[track.id] = task
        try:
            return await task
        finally:
            self._download_tasks.pop(track.id, None)

    async def search_and_queue(self, query: str, requester: str) -> tuple[bool, str, Track | None]:
        """Search music asynchronously and enqueue."""
        loop = asyncio.get_running_loop()
        track = await loop.run_in_executor(None, search_track_sync, query, requester)
        if not track:
            return False, f"Could not find any songs matching '{query}'.", None

        self.queue.append(track)
        self._new_track_event.set()
        self._queue_updated_event.set()

        # If an autoplay track is currently playing and instant takeover is enabled, interrupt immediately
        from broadcaster import broadcaster
        if self.current and self.current.is_autoplay and self.autoplay_instant_takeover:
            logger.info(f"User requested '{track.title}': taking over autoplay track immediately.")
            broadcaster.skip_current()
        elif self.current is None and len(self.queue) == 1:
            asyncio.create_task(self.resolve_audio_stream_source(track))

        pos = len(self.queue)
        if self.current is None and pos == 1:
            msg = f"🎶 Playing now: \"{track.title}\" [{track.duration_str}]"
        elif self.current and self.current.is_autoplay and self.autoplay_instant_takeover:
            msg = f"⚡ Priority request! Playing now: \"{track.title}\" [{track.duration_str}]"
        else:
            current_playing_text = f" (Playing: \"{self.current.title}\")" if self.current else ""
            msg = f"➕ Added to queue (#{pos}): \"{track.title}\" [{track.duration_str}]{current_playing_text}"
        return True, msg, track

    def skip(self) -> tuple[bool, str]:
        """Skip currently playing track immediately."""
        from broadcaster import broadcaster
        return broadcaster.skip_current()

    def get_state(self) -> dict:
        """Get synchronized player state for frontend."""
        position = 0.0
        if self.current and self.started_at > 0:
            position = max(0.0, time.time() - self.started_at)

        base_url = config.RENDER_EXTERNAL_URL or f"http://localhost:{config.PORT}"

        queue_items = []
        for t in self.queue:
            d = t.to_dict()
            d["is_cached"] = self.is_track_cached(t)
            queue_items.append(d)

        return {
            "is_playing": self.current is not None and self.started_at > 0,
            "is_loading": self.current is not None and self.started_at == 0,
            "is_autoplay": bool(self.current.is_autoplay) if self.current else False,
            "autoplay_enabled": self.autoplay_enabled,
            "position_sec": round(position, 2),
            "now_playing": self.current.to_dict() if self.current else None,
            "radio_stream_url": f"{base_url}/radio.mp3",
            "queue": queue_items,
            "queue_count": len(self.queue),
        }


# Global singleton music manager
music_manager = MusicManager()
