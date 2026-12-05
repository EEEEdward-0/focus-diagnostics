import asyncio
import math
from datetime import datetime, timedelta, timezone
from io import BytesIO
from queue import SimpleQueue
from threading import Event
from types import SimpleNamespace

import pytest
from PIL import Image, ImageChops, ImageDraw

from desktop_pet.media_cover import (
    MediaWakeup,
    MusicCover,
    Song,
    cover_placement,
    decode_cover,
    is_music_client,
    open_music_client,
    transport_cover,
    transport_hit,
    transport_points,
)
from desktop_pet.notch import (
    EXPRESSIONS,
    HEIGHT,
    WIDTH,
    Art,
    Controls,
    Face,
)
from desktop_pet.playback import NOTE_LIFETIME, PREVIEW_BPM, OutputMeter, PlaybackMotion, estimate_bpm


def test_music_watcher_reacquires_manager_after_session_disappears(monkeypatch):
    control = pytest.importorskip("winrt.windows.media.control")
    status = control.GlobalSystemMediaTransportControlsSessionPlaybackStatus
    watcher = MusicCover.__new__(MusicCover)
    watcher.stop, watcher.commands = Event(), SimpleQueue()
    watcher.track = watcher.song = None
    watcher.actions = frozenset()
    watcher.playing = False

    async def props():
        return SimpleNamespace(playback_type=None, title="Song", artist="Artist", album_title="", thumbnail=None)

    session = SimpleNamespace(
        source_app_user_model_id="Spotify.exe", try_get_media_properties_async=props,
        get_playback_info=lambda: SimpleNamespace(
            playback_status=status.PLAYING, playback_rate=1.0,
            controls=SimpleNamespace(is_pause_enabled=True, is_previous_enabled=True,
                                     is_next_enabled=True, is_playback_position_enabled=False),
        ),
        get_timeline_properties=lambda: SimpleNamespace(
            last_updated_time=datetime.now(timezone.utc), start_time=timedelta(0),
            end_time=timedelta(seconds=60), position=timedelta(seconds=5),
        ),
    )
    old_states = iter((session, None))
    old = SimpleNamespace(get_current_session=lambda: next(old_states), get_sessions=list)
    new = SimpleNamespace(get_current_session=lambda: session, get_sessions=list)
    managers = iter((old, new))
    acquisitions = []

    async def request():
        manager = next(managers)
        acquisitions.append(manager)
        if manager is new:
            watcher.stop.set()
        return manager

    monkeypatch.setattr(control, "GlobalSystemMediaTransportControlsSessionManager",
                        SimpleNamespace(request_async=request))
    asyncio.run(watcher.watch())
    assert acquisitions == [old, new] and watcher.song.title == "Song"


def test_cover_transport_keeps_app_open_target_separate():
    slot = cover_placement(0, 1)
    actions = {"previous", "next", "toggle", "seek"}
    for name, x, _ in transport_points(slot):
        assert transport_hit(slot, (x, slot.y), True, actions) == name
    assert transport_hit(slot, (slot.x, slot.y - slot.diameter * 0.4), True, actions) == "open"
    assert transport_hit(slot, (slot.x, slot.y), False, actions) == "open"
    assert transport_hit(slot, (slot.x, slot.y), True, {"seek"}) == "open"


def test_playback_progress_draws_in_lower_bar_and_dims_while_paused():
    art = Art(1, cover_space=True)
    surface = Image.new("RGBA", tuple(value * art.u for value in art.size))
    art.draw_playback_progress(surface, 0.25, False)
    x = art.padding + 82
    played = (round((x + 15) * art.u), 43 * art.u)
    remaining = (round((x + 70) * art.u), 43 * art.u)
    assert surface.getpixel(played)[:3] == (131, 228, 237)
    assert surface.getpixel(remaining)[:3] == (37, 45, 58)
    assert surface.getbbox()[1] == 40 * art.u
    art.draw_playback_progress(surface, 0.25, True)
    assert surface.getpixel(played)[:3] == (98, 120, 138)


@pytest.mark.parametrize("scale", [1, 1.25, 2])
@pytest.mark.parametrize("lyric", ["", "Playing now"])
def test_playback_notification_keeps_player_pixels_unchanged(scale, lyric):
    art = Art(scale, cover_space=True, lyric_space=True)
    face = Face(0)
    slot = cover_placement(0, 1)
    cover = Image.new("RGBA", (32, 32), "#7569a4")
    playback = dict(cover=(cover, slot), playback_progress=0.65, music=(0.5, 0.3), lyric=lyric)
    plain = art.frame(face, 1, 0, 1, **playback)
    alpha = Image.frombytes("L", art.size, plain[3::4])
    content_bottom = alpha.point(lambda value: 255 if value >= 16 else 0).getbbox()[3]
    boundary = content_bottom * art.size[0] * 4
    for age in (0.15, 0.5, 1.2, 2.85):
        notified = art.frame(face, 1, 0, 1, notice=("Windows notification", age), **playback)
        assert notified[:boundary] == plain[:boundary]
        notice_alpha = Image.frombytes("L", art.size, notified[3::4])
        notice_alpha = notice_alpha.crop((0, content_bottom, art.size[0], art.size[1]))
        visible = notice_alpha.point(lambda value: 255 if value >= 32 else 0).getbbox()
        assert visible is not None and 0 < visible[1] <= round(9 * scale)


def test_lyrics_availability_does_not_change_the_rendered_performance():
    art = Art(1, cover_space=True, lyric_space=True)
    face = Face(0)
    # The final antialiasing pass can sample the edge of the lyric panel.
    boundary = (HEIGHT - 3) * art.size[0] * 4
    motion = (1.0, 0.7)
    playing = art.frame(face, 1, 0, 1, music=motion)
    silent = art.frame(face, 1, 0, 1)
    assert playing[:boundary] != silent[:boundary]
    for line in ("正在查找同步歌词…", "未找到同步歌词", "A synchronized line"):
        frame = art.frame(face, 1, 0, 1, music=motion, lyric=line)
        assert frame[:boundary] == playing[:boundary]


def test_long_lyric_scroll_reveals_suffix():
    art = Art(1, cover_space=True, lyric_space=True)
    line = "You found a new girl and it only took a couple of weeks to get there "
    args = {"lyric_progress": 1.0, "translation": "示例译文"}
    begin_a = art.frame(Face(0), 1, 0, 1, lyric=line + "11")
    begin_b = art.frame(Face(0), 1, 0, 1, lyric=line + "99")
    end_a = art.frame(Face(0), 1, 0, 1, lyric=line + "11", **args)
    end_b = art.frame(Face(0), 1, 0, 1, lyric=line + "99", **args)
    assert begin_a == begin_b
    assert end_a != end_b


def test_cover_transport_buttons_slide_out_from_album_center():
    slot = cover_placement(0, 1)
    for (action, before, _), (_, midway, _), (_, after, _) in zip(
        transport_points(slot, 0), transport_points(slot, 0.5), transport_points(slot, 1), strict=True,
    ):
        assert before == slot.x
        if action != "toggle":
            assert 0 < abs(midway - before) < abs(after - before)


def test_hover_push_keeps_previous_button_outside_the_pill():
    slot = cover_placement(0, 1)
    art = Art(1)
    edge = max(x for x, _ in art.outline(0, True)) / art.u
    for progress in (0.25, 0.5, 0.75, 1):
        shifted = transport_cover(slot, progress)
        previous, _, following = transport_points(shifted, progress)
        assert previous[1] - previous[2] > edge
        assert previous[1] < shifted.x < following[1]
    inset = cover_placement(1, 1)
    assert transport_cover(inset, 0) == inset
    for scale in (1, 1.25, 1.5, 2):
        art = Art(scale)
        outline = Image.new("L", (WIDTH * art.u, HEIGHT * art.u))
        ImageDraw.Draw(outline).polygon(art.outline(1, True), fill=255)
        for step in range(1, 41):
            progress = step / 40
            shifted = transport_cover(inset, progress)
            _, _, following = transport_points(shifted, progress)
            assert following[1] + following[2] <= 82
            buttons = Image.new("RGBA", outline.size)
            art.draw_transport(buttons, shifted, True, {"previous", "toggle", "next"}, progress)
            assert ImageChops.subtract(buttons.getchannel("A"), outline).getbbox() is None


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
    assert face.expression == "startled"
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
    face.sleep_strength = 1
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


def test_absolute_seek_uses_track_start_and_duration_in_media_session_ticks():
    requests = []

    async def seek(position):
        requests.append(position)
        return True

    session = SimpleNamespace(
        get_timeline_properties=lambda: SimpleNamespace(
            start_time=timedelta(seconds=10), end_time=timedelta(seconds=130)
        ),
        try_change_playback_position_async=seek,
    )
    assert asyncio.run(MusicCover.apply_command(session, "position", True, 0.25))
    assert requests == [400_000_000]


def test_click_seek_is_only_queued_for_supported_sources_and_clamps_edges():
    cover = MusicCover.__new__(MusicCover)
    cover.commands = SimpleQueue()
    song = Song("Song", "Artist", "Album", 120, 10, 0, source="Spotify.exe")
    cover.actions = {"seek"}
    cover.seek_to(song, 0.5)
    assert cover.commands.empty()
    cover.actions = {"seek", "position"}
    cover.seek_to(song, 1.04)
    assert cover.commands.get_nowait() == ("position", "Spotify.exe", (song.identity, 1))


def test_gaze_distinguishes_nearby_cursor_steps_and_far_positions():
    def settle(x, y, fps):
        face = Face(0)
        for frame in range(1, fps // 3 + 1):
            face.step(frame / fps, (x, y), (0, 0))
        return face.look_x, face.look_y

    nearby = [settle(x, 0, 60)[0] for x in (0, 5, 10)]
    assert nearby[0] == 0 and 0.55 < nearby[1] < nearby[2]
    far = [settle(x, 0, 60)[0] for x in (100, 300, 900)]
    assert far[0] < far[1] < far[2] < 6.4
    for x, y in ((18, 12), (-18, 12), (18, -12), (-18, -12)):
        low, high = settle(x, y, 30), settle(x, y, 120)
        assert low == pytest.approx(high, abs=0.005)
        assert x * low[0] > 0 and y * low[1] > 0


def test_idle_expressions_do_not_reset_the_sleep_clock(monkeypatch):
    monkeypatch.setattr("desktop_pet.notch.random.uniform", lambda minimum, maximum: minimum)
    monkeypatch.setattr("desktop_pet.notch.random.choice", lambda choices: choices[0])
    face = Face(0)
    center = (140, 24)
    history = []
    strength_changes = []
    for frame in range(1301):
        previous = face.sleep_strength
        idle, _ = face.step(frame / 50, center, center)
        strength_changes.append(face.sleep_strength - previous)
        if face.idle_strength > 0.8 and (not history or face.idle_expression != history[-1]):
            history.append(face.idle_expression)
    assert history == ["happy", "curious"]
    assert idle == 26 and face.sleep_strength == 1
    assert max(strength_changes) < 0.025


def test_mouse_and_music_fade_out_an_idle_expression():
    face = Face(0)
    center = (140, 24)
    face.step(0, center, center)
    face.next_idle = 4
    for frame in range(1, 241):
        face.step(frame / 50, center, center)
    assert face.idle_strength > 0.95
    face.step(4.82, (141, 24), center)
    assert 0 < face.idle_strength < 0.8
    for frame in range(242, 271):
        face.step(frame / 50, (141, 24), center, playing_music=True)
    assert face.idle_strength < 0.01


def test_audio_meter_only_samples_the_selected_music_player():
    music = "AppleInc.AppleMusicWin_nzyj5cx40ttqa!App"
    sessions = []

    class Control:
        def __init__(self, pid, peak):
            self.pid = pid
            self.peak = peak

        def GetProcessId(self):
            return self.pid

        def QueryInterface(self, interface):
            if interface == "meter":
                return SimpleNamespace(GetPeakValue=lambda: self.peak)
            if interface == "mute":
                return SimpleNamespace(GetMute=lambda: False)
            return self

    sessions.extend((Control(1, 0.95), Control(2, 0.15), Control(3, 0.3)))
    volume = SimpleNamespace(GetMute=lambda: False)
    enumerator = SimpleNamespace(GetCount=lambda: len(sessions), GetSession=sessions.__getitem__)
    meter = OutputMeter.__new__(OutputMeter)
    meter.audio = SimpleNamespace(GetAudioSessionManager=lambda: SimpleNamespace(
        GetSessionEnumerator=lambda: enumerator
    ), GetSpeakers=lambda: SimpleNamespace(EndpointVolume=volume))
    meter.process = lambda pid: SimpleNamespace(name=lambda: ("chrome.exe", "AppleMusic.exe", "AMPLibraryAgent.exe")[pid-1])
    meter.session_control = "session"
    meter.interfaces = "meter", "mute"
    meter.error = OSError
    meter.process_error = LookupError
    meter.source, meter.sessions, meter.refresh_at = None, [], 0
    assert meter.read(1, music) == 0.3
    assert meter.read(1.1, "chrome.exe") == 0
    assert meter.read(1.2, "") == 0


def test_playback_motion_releases_immediately_when_music_session_ends():
    motion = PlaybackMotion()
    for frame in range(30):
        motion.step(frame / 50, 0.02, 0.5)
    assert motion.active
    amount, _ = motion.step(0.6, 0.02, 1.0, eligible=False)
    assert not motion.active and motion.note_started is None
    assert 0 < amount < 1


@pytest.mark.parametrize("starts_paused", [False, True])
def test_coverless_session_keeps_paused_progress_and_reports_failed_seek(monkeypatch, starts_paused):
    control = pytest.importorskip("winrt.windows.media.control")
    status = control.GlobalSystemMediaTransportControlsSessionPlaybackStatus

    async def run():
        watcher = MusicCover.__new__(MusicCover)
        watcher.track = watcher.song = watcher.timeline = watcher.seek_failure = None
        watcher.actions, watcher.playing = frozenset(), False
        watcher.stop, watcher.commands = Event(), SimpleQueue()
        phase = status.PAUSED if starts_paused else status.PLAYING

        async def props():
            return SimpleNamespace(playback_type=None, title="Track", artist="Artist", album_title="", thumbnail=None)

        previous_calls = []

        async def previous():
            previous_calls.append(True)
            return True

        async def reject(_):
            return False

        flags = SimpleNamespace(is_play_enabled=True, is_pause_enabled=True, is_previous_enabled=False,
                                is_next_enabled=False, is_playback_position_enabled=True)
        flags.is_previous_enabled = True
        session = SimpleNamespace(
            source_app_user_model_id="Spotify.exe", try_get_media_properties_async=props,
            try_change_playback_position_async=reject, try_skip_previous_async=previous,
            get_playback_info=lambda: SimpleNamespace(playback_status=phase, playback_rate=1.0, controls=flags),
            get_timeline_properties=lambda: SimpleNamespace(
                start_time=timedelta(), end_time=timedelta(seconds=120), position=timedelta(seconds=25),
                last_updated_time=datetime.now(timezone.utc),
            ),
        )

        async def request():
            return SimpleNamespace(get_current_session=lambda: session, get_sessions=lambda: [session])

        monkeypatch.setattr(control, "GlobalSystemMediaTransportControlsSessionManager",
                            SimpleNamespace(request_async=request))
        wake = MediaWakeup()
        tick = 0

        async def step():
            nonlocal tick, phase
            tick += 1
            if tick == 1:
                assert watcher.timeline and watcher.track is None
                if starts_paused:
                    assert watcher.timeline.position_at(10**9) == 25
                    assert not watcher.playing and watcher.song is None
                phase = status.PAUSED
            elif tick == 2:
                assert watcher.song is None and watcher.timeline.position_at(10**9) == 25
                watcher.command("previous", Song("Old song", "Artist", "", 120, 25, 0, source="Spotify.exe"))
                watcher.seek_to(watcher.timeline, 0.5)
            elif tick == 3:
                assert previous_calls == [] and watcher.seek_failure is None
            elif tick == 4:
                assert watcher.seek_failure[0] == watcher.timeline.identity
                assert watcher.timeline.position_at(10**9) == 25
                phase = status.PLAYING
            elif tick == 5:
                assert watcher.song is not None and watcher.song.rate > 0
                phase = status.STOPPED
            else:
                assert watcher.timeline is None
                watcher.stop.set()

        wake.wait = step
        await watcher.watch_sessions(wake)

    asyncio.run(run())


def test_blank_and_transparent_artwork_are_not_cached_as_real_covers():
    def encode(image):
        buffer = BytesIO()
        image.save(buffer, "PNG")
        return buffer.getvalue()

    assert decode_cover(encode(Image.new("RGB", (12, 12), "black"))) is None
    assert decode_cover(encode(Image.new("RGBA", (12, 12), (255, 40, 50, 0)))) is None
    cover = Image.new("RGB", (12, 12), "black")
    cover.putpixel((6, 6), (190, 120, 255))
    assert decode_cover(encode(cover)).size == (128, 128)


def test_expanded_face_transport_has_clear_spacing_and_uses_the_same_hit_targets():
    actions = {"previous", "toggle", "next"}
    for scale in (1, 1.25, 1.5, 2):
        art = Art(scale)
        size = (WIDTH * art.u, HEIGHT * art.u)
        outline = Image.new("L", size)
        ImageDraw.Draw(outline).polygon(art.outline(1), fill=255)
        slot = transport_cover(cover_placement(1, 1), 1, roomy=True)
        buttons = Image.new("RGBA", size)
        art.draw_transport(buttons, slot, True, actions, 1)
        assert ImageChops.subtract(buttons.getchannel("A"), outline).getbbox() is None
        previous, middle, following = transport_points(slot)
        assert previous[1] + previous[2] < middle[1] - middle[2]
        assert middle[1] + middle[2] < following[1] - following[2]
        assert following[1] + following[2] < WIDTH / 2 - 30
        for name, x, _ in transport_points(slot):
            assert transport_hit(slot, (x, slot.y), 1, actions) == name


def test_lyrics_can_keep_a_fixed_width_and_update_the_font():
    art = Art(1, True, True)
    before = art.lyric_width("文字")
    art.set_lyric_layout(260, 16)
    assert art.lyric_width("文字") > before
    bounds = []
    for text in ("short", "This line is too long to stay in the configured lyrics viewport " * 3):
        panel = Image.new("RGBA", (art.size[0] * art.u, art.height * art.u))
        art.draw_lyrics(panel, (text, "", ""), ("", ""), 1, 0.4, 1)
        bounds.append(panel.getbbox())
    assert all(right - left == 260 * art.u for left, _, right, _ in bounds)


def test_artwork_is_replaced_when_the_same_track_publishes_a_late_thumbnail(monkeypatch):
    control = pytest.importorskip("winrt.windows.media.control")
    status = control.GlobalSystemMediaTransportControlsSessionPlaybackStatus

    async def exercise():
        watcher = MusicCover.__new__(MusicCover)
        watcher.track = watcher.song = watcher.timeline = None
        watcher.commands, watcher.stop = SimpleQueue(), Event()
        flags = SimpleNamespace(is_pause_enabled=True, is_previous_enabled=False,
                                is_next_enabled=False, is_playback_position_enabled=False)
        initial = Image.new("RGB", (8, 8), "red")
        updated = Image.new("RGB", (8, 8), "blue")
        samples = iter((initial, updated, updated.copy()))

        async def props():
            return SimpleNamespace(playback_type=None, title="Track", artist="Artist", album_title="", thumbnail=True)

        async def read_art(_):
            return next(samples)

        session = SimpleNamespace(
            source_app_user_model_id="Spotify.exe", try_get_media_properties_async=props,
            get_playback_info=lambda: SimpleNamespace(playback_status=status.PLAYING, playback_rate=1, controls=flags),
            get_timeline_properties=lambda: SimpleNamespace(start_time=timedelta(), end_time=timedelta(seconds=100),
                position=timedelta(seconds=20), last_updated_time=datetime.now(timezone.utc)),
        )

        async def request():
            return SimpleNamespace(get_current_session=lambda: session, get_sessions=lambda: [session])

        monkeypatch.setattr(control, "GlobalSystemMediaTransportControlsSessionManager",
                            SimpleNamespace(request_async=request))
        monkeypatch.setattr(watcher, "read_art", read_art)
        ticks = iter((100.0, 101.0, 102.0))
        monkeypatch.setattr("desktop_pet.media_cover.time", SimpleNamespace(monotonic=lambda: next(ticks)))
        wake = MediaWakeup()
        seen = []

        async def step():
            seen.append(watcher.track)
            if len(seen) == 3:
                watcher.stop.set()

        wake.wait = step
        await watcher.watch_sessions(wake)
        assert seen[0].image is initial and seen[1].image is updated and seen[1] is seen[2]

    asyncio.run(exercise())


def test_large_artwork_is_rejected_before_conversion(monkeypatch):
    class LargeCover:
        size = (3200, 3200)

        def __enter__(self):
            return self

        def __exit__(self, *_):
            pass

        def convert(self, *_):
            pytest.fail("Oversized artwork reached pixel conversion")

    monkeypatch.setattr(Image, "open", lambda *_: LargeCover())
    assert decode_cover(b"sample") is None
