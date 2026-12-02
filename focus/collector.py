import ctypes
import math
import msvcrt
import time
from collections import Counter
from ctypes import wintypes
from hashlib import blake2b
from secrets import token_bytes
from threading import Lock

import psutil
from pynput import keyboard, mouse

from .activity_evidence import PageHistory, ScrollMinute
from .app_roles import COMMUNICATION, ENTERTAINMENT, PRODUCTIVITY
from .context import MIN_SOURCE_COVERAGE, ContextSampler, save_minute_signals
from .experiment import consider_live, notify
from .features import calendar
from .store import database, save_raw

CATEGORIES = {
    "ide": {"code", "code - insiders", "devenv", "pycharm64", "idea64", "cursor", "windowsterminal"},
    "browser": {"chrome", "msedge", "firefox", "brave", "opera"},
    "im": COMMUNICATION,
    "media": {"vlc", "spotify", "potplayer64", "mpv"},
    "system": {"explorer", "searchhost", "startmenuexperiencehost", "applicationframehost"},
}
SAFE_PROCESSES = {name: group for group, names in CATEGORIES.items() for name in names}
TAGGED_PROCESSES = PRODUCTIVITY | ENTERTAINMENT | COMMUNICATION
INACTIVE = {"logonui", "lockapp", "scrnsave"}
INTERVAL = 0.25


class LastInput(ctypes.Structure):
    _fields_ = [("size", wintypes.UINT), ("tick", wintypes.DWORD)]


def windows_api():
    user = ctypes.WinDLL("user32", use_last_error=True)
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    user.GetForegroundWindow.restype = wintypes.HWND
    user.GetWindowThreadProcessId.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.DWORD)]
    user.GetWindowTextW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
    user.GetWindowTextW.restype = ctypes.c_int
    user.GetLastInputInfo.argtypes = [ctypes.POINTER(LastInput)]
    kernel.GetTickCount.restype = wintypes.DWORD
    return user, kernel


def foreground(user):
    # 窗口句柄、PID 和启动时间只用于内存中的切换比较。
    hwnd = user.GetForegroundWindow()
    pid = wintypes.DWORD()
    if not hwnd or not user.GetWindowThreadProcessId(hwnd, ctypes.byref(pid)):
        return None, "inactive", "system"
    try:
        fields = psutil.Process(pid.value).as_dict(attrs=("name", "create_time"), ad_value=None)
    except psutil.Error:
        return None, "other", "other"
    executable = (fields["name"] or "").casefold()
    name = executable.removesuffix(".exe")
    if name in INACTIVE or executable.endswith(".scr"):
        return None, "inactive", "system"
    if fields["create_time"] is None:
        return None, "other", "other"
    taggable = name in SAFE_PROCESSES or name in TAGGED_PROCESSES
    fallback = "media" if name in ENTERTAINMENT else "other"
    return (hwnd, pid.value, fields["create_time"]), name if taggable else "other", SAFE_PROCESSES.get(name, fallback)


def browser_page(user, hwnd, secret):
    title = ctypes.create_unicode_buffer(1024)
    length = user.GetWindowTextW(hwnd, title, len(title))
    if 0 < length < len(title) - 1 and user.GetForegroundWindow() == hwnd:
        return blake2b(title.value.encode("utf-8", errors="surrogatepass"), key=secret, digest_size=16).digest()
    return None


def collect(path, duration=None, experiment=False):
    # 同一数据库只允许一个采集器写入分钟计数，文件句柄关闭时释放锁。
    lock_path = path.with_suffix(path.suffix + ".collector.lock")
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    with lock_path.open("a+b") as handle:
        handle.seek(0)
        try:
            msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
        except OSError as exc:
            raise ValueError("This database already has a collector.") from exc
        run_collector(path, duration, experiment)


def run_collector(path, duration, experiment):
    user, kernel = windows_api()
    counts = Counter()
    scroll_minutes = {}
    lock = Lock()

    def count(kind):
        # 键鼠回调和前台采样循环分别运行，按事件发生的分钟归桶。
        ts = int(time.time() // 60) * 60
        with lock:
            counts[ts, kind] += 1

    def scroll(_x, _y, _dx, dy, injected=False):
        if dy and not injected:
            wall_time = time.time()
            minute = int(wall_time // 60) * 60
            with lock:
                if minute not in scroll_minutes:
                    scroll_minutes[minute] = ScrollMinute()
                scroll_minutes[minute].observe(time.monotonic(), 1 if dy > 0 else -1)

    def flush(ts, samples, switches, active, attempts, observations, events, context, pages):
        date, minute = calendar(ts)
        (process, category), _ = samples.most_common(1)[0]
        with lock:
            inputs = [counts.pop((ts, key), 0) for key in ("key", "move", "click")]
            wheel = scroll_minutes.pop(ts, ScrollMinute())
            for minute in list(scroll_minutes):
                if minute < ts:
                    del scroll_minutes[minute]
            for key in list(counts):
                if key[0] < ts:
                    del counts[key]
        seconds = min(60, math.floor(active + 0.5))
        with database(path) as conn:
            save_raw(conn, [(ts, date, minute, process, category, *switches,
                            *inputs, seconds, int(seconds < 5), int(time.time()))])
            events["keyboard"], events["pointer"] = inputs[0], inputs[1] + inputs[2]
            save_minute_signals(conn, ts, attempts, observations, events, context)
            page_values = (pages["changes"], pages["returns"]) if (
                category == "browser" and pages["seen"] >= MIN_SOURCE_COVERAGE * attempts
            ) else (None, None)
            wheel_values = wheel.summary() if observations["pointer"] >= MIN_SOURCE_COVERAGE * attempts else (None,) * 3
            conn.execute("INSERT OR IGNORE INTO minute_activity_evidence VALUES (?,?,?,?,?,?)",
                         (ts, *page_values, *wheel_values))
            alert = consider_live(conn, ts) if experiment else None
        if alert:
            notify(path, alert)

    end = time.monotonic() + duration if duration is not None else math.inf
    ts = None
    previous = None
    samples = Counter()
    switches = [0, 0]
    active = 0.0
    complete = False
    context_sampler = ContextSampler()
    pages, history, page_secret = Counter(), PageHistory(), token_bytes(32)
    runtime_at = 0
    last_window = last_input_active = None
    attempts = 0
    observations, events, context_seconds = Counter(), Counter(), Counter()
    last_tick = time.monotonic()
    keys = keyboard.Listener(on_press=lambda _key, injected=False: count("key") if not injected else None)
    pointer = mouse.Listener(
        on_move=lambda _x, _y, injected=False: count("move") if not injected else None,
        on_click=lambda _x, _y, _button, pressed, injected=False: (
            count("click") if pressed and not injected else None
        ),
        on_scroll=scroll,
    )
    print("Collecting aggregate counts locally. Press Ctrl+C to stop.", flush=True)
    try:
        for listener in (keys, pointer):
            try:
                listener.start()
            except (OSError, RuntimeError):
                pass  # 来源故障会写入独立心跳，其他采集源继续运行。
        while time.monotonic() < end:
            wall_time = time.time()
            current = int(wall_time // 60) * 60
            now = time.monotonic()
            elapsed = min(now - last_tick, INTERVAL * 2)
            last_tick = now
            if current != ts:
                # 只写入从分钟边界开始连续观测的整分钟，跳过启动残段和休眠跳时。
                if complete and samples and current == ts + 60:
                    flush(ts, samples, switches, active, attempts, observations, events, context_seconds, pages)
                else:
                    previous = None
                    last_window = last_input_active = None
                    history.observe(None)
                complete = ts is not None and current == ts + 60
                ts = current
                samples, switches, active = Counter(), [0, 0], 0.0
                attempts = 0
                observations, events, context_seconds = Counter(), Counter(), Counter()
                pages = Counter()
            if now >= runtime_at:
                with database(path) as conn:
                    conn.execute("INSERT OR REPLACE INTO collector_runtime VALUES (1,?)", (wall_time,))
                runtime_at = now + 1
            hwnd, process, category = foreground(user)
            last_input = LastInput(ctypes.sizeof(LastInput), 0)
            # 使用无符号差值处理 Windows 的 32 位毫秒计数回绕。
            input_known = bool(user.GetLastInputInfo(ctypes.byref(last_input)))
            recently_active = (
                input_known
                and (kernel.GetTickCount() - last_input.tick) % (2**32) < 60_000
            )
            attempts += 1
            observations["window"] += hwnd is not None
            observations["keyboard"] += keys.is_alive()
            observations["pointer"] += pointer.is_alive()
            observations["input_status"] += input_known
            events["window"] += last_window is not None and hwnd is not None and hwnd != last_window
            events["input_status"] += input_known and last_input_active is not None and recently_active != last_input_active
            if hwnd != last_window:
                history.observe(None)
            page = browser_page(user, hwnd[0], page_secret) if hwnd and category == "browser" else None
            changed, returned = history.observe(page)
            pages.update(seen=int(page is not None), changes=changed, returns=returned)
            last_window, last_input_active = hwnd, recently_active if input_known else None
            context_seconds[context_sampler.sample(now, hwnd)] += elapsed
            if hwnd and recently_active:
                active += elapsed
                samples[process, category] += 1
                if previous and hwnd != previous[0]:
                    switches[0] += 1
                    switches[1] += category != previous[1]
                previous = (hwnd, category)
            else:
                if not samples or all(name == "inactive" for name, _ in samples):
                    samples["inactive", "system"] += 1
                previous = None
            time.sleep(INTERVAL)
    except KeyboardInterrupt:
        pass
    finally:
        keys.stop()
        pointer.stop()
