from functools import lru_cache
from io import BytesIO
from threading import Barrier

from desktop_pet import lyrics
from desktop_pet.media_cover import PlaybackClock, Song, song_metadata
from desktop_pet.notch import Art, Face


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


def test_align_translation_by_nearby_timestamp_and_skip_duplicate():
    original = ((1.0, "Hello"), (4.0, "廣"), (7.0, "Later"))
    translated = ((1.2, "你好"), (4.0, "广"), (9.0, "稍后"))
    assert lyrics.align_translation(original, translated) == (("Hello", "你好"), ("廣", ""), ("Later", ""))


def test_yrc_can_still_supply_a_synchronized_line():
    lines, timings = lyrics.parse_yrc("[1000,2500](1000,500,0)我(2000,1000,0)等你")
    assert lines == ((1.0, "我等你"),)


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
    controller.result = (key, (0.0, 4.0), lines, "")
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
    reopened.load(key)
    assert reopened.result[2] == (("first match", "译文"),)
    assert calls == ["first match"]
    reopened.load(key, refresh=True)
    search.cache_clear()
    controller.load(key)
    assert controller.result[2] == (("new match", "译文"),)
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
