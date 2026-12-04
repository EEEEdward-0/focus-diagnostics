"""读取本地同步歌词，并在用户启用时查询在线来源。"""

import json
import re
import sqlite3
import sys
import unicodedata
from bisect import bisect_left, bisect_right
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path
from statistics import median
from threading import Thread
from urllib.error import HTTPError
from urllib.parse import urlencode
from urllib.request import Request, urlopen

from opencc import OpenCC

# 保持逐字歌词的字符下标不变，避免控制字符被字体画成方框。
LYRIC_CONTROL_SPACES = str.maketrans({code: " " for code in (*range(32), *range(127, 160))})
TIMESTAMP = re.compile(r"\[(\d+):(\d{2})(?:[.:](\d{1,3}))?\]")
DATA_ROOT = Path(sys.executable).resolve().parent if getattr(sys, "frozen", False) else Path(__file__).resolve().parents[1]
DIRECTORY = DATA_ROOT / "lyrics"
ONLINE_SETTING = DIRECTORY.parent / "lyrics-online.flag"
ANNOTATION_SETTING = DIRECTORY.parent / "lyrics-annotation.txt"
KANA = re.compile(r"[ぁ-ゖァ-ヺ]")
CJK = re.compile(r"[ぁ-ゖァ-ヺ一-龯]")
LYRIC_CACHE = DIRECTORY.parent / "lyrics-cache.sqlite3"
YRC_LINE = re.compile(r"^\[(\d+),\d+\](.*)$")
YRC_WORD = re.compile(r"\((\d+),(\d+),\d+\)(.*?)(?=\(\d+,\d+,\d+\)|$)")
VERSION = re.compile(
    r"\blive\b|现场|現場|演唱会|演唱會|\bremix\b|\bedit\b|\bacoustic\b|\binstrumental\b|"
    r"\bremaster(?:ed)?\b|粤语|粵語|国语|國語|\bcantonese\b|\bmandarin\b", re.IGNORECASE,
)
FEATURE_CREDIT = re.compile(r"\s*[([](?:feat\.?|featuring|ft\.?|with)\s+[^)\]]+[)\]]\s*$", re.IGNORECASE)
TITLE_SUBTITLE = re.compile(r"\s*\([^()]+\)\s*$")
RECORDING_VARIANTS = re.compile(
    r"\b(?:cover|demo|sped\s+up|slowed|karaoke|re.?record(?:ed|ing)|version|mix)\b|翻唱|伴奏|纯音乐|加速|降速",
    re.IGNORECASE,
)
ALBUM_SUFFIX = re.compile(r"\s+[-–—]\s+(?:single|ep)$", re.IGNORECASE)
VERSION_ALIASES = {
    "现场": "live", "現場": "live", "演唱会": "live", "演唱會": "live",
    "粤语": "cantonese", "粵語": "cantonese", "国语": "mandarin", "國語": "mandarin",
    "remastered": "remaster",
}
TITLE_ALIASES = {"无中生有": "Ex Nihilo", "无中生有exnihilo": "Ex Nihilo"}
ARTIST_ALIASES = {
    "当山みれい": "mirei",
    "宇多田光": "宇多田ヒカル",
    "utada": "宇多田ヒカル",
    "hikaruutada": "宇多田ヒカル",
    "utadahikaru": "宇多田ヒカル",
}
SIMPLIFIED = OpenCC("t2s")


def parse_lrc(text):
    offset = re.search(r"\[offset:\s*([+-]?\d+)\]", text, re.IGNORECASE)
    delay = int(offset[1]) / 1000 if offset else 0
    entries = {}
    for line in text.splitlines():
        lyric = TIMESTAMP.sub("", line).strip()
        for match in TIMESTAMP.finditer(line):
            seconds = int(match[1]) * 60 + int(match[2]) + float("0." + (match[3] or "0"))
            entries[seconds + delay] = lyric
    return tuple(sorted(entries.items()))


def request_lyrics(method, **parameters):
    request = Request(f"https://lrclib.net/api/{method}?{urlencode(parameters)}",
                      headers={"User-Agent": "DesktopPet/1.0"})
    with urlopen(request, timeout=5) as response:
        limit = 2_000_000
        payload = response.read(limit + 1)
        if len(payload) > limit:
            raise ValueError("LRCLIB response exceeds size limit")
        return json.loads(payload)


def normalized(text):
    return "".join(character for character in SIMPLIFIED.convert(unicodedata.normalize("NFKC", text)).casefold()
                   if character.isalnum())


def parse_yrc(text):
    entries = {}
    timings = {}
    for line in text.splitlines():
        entry = YRC_LINE.match(line)
        if not entry:
            continue
        chunks, words = [], []
        cursor = 0
        for start, duration, chunk in YRC_WORD.findall(entry[2]):
            left, cursor = cursor, cursor + len(chunk)
            start, duration = int(start) / 1000, int(duration) / 1000
            chunks.append(chunk)
            if chunk.strip() and duration > 0:
                words.append((start, start + duration, left, cursor))
        if words:
            stamp = int(entry[1]) / 1000
            entries[stamp] = "".join(chunks)
            timings[stamp] = tuple(words)
    return tuple(sorted(entries.items())), timings


def lyric_path(artist, title, suffix):
    name = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", f"{artist} - {title}").strip(" .")
    return DIRECTORY / f"{name}{suffix}"


def local_yrc(path, duration):
    if not path.is_file():
        return (), {}
    text = path.read_text(encoding="utf-8-sig")
    length = re.search(r"^\[length_ms:(\d+)\]$", text, re.MULTILINE)
    if length and abs(int(length[1]) / 1000 - duration) > 2:
        return (), {}
    return parse_yrc(text)


def versions(text):
    return {VERSION_ALIASES.get(word, word) for word in VERSION.findall(text.casefold())}


def title_key(title):
    key = normalized(title)
    return normalized(TITLE_ALIASES.get(key, key))


def credit_key(credit):
    parts = re.split(r"\s+&\s+|[,、，]\s*", credit)
    keys = (normalized(part) for part in parts)
    return tuple(sorted(ARTIST_ALIASES.get(key, key) for key in keys if key))


@dataclass(frozen=True)
class Track:
    title: str
    artists: tuple[str, ...]
    album: str
    duration: float

    def score(self, other, allow_localized_credit=False):
        left_title, left_feature = FEATURE_CREDIT.subn("", unicodedata.normalize("NFKC", self.title))
        right_title, right_feature = FEATURE_CREDIT.subn("", unicodedata.normalize("NFKC", other.title))
        same_title = title_key(left_title) == title_key(right_title)
        source_version = self.title + " " + self.album
        candidate_version = other.title + " " + other.album
        if versions(source_version) != versions(candidate_version):
            return None
        difference = abs(self.duration - other.duration)
        if difference > 5:
            return None
        same_credit = bool({credit_key(artist) for artist in self.artists}
                           .intersection(map(credit_key, other.artists)))
        if not same_title:
            source = TITLE_SUBTITLE.sub("", unicodedata.normalize("NFKC", self.title))
            candidate = TITLE_SUBTITLE.sub("", unicodedata.normalize("NFKC", other.title))
            if (same_credit and difference <= 1.5 and title_key(source) == title_key(candidate)
                    and not versions(source_version) and not RECORDING_VARIANTS.search(source_version)
                    and not RECORDING_VARIANTS.search(candidate_version)):
                return -1, -difference
            return None
        album = ALBUM_SUFFIX.sub("", self.album)
        other_album = ALBUM_SUFFIX.sub("", other.album)
        same_album = bool(album and normalized(album) == normalized(other_album))
        if same_credit:
            if difference > 1.5 and (left_feature or right_feature) and title_key(self.title) != title_key(other.title):
                return None
            return same_album, -difference
        if difference <= 1.5 and not versions(source_version):
            source_artists = set(credit_key(self.artists[0]))
            candidate_artists = set(credit_key(other.artists[0]))
            shared = source_artists & candidate_artists
            if len(shared) >= 2 or (same_album and shared and
                    (source_artists <= candidate_artists or candidate_artists <= source_artists)):
                return same_album, -difference
        if (allow_localized_credit and same_album and difference <= 1.25 and KANA.search(self.title)
                and not versions(self.title + " " + self.album)):
            source, candidate = self.artists[0], other.artists[0]
            if (CJK.search(source) and candidate and candidate.isascii()
                    or CJK.search(candidate) and source and source.isascii()):
                return -1, -difference
        return None


def lrclib_candidates(track):
    title, artist = TITLE_ALIASES.get(normalized(track.title), track.title), track.artists[0]
    try:
        exact = request_lyrics("get", track_name=title, artist_name=artist, album_name=track.album,
                               duration=track.duration)
    except HTTPError as error:
        if error.code != 404:
            raise
        exact = None
    fallback = []
    core_title = FEATURE_CREDIT.sub("", unicodedata.normalize("NFKC", title))
    lead_artist = re.split(r"\s+&\s+|[,、，]", artist, maxsplit=1)[0].strip()
    queries = ({"track_name": title, "artist_name": artist},
               {"track_name": core_title, "artist_name": lead_artist},
               {"q": f"{core_title} {lead_artist}"}, {"track_name": core_title})
    for parameters in {tuple(item.items()): item for item in queries}.values():
        candidates = []
        try:
            rows = request_lyrics("search", **parameters)
        except (OSError, ValueError):
            if exact is None and not fallback:
                raise
            rows = []
        for row in ([exact] if exact else []) + rows:
            candidate = Track(row.get("trackName") or "", (row.get("artistName") or "",),
                              row.get("albumName") or "", row.get("duration") or 0)
            score = track.score(candidate, allow_localized_credit=True)
            entries = parse_lrc(row.get("syncedLyrics") or "")
            if score is not None and entries:
                (fallback if score[0] == -1 else candidates).append((score, entries, (), {}))
        if candidates:
            return candidates
    return fallback


def netease_request(method, **parameters):
    request = Request(f"https://music.163.com/api/{method}?{urlencode(parameters)}",
                      headers={"User-Agent": "Mozilla/5.0", "Referer": "https://music.163.com/"})
    with urlopen(request, timeout=5) as response:
        return json.loads(response.read(512_000))


def netease_candidates(track):
    artist = ARTIST_ALIASES.get(normalized(track.artists[0]), track.artists[0])
    matches = []
    core_title = FEATURE_CREDIT.sub("", unicodedata.normalize("NFKC", track.title))
    lead_artist = re.split(r"\s+&\s+|[,、，]", artist, maxsplit=1)[0].strip()
    queries = (f"{track.title} {artist}", f"{core_title} {lead_artist}", core_title)
    for query in dict.fromkeys(queries):
        try:
            response = netease_request("search/get/web", s=query, type=1, limit=12)
            if response.get("code") != 200:
                raise ValueError("NetEase search failed")
        except (OSError, ValueError):
            if matches:
                break
            raise
        for row in (response.get("result") or {}).get("songs") or []:
            artists = [item["name"] for item in row["artists"]]
            artist_keys = [" & ".join(artists)]
            if len(artists) == 1:
                artist_keys.extend(row["artists"][0].get("alias") or [])
            candidate = Track(row["name"], tuple(artist_keys), row["album"]["name"], row["duration"] / 1000)
            score = track.score(candidate, allow_localized_credit=True)
            if score is not None:
                matches.append((score, row["id"]))
        if any(score[0] != -1 for score, _ in matches):
            break
    candidates = []
    for score, song_id in sorted(set(matches), reverse=True)[:3]:
        try:
            response = netease_request("song/lyric", id=song_id, lv=1, yv=1, tv=1, rv=-1)
        except OSError:
            if candidates:
                break
            raise
        if response.get("code") != 200:
            continue
        entries, timings = parse_yrc((response.get("yrc") or {}).get("lyric") or "")
        if not entries:
            entries = parse_lrc((response.get("lrc") or {}).get("lyric") or "")
        translation = parse_lrc((response.get("tlyric") or {}).get("lyric") or "")
        if entries or translation:
            candidates.append((score, entries, translation, timings))
    return candidates


@lru_cache(maxsize=48)
def online_lyrics(title, artist, album, duration):
    track = Track(title, (artist,), album, duration)
    last_error = None
    responded = False
    candidates = []
    with ThreadPoolExecutor(max_workers=2) as pool:
        queries = [pool.submit(provider, track) for provider in (lrclib_candidates, netease_candidates)]
        for query in queries:
            try:
                candidates.extend(query.result())
            except (OSError, ValueError, KeyError, TypeError) as error:
                last_error = error
                continue
            responded = True
    best = max((entry for entry in candidates if entry[1]), default=None,
               key=lambda item: (item[0][0], bool(item[3]), bool(item[2]), item[0][1],
                                 sum(bool(line) for _, line in item[1])))
    if best is not None:
        _, original, translation, timings = best
        translation = merge_translations(original, translation, candidates)
        return original, translation, timings
    if not responded and last_error is not None:
        raise OSError("All lyric sources failed") from last_error
    return (), (), {}


def cached_online_lyrics(title, artist, album, duration, refresh):
    key = json.dumps((3, title, artist, album, duration), ensure_ascii=False)
    if not refresh and LYRIC_CACHE.is_file():
        try:
            with closing(sqlite3.connect(LYRIC_CACHE)) as cache:
                row = cache.execute("SELECT data FROM matches WHERE track = ?", (key,)).fetchone()
            if row:
                entries, translation, timings = json.loads(row[0])
                if entries:
                    return entries, translation, dict(timings)
        except (sqlite3.Error, ValueError, TypeError):
            pass

    if refresh:
        online_lyrics.cache_clear()
    entries, translation, timings = online_lyrics(title, artist, album, duration)
    if entries:
        try:
            with closing(sqlite3.connect(LYRIC_CACHE)) as cache, cache:
                cache.execute("CREATE TABLE IF NOT EXISTS matches (track TEXT UNIQUE, data TEXT NOT NULL)")
                data = json.dumps((entries, translation, list(timings.items())), ensure_ascii=False)
                cache.execute("INSERT OR REPLACE INTO matches (track, data) VALUES (?, ?)", (key, data))
                cache.execute("DELETE FROM matches WHERE rowid NOT IN "
                              "(SELECT rowid FROM matches ORDER BY rowid DESC LIMIT 96)")
        except (sqlite3.Error, ValueError, TypeError):
            pass
    return entries, translation, timings


def align_translation(entries, translation):
    times = tuple(stamp for stamp, _ in translation)
    aligned = []
    for stamp, text in entries:
        index = bisect_left(times, stamp)
        candidates = times[max(0, index - 1):index + 1]
        closest = min(candidates, key=lambda item: abs(item - stamp), default=None)
        translated = ""
        if text and closest is not None and abs(closest - stamp) <= 0.75:
            candidate = translation[bisect_left(times, closest)][1].translate(LYRIC_CONTROL_SPACES)
            if normalized(candidate) != normalized(text):
                translated = candidate
        aligned.append((text.translate(LYRIC_CONTROL_SPACES), translated))
    return tuple(aligned)


def merge_translations(original, primary, candidates):
    filled = {stamp: translated for (stamp, _), (_, translated) in
              zip(original, align_translation(original, primary)) if translated}
    initial_count = len(filled)
    original_keys = [(stamp, normalized(text)) for stamp, text in original if text]
    for score, alternate, translated, _ in sorted(candidates, key=lambda item: item[0], reverse=True):
        if not translated or translated == primary:
            continue
        if not alternate:
            # A translation-only result has no source text to cross-check.
            if score[0] == -1 or score[1] < -1:
                continue
            aligned = align_translation(original, translated)
            if sum(bool(value) for _, value in aligned) < max(5, len(original) // 3):
                continue
            for (stamp, _), (_, value) in zip(original, aligned):
                if value:
                    filled.setdefault(stamp, value)
            continue
        by_text = {}
        for (stamp, text), (_, value) in zip(alternate, align_translation(alternate, translated)):
            if text:
                by_text.setdefault(normalized(text), []).append((stamp, value))
        counts = {}
        for _, key in original_keys:
            counts[key] = counts.get(key, 0) + 1
        offsets = [stamp - by_text[key][0][0] for stamp, key in original_keys
                   if key and counts[key] == 1 and len(by_text.get(key, ())) == 1
                   and abs(stamp - by_text[key][0][0]) <= 5]
        offset = median(offsets) if offsets else 0
        if sum(abs(delta - offset) <= 0.75 for delta in offsets) < max(3, (len(offsets) + 1) // 2):
            offset = 0
        for stamp, key in original_keys:
            if not key or stamp in filled:
                continue
            nearby = [(abs(stamp - other - offset), value) for other, value in by_text.get(key, ())]
            distance, value = min(nearby, default=(float("inf"), ""))
            if distance <= 0.75 and value:
                filled[stamp] = value
    if not primary and len(filled) >= max(5, len(original) // 3):
        # Keep a standalone translation track's timestamps when it can be used as-is.
        for _, alternate, translated, _ in candidates:
            if not alternate and all(filled.get(stamp, "") == value for (stamp, _), (_, value)
                                     in zip(original, align_translation(original, translated))):
                return translated
    return tuple(sorted(filled.items())) if len(filled) > initial_count else primary


@lru_cache(maxsize=1)
def japanese_converter():
    from pykakasi import kakasi

    return kakasi()


@lru_cache(maxsize=512)
def romanize_japanese(text):
    if not CJK.search(text):
        return ""
    return " ".join(part["hepburn"].strip() for part in japanese_converter().convert(text)
                    if part["hepburn"].strip())


class Lyrics:
    def __init__(self):
        self.key = self.worker = self.result = None
        self.refresh_key = None
        self.yrc_watch = None
        self.japanese_lines = None
        self.yrc_check_at = 0.0
        self.showing_line = False
        self.progress = 0.0

    def refresh(self, song, online):
        if song is not None and song.title and song.duration > 0:
            self.refresh_key = (song.title, song.artist, song.album, round(song.duration), online)

    def read(self, song, now, enabled, online, annotation="translation"):
        self.showing_line = False
        self.progress = 0.0
        if not enabled or song is None or not song.title:
            self.key = None
            return "", ""
        if song.duration <= 0:
            return "播放器未提供同步进度", ""
        key = (song.title, song.artist, song.album, round(song.duration), online)
        if self.yrc_watch is None or self.yrc_watch[0] != key or now >= self.yrc_check_at:
            try:
                revision = lyric_path(song.artist, song.title, ".yrc").stat().st_mtime_ns
            except OSError:
                revision = None
            if self.yrc_watch is not None and self.yrc_watch[0] == key and revision != self.yrc_watch[1]:
                self.result = self.key = None
            self.yrc_watch = key, revision
            self.yrc_check_at = now + 1
        position = song.position_at(now)
        if self.refresh_key is not None and self.refresh_key != key:
            self.refresh_key = None
        refresh = self.refresh_key == key
        if (key != self.key or refresh) and (self.worker is None or not self.worker.is_alive()):
            self.key = key
            if refresh:
                self.result = self.refresh_key = None
            self.worker = Thread(target=self.load, args=(key, refresh), daemon=True)
            self.worker.start()
        result = self.result
        if self.refresh_key == key or result is None or result[0] != key:
            return ("正在查找同步歌词…" if online else ""), ""
        times, lines, status = result[1:]
        if not times:
            return status, ""
        index = bisect_right(times, position) - 1
        if index >= 0:
            end = times[index + 1] if index + 1 < len(times) else song.duration
            self.progress = min(1.0, (position - times[index]) / max(0.01, end - times[index]))
        if index < 0:
            return "", ""
        self.showing_line = True
        original, translation = lines[index]
        if annotation == "romaji":
            translation = self.romanization(original)
        return original, translation if annotation != "off" else ""

    def romanization(self, original):
        if not original or self.result is None or self.result[0] != self.key:
            return ""
        lines = self.result[2]
        if self.japanese_lines is None or self.japanese_lines[0] is not lines:
            self.japanese_lines = lines, any(KANA.search(text) for text, _ in lines)
        return romanize_japanese(original) if self.japanese_lines[1] else ""

    def load(self, key, refresh=False):
        title, artist, album, duration, online = key
        entries, translation = (), ()
        status = "未找到同步歌词" if online else "暂无本地歌词 · 联网查询未开启"
        try:
            entries, _ = local_yrc(lyric_path(artist, title, ".yrc"), duration)
            path = lyric_path(artist, title, ".lrc")
            if not entries and path.is_file():
                entries = parse_lrc(path.read_text(encoding="utf-8-sig"))
            translated_path = lyric_path(artist, title, ".zh.lrc")
            if entries and translated_path.is_file():
                translation = parse_lrc(translated_path.read_text(encoding="utf-8-sig"))
            if not entries and online and artist:
                entries, translation, _ = cached_online_lyrics(title, artist, album, duration, refresh)
        except (OSError, ValueError):
            status = "歌词查询失败" if online else "无法读取本地歌词"
        times = tuple(stamp for stamp, _ in entries)
        lines = align_translation(entries, translation)
        self.result = key, times, lines, status


class LyricAnimation:
    def __init__(self):
        self.current = self.previous = ("", "")
        self.started = 0.0
        self.scroll = self.previous_scroll = 0.0

    def update(self, line, now, scroll=0.0):
        if line != self.current:
            self.previous = self.current if line[0] else ("", "")
            self.previous_scroll = self.scroll
            self.current = line
            self.started = now
        self.scroll = scroll
        weight = min(1, max(0, (now - self.started) / 0.28))
        return self.previous if weight < 1 else ("", ""), weight


class LyricPopup:
    def __init__(self):
        self.line = ("", "")
        self.showing_line = False
        self.progress = 0.0

    def update(self, line, dt):
        if line[0]:
            self.line = line
            self.progress = min(1, self.progress + dt / 0.62)
        else:
            self.progress = max(0, self.progress - dt / 0.30)
            if self.progress == 0:
                self.line = line
        return self.line, self.progress
