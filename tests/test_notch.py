import math

import pytest
from PIL import Image

from focus.media_cover import cover_placement, is_music_client, open_music_client
from focus.notch import EXPRESSIONS, Art, Controls, Face
from focus.playback import NOTE_LIFETIME, PREVIEW_BPM, PlaybackMotion, estimate_bpm


def test_gaze_returns_to_center_and_wakes_after_sleep():
    face = Face(0)
    center = (116, 55)
    face.step(0.02, (116, 55), center)
    face.step(0.06, (220, 100), center)
    assert face.look_x > 0 and face.look_y > 0
    for step in range(1, 1401):
        idle, openness = face.step(0.06 + step / 50, (220, 100), center)
    assert abs(face.look_x) < 0.01
    assert idle >= 24 and openness < 0.05
    for step in range(1, 16):
        idle, openness = face.step(28.06 + step / 50, (0, 40), center)
    assert idle < 0.30 and openness > 0.85
    assert face.look_x < 0


def test_blink_and_oversampled_edges():
    face = Face(0)
    _, openness = face.step(3.575, (116, 55), (116, 55))
    assert math.isclose(openness, 0, abs_tol=0.015)
    art = Art(1.25)
    pixels = art.frame(face, 30, 28, 0)
    alpha = pixels[3::4]
    assert len(alpha) == art.size[0] * art.size[1]
    assert alpha[0] == 0 and 255 in alpha
    assert any(0 < value < 255 for value in alpha)


def test_only_explicit_expansion_changes_pill_into_one_connected_island():
    art = Art(1)
    face = Face(0)
    controls = Controls()
    width, _ = art.size

    compact = art.frame(face, 0, 0, 1, controls)
    sleeping = art.frame(face, 26, 26, 0, controls)
    assert compact[3::4] == sleeping[3::4]

    controls.expanded = True
    controls.reveal = 1
    island = art.frame(face, 0, 0, 1, controls)
    assert compact[(35 * width + width // 2) * 4 + 3] >= 250
    assert all(island[(y * width + width // 2) * 4 + 3] >= 250 for y in range(33))
    assert island[(40 * width + width // 2) * 4 + 3] <= 4
    assert compact[(width // 2) * 4 + 3] == 0
    assert compact[(5 * width + width // 2) * 4 + 3] >= 250
    assert island[18 * 4 + 3] >= 250
    assert island[(32 * width + 18) * 4 + 3] <= 4
    assert compact[(20 * width + 39) * 4 + 3] == 0
    assert island[(20 * width + 39) * 4 + 3] >= 250
    # 肩部在上缘和底边附近均以接近水平的切线接入。
    assert art.notch_side[2][1] < 0.02
    assert 0 < 36 - art.notch_side[-3][1] < 0.02


def test_sleeping_eyes_and_snoring_marks_are_centered_as_a_group():
    art = Art(1)
    face = Face(0)
    controls = Controls()
    face.look_x, face.look_y = 4, 3
    width, _ = art.size
    for reveal, center_y in ((0, 24), (1, 18)):
        controls.expanded, controls.reveal = bool(reveal), reveal
        for now in (26, 27, 27.5):
            frame = art.frame(face, now, 27, 0, controls)
            pixels = [(x, y) for y in range(9, 35) for x in range(100, 180)
                      if frame[(y * width + x) * 4 + 1] >= 92]
            x, y = zip(*pixels)
            assert abs((min(x) + max(x)) / 2 - width / 2) <= 1
            assert abs((min(y) + max(y)) / 2 - center_y) <= 1.5


def test_long_press_toggles_once_and_drag_cancels():
    controls = Controls()
    point = (116, 24)
    controls.begin(0, point)
    controls.advance(0.3, point, 0.03)
    assert not controls.expanded
    controls.advance(0.5, point, 0.03)
    controls.advance(1, point, 0.03)
    assert controls.expanded
    controls.end(point)
    controls.begin(1.1, point)
    controls.advance(1.7, (130, 24), 0.03)
    assert controls.expanded
    controls.begin(2, point)
    controls.advance(2.5, point, 0.03)
    assert not controls.expanded


def test_collapse_requires_press_and_release_on_the_button():
    controls = Controls()
    controls.expanded = True
    controls.reveal = 1
    controls.begin(0, (221, 18))
    controls.end((25, 18))
    assert controls.expanded
    controls.begin(1, (221, 18))
    controls.end((221, 18))
    assert not controls.expanded


def test_expression_previews_are_distinct_and_return_to_neutral():
    face = Face(0)
    art = Art(1)
    neutral = art.frame(face, 2, 0, 1)
    previews = set()
    for mood, _ in EXPRESSIONS.values():
        face.react(1, mood)
        assert face.reactions(2) == {mood: 1}
        previews.add(art.frame(face, 2, 0, 1))
        assert not face.reactions(3)
    assert len(previews) == len(EXPRESSIONS)
    assert neutral not in previews
    assert art.frame(face, 4, 0, 1) == art.frame(Face(0), 4, 0, 1)


def test_switch_to_guitar_preserves_the_current_rendered_pose():
    art = Art(1)
    for mood in ("happy", "curious", "surprised"):
        face = Face(0)
        face.react(1, mood)
        music = (0.45, -0.3)
        before = art.frame(face, 2, 0, 1, music=music)
        face.react(2, "guitar")
        assert art.frame(face, 2, 0, 1, music=music) == before
        middle = face.reactions(2.11)
        assert 0.4 < middle[mood] < 0.6 and 0.4 < middle["guitar"] < 0.6
        assert face.reactions(2.25) == {"guitar": 1}


def test_sleeping_face_fades_before_music_takes_over():
    face = Face(0)
    point, center = (200, 50), (140, 24)
    for index in range(1351):
        face.step(index / 50, point, center)
    assert face.sleep_strength == 1
    idle, _ = face.step(27.02, point, center, playing_music=True)
    assert idle == 0 and 0.7 < face.sleep_strength < 1
    for index in range(2, 31):
        face.step(27 + index / 50, point, center, playing_music=True)
    assert face.sleep_strength < 0.01


def test_guitar_uses_regular_blinking_eyes_and_draws_a_note_on_the_left():
    art = Art(1)
    width, _ = art.size
    face = Face(0)
    playing = art.frame(face, 0, 0, 1, music=(1, 0), note_started=-0.2)
    blinking = art.frame(face, 0, 0, 0.12, music=(1, 0))
    regular = art.frame(face, 0, 0, 1)

    def green(frame, x, y):
        return frame[(y * width + x) * 4 + 1]

    assert green(playing, 126, 20) > 200
    assert green(blinking, 126, 20) < 30
    assert any(green(playing, x, y) > 110 and green(regular, x, y) < 30
               for x in range(84, 99) for y in range(22, 31))


def test_guitar_eyes_follow_right_and_return_to_center_after_the_pointer_stops():
    class RecordingArt(Art):
        def __init__(self):
            super().__init__(1)
            self.eyes = []
            self.guitar = None

        def draw_eye(self, draw, x, y, width, height, color, smile):
            self.eyes.append((x, width))
            super().draw_eye(draw, x, y, width, height, color, smile)

        def draw_guitar(self, draw, x, y, stroke, amount, scale):
            self.guitar = x, scale
            super().draw_guitar(draw, x, y, stroke, amount, scale)

    face = Face(0)
    art = RecordingArt()
    for index in range(1, 50):
        idle, openness = face.step(index * 0.02, (201 + index * 0.2, 24), (140, 24), playing_music=True)
    art.frame(face, 0.98, idle, openness, music=(1, 0))
    left, right = art.eyes
    assert (left[0] + right[0]) / 2 > 140
    guitar_x, scale = art.guitar
    assert right[0] + right[1] / 2 < guitar_x - 10 * scale
    assert scale >= 0.94
    art.eyes.clear()
    for index in range(50, 151):
        idle, openness = face.step(index * 0.02, (210.8, 24), (140, 24), playing_music=True)
    art.frame(face, 3, idle, openness, music=(1, 0))
    left, right = art.eyes
    assert (left[0] + right[0]) / 2 == pytest.approx(140, abs=0.05)
    guitar_x, scale = art.guitar
    assert right[0] + right[1] / 2 < guitar_x - 10 * scale
    assert scale == pytest.approx(1)


@pytest.mark.parametrize("instrument", ["guitar", "drums", "piano"])
def test_instruments_stay_within_the_pill(instrument):
    art = Art(2)
    face = Face(0)
    face.select_instrument(0, instrument)
    reference = art.frame(face, 1, 0, 1)[3::4]
    for look_x in (-4.6, 0, 4.6):
        face.look_x = look_x
        for strength in (0.2, 0.6, 1):
            for stroke in (-1, 1):
                frame = art.frame(face, 1, 0, 1, music=(strength, stroke))
                assert frame[3::4] == reference


def test_changing_the_music_instrument_preserves_pose_and_strike_phase():
    face = Face(0)
    motion = (1, 0.35)
    face.select_instrument(1, "drums")
    assert face.performance_motion(1, 1, motion, {}) == ("guitar", 1, 1, 0.35, 0)
    _, strength, playing, stroke, front = face.performance_motion(1.16, 1, motion, {})
    assert strength == pytest.approx(0)
    assert playing == 1 and stroke == 0.35
    assert front == pytest.approx(0.5)
    assert face.performance_motion(1.4, 1, motion, {}) == ("drums", 1, 1, 0.35, 1)
    face.select_instrument(2, "piano")
    assert face.performance_motion(2.4, 1, motion, {}) == ("piano", 1, 1, 0.35, 1)


@pytest.mark.parametrize("instrument", ["drums", "piano"])
def test_front_instruments_render_two_alternating_hands(instrument):
    class RecordingArt(Art):
        def __init__(self):
            super().__init__(1)
            self.hands = {}
            self.layers = []

        def draw_eye(self, draw, x, y, width, height, color, smile):
            self.layers.append((width, height))
            super().draw_eye(draw, x, y, width, height, color, smile)

        def draw_mitten(self, draw, box, x, y, side, tinted):
            self.layers.append("hand")
            self.hands[side] = (x, y)
            super().draw_mitten(draw, box, x, y, side, tinted)

    face = Face(0)
    face.select_instrument(0, instrument)
    art = RecordingArt()
    first = art.frame(face, 1, 0, 1, music=(1, -1))
    assert art.layers == [(11.5, 15), (11.5, 15), "hand", "hand"]
    assert set(art.hands) == {-1, 1}
    assert art.hands[-1][0] < art.hands[1][0]
    assert art.hands[-1][1] > art.hands[1][1]
    second = art.frame(face, 1, 0, 1, music=(1, 1))
    assert art.hands[1][1] > art.hands[-1][1]
    assert first != second


def test_note_appears_rises_and_disappears_without_repeating():
    art = Art(1)
    face = Face(0)
    width, _ = art.size

    def note_pixels(now):
        frame = art.frame(face, now, 0, 1, music=(1, 0), note_started=0)
        return [y for x in range(84, 98) for y in range(14, 34)
                if frame[(y * width + x) * 4 + 1] >= 50]

    early, late = note_pixels(0.18), note_pixels(0.47)
    assert early and late and sum(late) / len(late) < sum(early) / len(early)
    assert not note_pixels(0)
    assert not note_pixels(NOTE_LIFETIME + 0.01)
    assert not note_pixels(NOTE_LIFETIME * 3)


def test_only_distinct_audio_accents_trigger_new_notes():
    music = PlaybackMotion()
    events = set()
    for index in range(351):
        now = index / 50
        # 同强度的重复节拍保持安静，只突出 2.36 秒和 5.18 秒的明显重音。
        peak = {118: 0.53, 259: 0.85}.get(index, 0.23 if index % 25 == 0 else 0.11)
        music.step(now, 0.02, peak)
        if music.note_started is not None:
            events.add(music.note_started)
    assert len(events) == 3
    assert 2.36 in events and 5.18 in events


def test_expanded_notch_left_side_has_no_label():
    art = Art(1)
    controls = Controls()
    controls.expanded, controls.reveal = True, 1
    pixels = art.frame(Face(0), 0, 1, 1, controls)
    width, _ = art.size
    assert all(pixels[(y * width + x) * 4 + 1] == 9
               for y in range(8, 28) for x in range(48, 85))


def test_guitar_tracks_sustained_playback_and_returns_to_idle():
    music = PlaybackMotion()
    for index in range(9):
        music.step(index / 50, 0.02, 0.35)
    assert not music.active

    strokes = []
    for index in range(9, 51):
        strength, stroke = music.step(index / 50, 0.02, 0.35)
        strokes.append(stroke)
    assert music.active and strength > 0.95
    assert min(strokes) < -0.6 and max(strokes) > 0.6

    for index in range(51, 131):
        strength, stroke = music.step(index / 50, 0.02, 0)
    assert not music.active and strength < 0.01


@pytest.mark.parametrize("bpm", [84, 120, 156])
def test_strum_speed_tracks_tempo_instead_of_loudness(bpm):
    motion = PlaybackMotion()
    now = 0.0
    for index in range(620):
        dt = 0.018 if index % 2 else 0.022
        now += dt
        beat_phase = (now * bpm / 60) % 1
        amplitude = 0.22 if now < 9 else 0.65
        motion.step(now, dt, 0.024 + amplitude * math.exp(-beat_phase * 17))
    assert motion.tempo.bpm == pytest.approx(bpm, abs=3)
    assert motion.strum_bpm == pytest.approx(bpm, abs=3)
    phase = motion.phase
    dt = 0.02
    motion.step(now + dt, dt, 0.06)
    phase_step = (motion.phase - phase) % math.tau
    assert phase_step / (dt * math.tau) * 60 == pytest.approx(bpm, abs=3)


def test_steady_playback_does_not_produce_a_tempo():
    assert estimate_bpm([0.2] * 480) is None
    motion = PlaybackMotion()
    for index in range(550):
        motion.step(index / 50, 0.02, 0.3)
    assert motion.tempo.bpm is None
    assert motion.strum_bpm == PREVIEW_BPM


def test_playback_keeps_face_awake_without_simulating_mouse_movement():
    face = Face(0)
    center, point = (140, 24), (210, 55)
    face.step(0.02, point, center)
    for index in range(2, 1601):
        idle, openness = face.step(index / 50, point, center, playing_music=True)
    assert idle == 0 and face.lid > 0.9
    assert abs(face.look_x) < 0.01
    idle, _ = face.step(32.2, point, center)
    assert 0 < idle < 1


def test_cover_sources_are_limited_to_music_clients():
    assert is_music_client("AppleInc.AppleMusicWin_nzyj5cx40ttqa!App")
    assert is_music_client("SpotifyAB.SpotifyMusic_zpdnekdrzrea0!Spotify")
    assert is_music_client(r"C:\Program Files\QQMusic\QQMusic.exe")
    assert not is_music_client("Chrome")
    assert not is_music_client("Microsoft.MicrosoftEdge_8wekyb3d8bbwe!Edge")
    assert not is_music_client("VideoPlayerWithSpotifyName.exe")


def test_album_cover_pops_right_and_moves_to_the_left_inset():
    art = Art(1, cover_space=True)
    controls = Controls()
    cover = Image.new("RGB", (128, 128), (220, 30, 80))
    width, _ = art.size
    for reveal, x, y, padding_sample in ((0, 274, 24, 17), (1, 113, 18, 12)):
        controls.expanded, controls.reveal = bool(reveal), reveal
        slot = cover_placement(reveal, 1)
        frame = art.frame(Face(0), 0, 1, 1, controls, cover=(cover, slot))
        no_cover = art.frame(Face(0), 0, 1, 1, controls)
        center = (y * width + x) * 4
        assert frame[center:center + 4] == bytes((80, 30, 220, 255))
        assert no_cover[center:center + 4] != frame[center:center + 4]
        rim = (y * width + x + padding_sample) * 4
        assert frame[rim:rim + 4] != frame[center:center + 4]
        assert frame[rim + 3] >= 230
        if not reveal:
            # 药丸中轴与封面圆中轴在相同的屏幕行开始和结束。
            def occupied_rows(column):
                return [row for row in range(art.size[1]) if frame[(row * width + column) * 4 + 3] >= 192]

            assert occupied_rows(x) == occupied_rows(width // 2)
    assert cover_placement(0, 0).x < cover_placement(0, 1).x
    assert cover_placement(0, 0.6).x > cover_placement(0, 1).x
    assert cover_placement(0.52, 1).opacity == 0
    assert cover_placement(1, 1).inset
    assert cover_placement(1, 1).hit((69, 18))
    assert not cover_placement(1, 1).hit((230, 24))
    assert not open_music_client("Chrome.exe")
