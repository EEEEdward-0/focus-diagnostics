"""从本机 Windows 媒体会话读取正在播放的音乐客户端封面。"""

import asyncio
import ctypes
import math
import os
import re
import subprocess
import time
from ctypes import wintypes as win
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from io import BytesIO
from pathlib import PureWindowsPath
from queue import Empty, SimpleQueue
from threading import Event, Thread

from PIL import Image, ImageOps, UnidentifiedImageError

MUSIC_PACKAGES = (
    "appleinc.applemusicwin",
    "spotifyab.spotifymusic",
    "microsoft.zunemusic",
    "netease.cloudmusic",
    "tencent.qqmusic",
    "amazonmobilellc.amazonmusic",
)
MUSIC_EXECUTABLES = frozenset((
    "aimp", "amazon music", "amazonmusic", "applemusic", "cloudmusic", "deezer",
    "foobar2000", "itunes", "kuwo", "kugou", "musicbee", "qqmusic", "spotify", "tidal",
))
MAX_COVER_BYTES = 5 * 1024 * 1024
MAX_COVER_EDGE = 4096
MAX_COVER_PIXELS = 2048 ** 2
PILL_HEIGHT = 40


def is_music_client(source):
    package = source.casefold().partition("!")[0]
    return (
        any(package == app or package.startswith(app + "_") for app in MUSIC_PACKAGES)
        or PureWindowsPath(package).stem in MUSIC_EXECUTABLES
    )


@dataclass(frozen=True)
class TrackCover:
    source: str
    image: Image.Image


@dataclass(frozen=True)
class Song:
    title: str
    artist: str
    album: str
    duration: float
    position: float
    sampled_at: float
    rate: float = 1.0
    source: str = ""

    @property
    def identity(self):
        return self.source, self.title, self.artist, self.album

    def position_at(self, now):
        position = self.position + max(0, now - self.sampled_at) * self.rate
        return max(0, min(self.duration, position))

    def fraction(self, now):
        return self.position_at(now) / self.duration if self.duration > 0 else None


class PlaybackClock:
    def __init__(self):
        self.key = None
        self.position = self.sampled_at = 0.0
        self.rate = 1.0
        self.last_sample = None

    def update(self, key, reported, now, playback_rate, sample_position=None):
        estimated = self.position + max(0, now - self.sampled_at) * self.rate
        sample = (sample_position, playback_rate)
        if key == self.key and sample_position is not None and sample == self.last_sample:
            # 同一个整秒位置可以被轮询或通知多次，只用它校准一次。
            return estimated, max(0, self.rate)
        self.last_sample = sample
        error = reported - estimated
        if key != self.key or abs(error) > 1.5:
            self.position = reported
            self.rate = playback_rate
        else:
            # SMTC 源可能只提供整秒读数。小误差通过调整速率逐步收敛，避免高亮反跳。
            self.position = estimated
            self.rate = playback_rate + max(-0.12, min(0.12, error * 0.25))
        self.key, self.sampled_at = key, now
        return self.position, max(0, self.rate)


class MediaWakeup:
    def __init__(self):
        self.loop = asyncio.get_running_loop()
        self.changed = asyncio.Event()
        self.session = None
        self.subscriptions = []

    def notify(self, *_):
        if not self.loop.is_closed():
            try:
                self.loop.call_soon_threadsafe(self.changed.set)
            except RuntimeError:
                pass

    def bind(self, session):
        if session == self.session:
            return
        for remove, token in self.subscriptions:
            try:
                remove(token)
            except (OSError, RuntimeError):
                pass
        self.subscriptions.clear()
        self.session = session
        if session is not None:
            for name in ("timeline_properties_changed", "playback_info_changed", "media_properties_changed"):
                add = getattr(session, f"add_{name}", None)
                if add is not None:
                    try:
                        token = add(self.notify)
                    except (OSError, RuntimeError):
                        continue
                    self.subscriptions.append((getattr(session, f"remove_{name}"), token))

    async def wait(self):
        try:
            await asyncio.wait_for(self.changed.wait(), timeout=0.25)
        except asyncio.TimeoutError:
            pass
        finally:
            self.changed.clear()


def song_metadata(source, artist, album):
    if not album and source.casefold().startswith("appleinc.applemusic"):
        name, separator, release = artist.partition(" — ")
        if separator and name.strip() and release.strip():
            return name.strip(), release.strip()
    return artist, album


@dataclass(frozen=True)
class CoverPlacement:
    x: float
    y: float
    diameter: float
    opacity: float
    inset: bool
    roomy: bool = False

    def hit(self, point):
        return self.opacity >= 0.65 and math.dist((self.x, self.y), point) <= self.diameter / 2


def transport_points(slot, progress=1.0):
    distance, radius = (22, 9) if slot.roomy else (19, 7) if slot.inset else (slot.diameter / 2 + 12, 10)
    spread = distance * (1 - (1 - progress) ** 3)
    return (("previous", slot.x - spread, radius), ("toggle", slot.x, slot.diameter * 0.32),
            ("next", slot.x + spread, radius))


def transport_cover(slot, progress, roomy=False):
    if progress <= 0:
        return slot
    roomy = roomy and slot.inset
    displacement = (68 if roomy else 56) - slot.x if slot.inset else 25
    weight = 1 - (1 - progress) ** 3
    lift = 4 * weight if slot.inset and not roomy else 0
    return replace(slot, x=slot.x + displacement * weight, y=slot.y - lift, roomy=roomy)


def transport_hit(slot, point, progress, actions):
    if slot is None or slot.opacity < 0.65:
        return None
    if progress >= 0.5:
        for action, x, radius in transport_points(slot, progress):
            if action in actions or (action in ("previous", "next") and "seek" in actions):
                if math.dist((x, slot.y), point) <= radius:
                    return action
    return "open" if slot.hit(point) else None


def cover_placement(reveal, progress):
    # 弹出时从药丸内向右移动，略微超出终点再回弹。
    t = max(0, min(1, progress))
    spring = 1 + 2.6 * (t - 1) ** 3 + 1.6 * (t - 1) ** 2
    if reveal < 0.48:
        tuck = reveal / 0.48
        return CoverPlacement(210 + PILL_HEIGHT / 2 - 32 * (1 - spring) - 10 * tuck, 24 - 6 * reveal,
                              PILL_HEIGHT * (0.74 + 0.26 * min(1, spring)) * (1 - 0.28 * tuck),
                              min(1, 1.8 * t) * (1 - tuck), False)
    # 先把外侧徽标收回，再在刘海左槽内显现，避免横穿表情。
    insert = max(0, (reveal - 0.58) / 0.42)
    return CoverPlacement(69 - 9 * (1 - insert) - 12 * (1 - spring), 24 - 6 * reveal,
                          28 * (0.8 + 0.2 * insert), min(1, 1.8 * t) * insert, True)


def find_music_window(source):
    """优先寻找与媒体会话同源的现有窗口。"""
    user, kernel = ctypes.WinDLL("user32"), ctypes.WinDLL("kernel32")
    target = source.casefold()
    executable = PureWindowsPath(target).stem
    found = []

    def bind(lib, name, args, result):
        fn = getattr(lib, name)
        fn.argtypes, fn.restype = args, result
        return fn

    visible = bind(user, "IsWindowVisible", [win.HWND], win.BOOL)
    title_length = bind(user, "GetWindowTextLengthW", [win.HWND], ctypes.c_int)
    process_id = bind(user, "GetWindowThreadProcessId", [win.HWND, ctypes.POINTER(win.DWORD)], win.DWORD)
    open_process = bind(kernel, "OpenProcess", [win.DWORD, win.BOOL, win.DWORD], win.HANDLE)
    close = bind(kernel, "CloseHandle", [win.HANDLE], win.BOOL)
    app_id = bind(kernel, "GetApplicationUserModelId",
                  [win.HANDLE, ctypes.POINTER(win.UINT), win.LPWSTR], win.LONG)
    image_path = bind(kernel, "QueryFullProcessImageNameW",
                      [win.HANDLE, win.DWORD, win.LPWSTR, ctypes.POINTER(win.DWORD)], win.BOOL)
    callback_type = ctypes.WINFUNCTYPE(win.BOOL, win.HWND, win.LPARAM)
    enumerate_windows = bind(user, "EnumWindows", [callback_type, win.LPARAM], win.BOOL)

    @callback_type
    def pick(hwnd, _):
        if not visible(hwnd) or not title_length(hwnd):
            return True
        pid = win.DWORD()
        process_id(hwnd, ctypes.byref(pid))
        process = open_process(0x1000, False, pid.value)
        if not process:
            return True
        try:
            text = ctypes.create_unicode_buffer(512)
            size = win.UINT(len(text))
            if app_id(process, ctypes.byref(size), text) == 0 and text.value.casefold() == target:
                found.append(hwnd)
                return False
            if "!" not in target:
                size = win.DWORD(len(text))
                if image_path(process, 0, text, ctypes.byref(size)) and (
                    PureWindowsPath(text.value.casefold()).stem == executable
                ):
                    found.append(hwnd)
                    return False
            return True
        finally:
            close(process)

    enumerate_windows(pick, 0)
    return found[0] if found else None


def open_music_client(source):
    if not is_music_client(source):
        return False
    hwnd = find_music_window(source)
    if hwnd:
        user = ctypes.WinDLL("user32")
        user.IsIconic.argtypes = [win.HWND]
        user.ShowWindowAsync.argtypes = [win.HWND, ctypes.c_int]
        user.SetForegroundWindow.argtypes = [win.HWND]
        if user.IsIconic(hwnd):
            user.ShowWindowAsync(hwnd, 9)
        if user.SetForegroundWindow(hwnd):
            return True
    # 打包客户端可由 Windows 根据原始应用标识打开或恢复。
    if re.fullmatch(r"[a-zA-Z0-9_.-]+![a-zA-Z0-9_.-]+", source):
        try:
            explorer = os.path.join(os.environ["SystemRoot"], "explorer.exe")
            subprocess.Popen([explorer, f"shell:AppsFolder\\{source}"])
        except (KeyError, OSError):
            return False
        return True
    return False


def has_apple_seek(source):
    return source.casefold().startswith("appleinc.applemusic")


def seek_apple_position(source, fraction=None, delta=0):
    from comtypes import CoInitialize, COMError, CoUninitialize
    from comtypes.client import CreateObject, GetModule

    hwnd = find_music_window(source)
    if not hwnd:
        return False
    CoInitialize()
    try:
        uia = GetModule("UIAutomationCore.dll")
        automation = CreateObject(uia.CUIAutomation, interface=uia.IUIAutomation)
        root = automation.ElementFromHandle(hwnd)
        condition = automation.CreatePropertyCondition(uia.UIA_AutomationIdPropertyId, "LCDScrubber")
        slider = root.FindFirst(uia.TreeScope_Descendants, condition)
        if not slider:
            return False
        pattern = slider.GetCurrentPattern(uia.UIA_RangeValuePatternId)
        if not pattern:
            return False
        range_value = pattern.QueryInterface(uia.IUIAutomationRangeValuePattern)
        lower, upper = range_value.CurrentMinimum, range_value.CurrentMaximum
        if range_value.CurrentIsReadOnly or upper <= lower:
            return False
        target = range_value.CurrentValue + delta if fraction is None else lower + fraction * (upper - lower)
        range_value.SetValue(min(upper, max(lower, target)))
        return True
    except (COMError, OSError):
        return False
    finally:
        CoUninitialize()


def decode_cover(data):
    if not 0 < len(data) <= MAX_COVER_BYTES:
        return None
    try:
        with Image.open(BytesIO(data)) as image:
            width, height = image.size
            if not (0 < width <= MAX_COVER_EDGE and 0 < height <= MAX_COVER_EDGE
                    and width * height <= MAX_COVER_PIXELS):
                return None
            tile = ImageOps.fit(image.convert("RGBA"), (128, 128), Image.Resampling.LANCZOS)
        visible = tile.getchannel("A")
        if not visible.getbbox():
            return None
        rgb = tile.convert("RGB")
        # Apple Music can briefly publish a blank thumbnail while the actual artwork loads.
        if max(high for _, high in rgb.getextrema()) <= 3:
            return None
        return rgb
    except (UnidentifiedImageError, OSError, Image.DecompressionBombError):
        return None


class MusicCover:
    def __init__(self):
        self.track = None
        self.song = None
        self.timeline = None
        self.playing = False
        self.actions = frozenset()
        self.seek_failure = None
        self.commands = SimpleQueue()
        self.stop = Event()
        self.worker = Thread(target=self.run, name="music-cover", daemon=True)
        self.worker.start()

    def close(self):
        self.stop.set()

    def command(self, action, song):
        self.commands.put((action, song.source, (song.identity, None)))

    def seek_to(self, song, fraction):
        if "position" in self.actions and song.duration > 0 and math.isfinite(fraction):
            self.seek_failure = None
            self.commands.put(("position", song.source, (song.identity, max(0, min(1, fraction)))))

    @staticmethod
    async def apply_command(session, action, paused, fraction=None):
        if action == "toggle":
            return await (session.try_play_async() if paused else session.try_pause_async())
        if action == "previous":
            return await session.try_skip_previous_async()
        if action == "next":
            return await session.try_skip_next_async()
        timeline = session.get_timeline_properties()
        start, end = timeline.start_time.total_seconds(), timeline.end_time.total_seconds()
        if action == "position":
            if fraction is None or end <= start:
                return False
            position = start + fraction * (end - start)
        else:
            position = timeline.position.total_seconds() + (-5 if action == "rewind" else 5)
        position = min(end, max(start, position))
        return await session.try_change_playback_position_async(round(position * 10_000_000))

    def run(self):
        try:
            asyncio.run(self.watch())
        except (ImportError, OSError, RuntimeError, asyncio.TimeoutError):
            self.track = None
            self.song = self.timeline = None

    async def watch(self):
        wakeup = MediaWakeup()
        try:
            await self.watch_sessions(wakeup)
        finally:
            wakeup.bind(None)

    async def watch_sessions(self, wakeup):
        from winrt.windows.media import MediaPlaybackType
        from winrt.windows.media.control import (
            GlobalSystemMediaTransportControlsSessionManager as Manager,
        )
        from winrt.windows.media.control import (
            GlobalSystemMediaTransportControlsSessionPlaybackStatus as Status,
        )

        manager = None
        cached_key, cached_track = None, None
        art_retry_at = 0.0
        art_settle_at = 0.0
        clock = PlaybackClock()
        connected = False
        failures = 0
        while not self.stop.is_set():
            playing = None
            try:
                if manager is None:
                    manager = await asyncio.wait_for(Manager.request_async(), timeout=4)
                current = manager.get_current_session()
                sessions = ([current] if current is not None else []) + list(manager.get_sessions())
                playing = next((
                    session for session in sessions
                    if is_music_client(session.source_app_user_model_id)
                    and session.get_playback_info().playback_status == Status.PLAYING
                ), None)
                if playing is None and wakeup.session is not None:
                    playing = next((session for session in sessions
                                    if session == wakeup.session
                                    and session.get_playback_info().playback_status == Status.PAUSED), None)
                if (playing is None and current is not None and is_music_client(current.source_app_user_model_id)
                        and current.get_playback_info().playback_status == Status.PAUSED):
                    playing = current
                wakeup.bind(playing)
                if playing is None:
                    self.track = None
                    self.song = self.timeline = None
                    self.actions = frozenset()
                    self.playing = False
                    clock.key = None
                    if connected:
                        manager = None
                        cached_key, cached_track = None, None
                        connected = False
                else:
                    connected = True
                    info = playing.get_playback_info()
                    paused = info.playback_status == Status.PAUSED
                    flags = info.controls
                    self.playing = not paused
                    self.actions = frozenset(action for action, enabled in (
                        ("toggle", flags.is_play_enabled if paused else flags.is_pause_enabled),
                        ("previous", flags.is_previous_enabled), ("next", flags.is_next_enabled),
                        ("seek", flags.is_playback_position_enabled or has_apple_seek(playing.source_app_user_model_id)),
                        ("position", flags.is_playback_position_enabled or has_apple_seek(playing.source_app_user_model_id)),
                    ) if enabled)
                    props = await asyncio.wait_for(playing.try_get_media_properties_async(), timeout=2)
                    source = playing.source_app_user_model_id
                    artist, album = song_metadata(source, props.artist, props.album_title)
                    try:
                        action, command_source, seek = self.commands.get_nowait()
                    except Empty:
                        pass
                    else:
                        identity, fraction = seek
                        if (command_source == source and identity == (source, props.title, artist, album)
                                and props.playback_type not in (MediaPlaybackType.VIDEO, MediaPlaybackType.IMAGE)):
                            try:
                                if action in ("position", "rewind", "forward"):
                                    if flags.is_playback_position_enabled:
                                        moved = await asyncio.wait_for(
                                            self.apply_command(playing, action, paused, fraction), timeout=1,
                                        )
                                    elif has_apple_seek(source):
                                        delta = {"rewind": -5, "forward": 5}.get(action, 0)
                                        moved = await asyncio.to_thread(seek_apple_position, source, fraction, delta)
                                    else:
                                        moved = False
                                    if moved:
                                        self.seek_failure = None
                                        clock.key = None
                                    elif action == "position":
                                        self.seek_failure = identity, time.monotonic() + 2.5
                                elif action in self.actions:
                                    await asyncio.wait_for(self.apply_command(playing, action, paused), timeout=1)
                            except (OSError, RuntimeError, asyncio.TimeoutError):
                                if action == "position":
                                    self.seek_failure = identity, time.monotonic() + 2.5
                    if props.playback_type in (MediaPlaybackType.VIDEO, MediaPlaybackType.IMAGE):
                        self.track = None
                        self.song = self.timeline = None
                        clock.key = None
                    else:
                        timeline = playing.get_timeline_properties()
                        updated = timeline.last_updated_time
                        lag = max(0, (datetime.now(updated.tzinfo or timezone.utc)
                                     - updated.replace(tzinfo=updated.tzinfo or timezone.utc)).total_seconds())
                        duration = (timeline.end_time - timeline.start_time).total_seconds()
                        position = (timeline.position - timeline.start_time).total_seconds()
                        key = (playing.source_app_user_model_id, props.title, props.artist, props.album_title)
                        sampled_at = time.monotonic()
                        rate = info.playback_rate or 1.0
                        if paused:
                            clock.key = None
                            position, rate = max(0, position), 0
                        else:
                            position, rate = clock.update(key, max(0, position + lag * rate), sampled_at,
                                                          rate, sample_position=position)
                        self.timeline = Song(
                            props.title, artist, album, duration,
                            min(duration, position) if duration > 0 else 0, sampled_at, rate, source,
                        )
                        self.song = None if paused else self.timeline
                        if key != cached_key:
                            cached_key, cached_track = key, None
                            art_retry_at = 0.0
                            art_settle_at = sampled_at + 4.0
                            self.track = None
                        if sampled_at >= art_retry_at:
                            art_retry_at = sampled_at + (0.6 if sampled_at < art_settle_at else 4.0)
                            try:
                                image = await asyncio.wait_for(self.read_art(props.thumbnail), timeout=2)
                            except (OSError, RuntimeError, asyncio.TimeoutError):
                                image = None
                            if image is not None and (
                                cached_track is None or image.tobytes() != cached_track.image.tobytes()
                            ):
                                cached_track = TrackCover(source, image)
                        self.track = cached_track
                failures = 0
            except (OSError, RuntimeError, asyncio.TimeoutError):
                self.track = None
                self.song = self.timeline = None
                self.actions = frozenset()
                self.playing = False
                clock.key = None
                failures += 1
                if failures >= 2:
                    manager = None
                    cached_key, cached_track = None, None
                    connected = False
                    failures = 0
            if playing is None:
                while True:
                    try:
                        self.commands.get_nowait()
                    except Empty:
                        break
            await wakeup.wait()

    @staticmethod
    async def read_art(thumbnail):
        if thumbnail is None:
            return None
        from winrt.windows.storage.streams import Buffer, InputStreamOptions

        stream = await thumbnail.open_read_async()
        try:
            count = stream.size
            if not 0 < count <= MAX_COVER_BYTES:
                return None
            data = await stream.read_async(Buffer(count), count, InputStreamOptions.NONE)
        finally:
            stream.close()
        return decode_cover(bytes(data))
