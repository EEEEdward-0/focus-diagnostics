"""从本机 Windows 媒体会话读取正在播放的音乐客户端封面。"""

import asyncio
import ctypes
import math
import os
import re
import subprocess
from ctypes import wintypes as win
from dataclasses import dataclass
from io import BytesIO
from pathlib import PureWindowsPath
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
class CoverPlacement:
    x: float
    y: float
    diameter: float
    opacity: float
    inset: bool

    def hit(self, point):
        return self.opacity >= 0.65 and math.dist((self.x, self.y), point) <= self.diameter / 2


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


class MusicCover:
    def __init__(self):
        self.track = None
        self.stop = Event()
        self.worker = Thread(target=self.run, name="music-cover", daemon=True)
        self.worker.start()

    def close(self):
        self.stop.set()

    def run(self):
        try:
            asyncio.run(self.watch())
        except (ImportError, OSError, RuntimeError, asyncio.TimeoutError):
            self.track = None

    async def watch(self):
        from winrt.windows.media import MediaPlaybackType
        from winrt.windows.media.control import (
            GlobalSystemMediaTransportControlsSessionManager as Manager,
        )
        from winrt.windows.media.control import (
            GlobalSystemMediaTransportControlsSessionPlaybackStatus as Status,
        )

        manager = await asyncio.wait_for(Manager.request_async(), timeout=4)
        cached_key, cached_track = None, None
        while not self.stop.is_set():
            try:
                current = manager.get_current_session()
                sessions = ([current] if current is not None else []) + list(manager.get_sessions())
                playing = next((
                    session for session in sessions
                    if is_music_client(session.source_app_user_model_id)
                    and session.get_playback_info().playback_status == Status.PLAYING
                ), None)
                if playing is None:
                    self.track = None
                else:
                    props = await asyncio.wait_for(playing.try_get_media_properties_async(), timeout=2)
                    if props.playback_type in (MediaPlaybackType.VIDEO, MediaPlaybackType.IMAGE):
                        self.track = None
                    else:
                        key = (playing.source_app_user_model_id, props.title, props.artist, props.album_title)
                        if key != cached_key:
                            image = await asyncio.wait_for(self.read_art(props.thumbnail), timeout=2)
                            cached_track = TrackCover(playing.source_app_user_model_id, image) if image else None
                            cached_key = key if cached_track is not None else None
                        self.track = cached_track
            except (OSError, RuntimeError, asyncio.TimeoutError):
                self.track = None
            await asyncio.sleep(0.65)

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
        try:
            with Image.open(BytesIO(bytes(data))) as image:
                return ImageOps.fit(image.convert("RGB"), (128, 128), Image.Resampling.LANCZOS)
        except (UnidentifiedImageError, OSError, Image.DecompressionBombError):
            return None
