from desktop_pet import lyrics
from desktop_pet.media_cover import Song


def test_new_local_timing_loads_without_switching_songs(tmp_path, monkeypatch):
    monkeypatch.setattr(lyrics, "DIRECTORY", tmp_path)
    controller = lyrics.Lyrics()
    song = Song("Title", "Artist", "", 5, 1.1, 10)
    controller.read(song, 10, True, False)
    next(iter(controller.pending.values())).join(2)
    controller.read(song, 10, True, False)
    assert not controller.result[1]
    lyrics.lyric_path("Artist", "Title", ".yrc").write_text(
        "[length_ms:5000]\n[1000,1500](1000,1500,0)亮\n", encoding="utf-8",
    )
    controller.read(song, 11.1, True, False)
    next(iter(controller.pending.values())).join(2)
    assert controller.read(song, 11.2, True, False) == ("亮", "")
