import base64
import json
from functools import lru_cache
from io import BytesIO
from threading import Barrier, Event

import pytest

from desktop_pet import lyrics
from desktop_pet.media_cover import PlaybackClock, Song, song_metadata
from desktop_pet.notch import Art, Face


@pytest.fixture(autouse=True)
def isolate_added_lyric_sources(monkeypatch):
    monkeypatch.setattr(lyrics, "provider_payload", lambda *args, **kwargs: b'{"code":0}')
    lyrics.online_lyrics.cache_clear()
    yield
    lyrics.online_lyrics.cache_clear()


def test_qq_source_checks_duration_and_decodes_the_matching_recording(monkeypatch):
    def payload(url, referer, **params):
        if "search_for_qq" in url:
            return json.dumps({"code": 0, "data": {"song": {"list": [
                {"songname": "Song", "singer": [{"name": "Artist"}], "albumname": "Studio",
                 "interval": duration, "songmid": song_id}
                for duration, song_id in [(210, "wrong"), (180, "correct")]
            ]}}}).encode()
        assert params["songmid"] == "correct"
        return json.dumps({"lyric": base64.b64encode(b"[00:03.50]Opening").decode()}).encode()

    monkeypatch.setattr(lyrics, "provider_payload", payload)
    track = lyrics.Track("Song", ("Artist",), "Studio", 180)
    assert lyrics.qq_candidates(track) == [((True, 0), ((3.5, "Opening"),), (), {})]


def test_kuwo_source_handles_legacy_search_and_second_timestamps(monkeypatch):
    def payload(url, referer, **params):
        if url.endswith("/r.s"):
            return (b"{'abslist':[{'SONGNAME':'Song&nbsp;', 'ARTIST':'Artist', "
                    b"'ALBUM':'Studio', 'DURATION':'180', 'MUSICRID':'MUSIC_56'}]}")
        assert params["musicId"] == "56"
        return b'{"data":{"lrclist":[{"time":"4.25","lineLyric":"Opening"}]}}'

    monkeypatch.setattr(lyrics, "provider_payload", payload)
    track = lyrics.Track("Song", ("Artist",), "Studio", 180)
    assert lyrics.kuwo_candidates(track) == [((True, 0), ((4.25, "Opening"),), (), {})]


def test_apple_music_combined_metadata_and_traditional_catalog():
    artist, album = song_metadata("AppleInc.AppleMusicWin_test!App", "卢广仲 — 一百种生活", "")
    query = lyrics.Track("一百种生活", (artist,), album, 287)
    candidate = lyrics.Track("一百种生活", ("盧廣仲",), "一百种生活", 287)
    assert query.score(candidate) == (True, 0)
    assert song_metadata("spotify.exe", "Artist — Other", "") == ("Artist — Other", "")


def test_track_rejects_other_versions_and_languages():
    original = lyrics.Track("Song", ("Artist",), "Studio", 180)
    for album in ("Live", "Remix", "粤语版"):
        assert original.score(lyrics.Track("Song", ("Artist",), album, 180)) is None
    assert original.score(lyrics.Track("Song", ("Artist",), "Studio", 188)) is None
    assert original.score(lyrics.Track("Song", ("Artist",), "Studio", 182)) == (True, -2)


def test_localized_recording_uses_original_and_verified_translation(monkeypatch):
    track = lyrics.Track("无中生有", ("HOYO-MiX & MIREI",), "Soundtrack", 217)
    assert track.score(lyrics.Track("Ex Nihilo", ("HOYO-MiX, MIREI",), "Soundtrack", 217))
    assert track.score(lyrics.Track("无中生有 Ex Nihilo", ("HOYO-MiX & 當山みれい",), "Soundtrack", 217))
    assert track.score(lyrics.Track("无中生有 Ex Nihilo（伴奏）", ("HOYO-MiX",), "Soundtrack", 217)) is None
    original = tuple((float(i), "original") for i in range(6))
    translated = tuple((i + 0.1, "译文") for i in range(6))
    monkeypatch.setattr(lyrics, "lrclib_candidates", lambda _: [((False, 0), original, (), {})])
    monkeypatch.setattr(lyrics, "netease_candidates", lambda _: [((True, -0.05), (), translated, {})])
    assert lyrics.online_lyrics("无中生有", "HOYO-MiX & MIREI", "Soundtrack", 217) == (original, translated, {})


def test_online_compares_sources_in_parallel(monkeypatch):
    barrier = Barrier(2, timeout=3)

    def first(_track):
        barrier.wait()
        return [((False, 0), ((1, "other album"),), (), {})]

    def second(_track):
        barrier.wait()
        return [((True, -2), ((1, "same album"),), (), {})]

    monkeypatch.setattr(lyrics, "lrclib_candidates", first)
    monkeypatch.setattr(lyrics, "netease_candidates", second)
    assert lyrics.online_lyrics("Song", "Artist", "Studio", 180) == (((1, "same album"),), (), {})


def test_correct_duration_beats_richer_but_misaligned_lyrics(monkeypatch):
    original = tuple((10.0 + i * 4, f"line number {i}") for i in range(8))
    shifted = tuple((t + 7, line) for t, line in original)
    monkeypatch.setattr(lyrics, "lrclib_candidates", lambda _: [((True, -0.1), original, (), {})])
    monkeypatch.setattr(lyrics, "netease_candidates", lambda _: [
        ((True, -3.0), shifted, (), {17.0: ((17.0, 18.0, 0, 4),)}),
    ])
    assert lyrics.online_lyrics("Duration comparison", "Artist", "Studio", 180)[0] == original


def test_cross_source_matching_timestamps_beat_an_unconfirmed_candidate(monkeypatch):
    original = tuple((12.0 + i * 4, f"distinct lyric {i}") for i in range(8))
    aligned = tuple((t + 0.15, line) for t, line in original)
    shifted = tuple((t + 7, line) for t, line in original)
    impossible = tuple((t + 180, line) for t, line in original)
    monkeypatch.setattr(lyrics, "lrclib_candidates", lambda _: [
        ((True, 0), impossible, (), {}),
        ((True, 0), shifted, (), {19.0: ((19.0, 20.0, 0, 4),)}),
        ((True, -0.2), original, (), {}),
    ])
    monkeypatch.setattr(lyrics, "netease_candidates", lambda _: [((True, -0.3), aligned, (), {})])
    assert lyrics.online_lyrics("Cross source", "Artist", "Studio", 180)[0] == original


def test_align_translation_by_nearby_timestamp_and_skip_duplicate():
    original = ((1.0, "Hello"), (4.0, "廣"), (7.0, "Later"))
    translated = ((1.2, "你好"), (4.0, "广"), (9.0, "稍后"))
    assert lyrics.align_translation(original, translated) == (("Hello", "你好"), ("廣", ""), ("Later", ""))


def test_yrc_can_still_supply_a_synchronized_line():
    lines, timings = lyrics.parse_yrc("[1000,2500](1000,500,0)我(2000,1000,0)等你")
    assert lines == ((1.0, "我等你"),)


def test_karaoke_waits_for_each_verified_word_timestamp():
    text = "一闪 亮晶晶"
    words = ((1.0, 1.5, 0, 2), (2.0, 2.5, 3, 6))
    progress = lyrics.timed_lyric_frontier
    assert progress(words, 0.95, 0.9, 3, text) == 0
    assert progress(words, 1.25, 0.9, 3, text) == 1
    assert progress(words, 1.9, 0.9, 3, text) == 2
    assert progress(words, 2.25, 0.9, 3, text) == 4.5
    assert progress(words, 3.0, 0.9, 3, text) == 6
    assert progress(words[:1], 1.25, 0.9, 3, text) is None
    assert progress(words, 2.25, 0.9, 2.1, text) is None
    assert progress((), 1.25, 0.9, 3, text) is None


def test_online_karaoke_requires_independent_timeline_agreement(monkeypatch):
    lines = tuple((5.0 + i * 4, f"distinct line {i}") for i in range(8))
    timings = {stamp: ((stamp, stamp + 1.0, 0, len(text)),) for stamp, text in lines}
    monkeypatch.setattr(lyrics, "netease_candidates", lambda _: [((True, 0), lines, (), timings)])
    monkeypatch.setattr(lyrics, "lrclib_candidates", lambda _: [])
    assert lyrics.online_lyrics("Single source", "Artist", "Album", 60)[2] == {}
    corroborating = tuple((stamp + 0.1, text) for stamp, text in lines)
    monkeypatch.setattr(lyrics, "lrclib_candidates", lambda _: [((True, -0.1), corroborating, (), {})])
    assert lyrics.online_lyrics("Two sources", "Artist", "Album", 60)[2] == timings
    monkeypatch.setattr(lyrics, "lrclib_candidates", lambda _: [((True, 0), corroborating, (), {})])
    monkeypatch.setattr(lyrics, "netease_candidates", lambda _: [((True, -0.2), lines, (), timings)])
    selected, _, matched = lyrics.online_lyrics("Corroborated rich timing", "Artist", "Album", 60)
    assert selected == corroborating
    assert matched == {stamp + 0.1: words for stamp, words in timings.items()}



def test_playback_clock_filters_coarse_reports_and_accepts_seeks():
    clock = PlaybackClock()
    assert clock.update("track", 103, 0, 1) == (103, 1)
    position, rate = clock.update("track", 104, 0.25, 1)
    assert position == 103.25 and rate > 1
    corrected, _ = clock.update("track", 104.5, 0.5, 1)
    assert corrected > position and corrected - position < 0.3
    assert clock.update("track", 20, 0.75, 1) == (20, 1)
    assert clock.update("next track", 0, 1, 1) == (0, 1)


def test_playback_fraction_keeps_paused_position():
    assert Song("Song", "Artist", "", 100, 25, 2, 0).fraction(99) == 0.25
    assert Song("Song", "Artist", "", 100, 25, 2).fraction(3) == 0.26


def test_lyric_popup_opens_slowly_and_retracts():
    popup = lyrics.LyricPopup()
    line = ("first", "")
    assert popup.update(line, 0) == (line, 0)
    assert popup.update(line, 0.31) == (line, 0.5)
    assert popup.update(("next", ""), 0.31) == (("next", ""), 1)
    assert popup.update(("", ""), 0.30) == (("", ""), 0)


def test_lrclib_reads_a_search_result_larger_than_256kb(monkeypatch):
    monkeypatch.setattr(lyrics, "urlopen", lambda *args, **kwargs:
                        BytesIO(b'["' + b"x" * 300_000 + b'"]'))
    assert len(lyrics.request_lyrics("search", track_name="One Last Kiss")[0]) == 300_000


def test_utada_aliases_match_without_accepting_other_versions():
    track = lyrics.Track("One Last Kiss", ("Hikaru Utada",), "One Last Kiss", 252)
    assert track.score(lyrics.Track(track.title, ("宇多田ヒカル",), track.album, 252)) == (True, 0)
    assert track.score(lyrics.Track(track.title, ("宇多田光",), "Live", 252)) is None


def test_japanese_annotation_does_not_change_lyric_timing():
    song = Song("Song", "Artist", "Album", 60, 2, 10)
    controller = lyrics.Lyrics()
    key = ("Song", "Artist", "Album", 60, False)
    controller.key = key
    lines = (("もういっぱいあるけど", "已经有很多了"), ("Can you give me one last kiss?", "能再吻我一次吗？"))
    controller.result = (key, (0.0, 4.0), lines, "", {})
    assert controller.read(song, 10, True, False) == lines[0]
    assert controller.read(song, 10, True, False, annotation="romaji") == (lines[0][0], "mouippaiarukedo")
    assert controller.read(song, 10, True, False, annotation="off") == (lines[0][0], "")
    assert controller.progress == 0.5
    assert controller.read(song, 14, True, False, annotation="romaji") == (lines[1][0], "")


def test_apple_music_short_artist_credit_matches_japanese_single():
    track = lyrics.Track("君に夢中", ("Utada",), "君に夢中 - Single", 257)
    single = lyrics.Track("君に夢中", ("宇多田ヒカル",), "君に夢中", 258)
    live = lyrics.Track("君に夢中", ("Hikaru Utada",), "Live Sessions", 257)
    assert track.score(single) == (True, -1)
    assert track.score(live) is None


def test_localized_credit_fallback_requires_the_same_release_and_close_duration():
    track = lyrics.Track("青い空", ("Example Artist",), "青い空 - Single", 210)
    candidate = lyrics.Track(track.title, ("山田太郎",), "青い空", 211)
    assert track.score(candidate) is None
    assert track.score(candidate, allow_localized_credit=True) == (-1, -1)
    for album, seconds in (("Other Album", 210), ("青い空", 212), ("青い空 - Live", 210)):
        assert track.score(lyrics.Track(track.title, candidate.artists, album, seconds),
                           allow_localized_credit=True) is None


def test_three_lyric_rows_render():
    art = Art(1, cover_space=True, lyric_space=True)
    face = Face(0)
    pair = art.frame(face, 0, 0, 1, lyric="君に夢中", translation="Kimi ni muchuu")
    triple = art.frame(face, 0, 0, 1, lyric="君に夢中", translation="Kimi ni muchuu", lyric_third="为你着迷")
    assert pair != triple


def test_alternate_subtitle_matches_only_the_same_recording():
    track = lyrics.Track("Kiss my soul(坠入爱河)", ("viik潘唯奇",), "Kiss my soul(坠入爱河) - Single", 138)
    candidate = lyrics.Track("Kiss My Soul (I want you kiss kiss)", ("Viik潘唯奇",), "Kiss My Soul", 138.315)
    assert track.score(candidate) is not None
    for title, artist, duration in (
        ("Kiss My Soul (Cover)", candidate.artists, 138),
        ("Kiss My Soul (Sped Up)", candidate.artists, 138),
        (candidate.title, ("Someone else",), 138),
        (candidate.title, candidate.artists, 141),
    ):
        assert track.score(lyrics.Track(title, artist, candidate.album, duration)) is None


def test_successful_match_survives_restart_and_manual_refresh_replaces_it(monkeypatch, tmp_path):
    calls = []
    tracks = iter(("first match", "new match"))

    @lru_cache
    def search(*_):
        text = next(tracks)
        calls.append(text)
        return ((3.0, text),), ((3.0, "译文"),), {3.0: ((3.0, 4.0, 0, 4),)}

    monkeypatch.setattr(lyrics, "LYRIC_CACHE", tmp_path / "lyrics.sqlite")
    monkeypatch.setattr(lyrics, "DIRECTORY", tmp_path / "local")
    monkeypatch.setattr(lyrics, "online_lyrics", search)
    key = ("Song", "Artist", "Album", 100, True)
    controller = lyrics.Lyrics()
    controller.load(key)
    search.cache_clear()
    reopened = lyrics.Lyrics()
    assert reopened.load(key)[2] == (("first match", "译文"),)
    assert calls == ["first match"]
    reopened.load(key, refresh=True)
    search.cache_clear()
    assert controller.load(key)[2] == (("new match", "译文"),)
    assert calls == ["first match", "new match"]


def test_featured_credits_match_across_song_title_and_artist_fields():
    track = lyrics.Track("FIRESTARTER (feat. Sophie Powers, MIYEON & SOYEON)",
                         ("K/DA, League of Legends Music, i-dle & Mimi Webb",), "FIRESTARTER - EP", 187)
    candidate = lyrics.Track("FIRESTARTER", ("K/DA & 英雄联盟 & i-dle & Mimi Webb & Sophie Powers",),
                              "FIRESTARTER", 187.28)
    assert track.score(candidate) is not None
    assert track.score(lyrics.Track("FIRESTARTER", ("SB19",), candidate.album, 187.28)) is None
    assert track.score(lyrics.Track("FIRESTARTER (Live)", candidate.artists, candidate.album, 187.28)) is None


def test_alternate_source_fills_missing_translation_without_overwriting_primary():
    original = ((1.0, "first line"), (4.0, "second line"), (8.0, "third line"), (10.0, "different line"))
    alternate = ((3.0, "first line"), (6.0, "second line"), (10.0, "third line"), (12.0, "unrelated"))
    primary = ((1.0, "保留原译"),)
    translated = ((3.0, "第一句"), (6.0, "第二句"), (10.0, "第三句"), (12.0, "无关"))
    merged = lyrics.merge_translations(original, primary, [((True, 0), alternate, translated, {})])
    assert merged == ((1.0, "保留原译"), (4.0, "第二句"), (8.0, "第三句"))


def test_control_characters_in_cached_lyrics_become_spaces_without_shifting_word_offsets():
    original = "Let's go 삐걱 lose control\tLet's go"
    translated = "滴答\t不知不觉你失控出局"
    [(displayed, caption)] = lyrics.align_translation(((95.61, original),), ((95.61, translated),))
    assert displayed == "Let's go 삐걱 lose control Let's go"
    assert caption == "滴答 不知不觉你失控出局"
    assert len(displayed) == len(original)
    assert displayed.index("Let's go", 1) == original.index("Let's go", 1)


def test_duplicate_media_positions_do_not_slow_the_lyrics_clock():
    clock = PlaybackClock()
    assert clock.update("track", 10.0, 100.0, 1.0, sample_position=10) == (10.0, 1.0)
    position, rate = clock.update("track", 10.0, 100.4, 1.0, sample_position=10)
    assert abs(position - 10.4) < 1e-9 and rate == 1.0
    position, rate = clock.update("track", 10.0, 100.8, 1.0, sample_position=10)
    assert abs(position - 10.8) < 1e-9 and rate == 1.0
    assert clock.update("track", 55.0, 101.0, 1.0, sample_position=55) == (55.0, 1.0)
    clock.key = None
    assert clock.update("track", 55.0, 101.1, 1.0, sample_position=55) == (55.0, 1.0)


def test_outgoing_lyric_keeps_its_last_scroll_during_slower_crossfade():
    a = lyrics.LyricAnimation()
    a.update(("old", ""), 1, 0.36)
    a.update(("new", ""), 2, 0.05)
    assert a.previous_scroll == 0.36
    previous, weight = a.update(("new", ""), 2.2, 0.1)
    assert previous[0] == "old" and 0 < weight < 1
    assert a.update(("new", ""), 2.29)[1] == 1


def test_with_credit_matches_album_recording_across_localized_guest_names():
    track = lyrics.Track("不该 (with 张惠妹)", ("周杰伦",), "周杰伦的床边故事", 291)
    original = lyrics.Track("不该 (with aMEI)", ("周杰伦",), "周杰伦的床边故事", 290)
    assert track.score(original) == (True, -1)
    assert track.score(lyrics.Track(original.title, ("其他歌手",), original.album, 290)) is None
    assert track.score(lyrics.Track(original.title, original.artists, original.album + " Live", 290)) is None


def test_cutting_to_a_new_song_does_not_wait_for_or_display_the_previous_lookup(monkeypatch, tmp_path):
    monkeypatch.setattr(lyrics, "DIRECTORY", tmp_path)
    waiting = Event()
    release = Event()
    controller = lyrics.Lyrics()

    def search(*args):
        waiting.set()
        assert release.wait(3)
        return ((0.0, "old song"),), (), {}

    monkeypatch.setattr(lyrics, "cached_online_lyrics", search)
    old = Song("Old", "Artist", "", 60, 2, 10)
    new = Song("New", "Artist", "", 60, 2, 10)
    lyrics.lyric_path("Artist", "New", ".lrc").write_text("[00:00.00]new song", encoding="utf-8")
    try:
        controller.read(old, 10, True, True)
        assert waiting.wait(2)
        old_job = controller.pending[("Old", "Artist", "", 60, True)]
        controller.read(new, 10, True, True)
        new_job = controller.pending[("New", "Artist", "", 60, True)]
        new_job.join(2)
        assert old_job.is_alive()
        assert controller.read(new, 10, True, True) == ("new song", "")
        release.set()
        old_job.join(2)
        assert controller.read(new, 10, True, True) == ("new song", "")
    finally:
        release.set()


def test_partial_outage_does_not_cache_an_empty_match(monkeypatch):
    attempts = iter((False, True))

    def recovering(_):
        if not next(attempts):
            raise TimeoutError("provider temporarily unavailable")
        return [((True, 0), ((1.0, "recovered lyrics"),), (), {})]

    monkeypatch.setattr(lyrics, "lrclib_candidates", recovering)
    monkeypatch.setattr(lyrics, "netease_candidates", lambda _: [])
    track = ("Recovery", "Artist", "Album", 60)
    with pytest.raises(OSError, match="incomplete"):
        lyrics.online_lyrics(*track)
    assert lyrics.online_lyrics(*track)[0] == ((1.0, "recovered lyrics"),)


def test_local_lyrics_can_bypass_two_older_network_lookups(monkeypatch, tmp_path):
    monkeypatch.setattr(lyrics, "DIRECTORY", tmp_path)
    release = Event()

    def blocked(*_):
        assert release.wait(3)
        return (), (), {}

    monkeypatch.setattr(lyrics, "cached_online_lyrics", blocked)
    controller = lyrics.Lyrics()
    try:
        for name in ("A", "B"):
            controller.read(Song(name, "Artist", "", 60, 2, 10), 10, True, True)
        lyrics.lyric_path("Artist", "C", ".lrc").write_text("[00:00.00]local lyrics", encoding="utf-8")
        assert len(controller.pending) == 2
        assert controller.read(Song("C", "Artist", "", 60, 2, 10), 10, True, True) == ("local lyrics", "")
        assert all(job.is_alive() for job in controller.pending.values())
    finally:
        release.set()
        for job in controller.pending.values():
            job.join(2)
