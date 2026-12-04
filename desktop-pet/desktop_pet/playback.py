"""读取音乐播放器的音频会话电平，并将电平映射为乐器动作。"""

import math
from collections import deque
from pathlib import PureWindowsPath

import numpy as np

PREVIEW_BPM = 100
TEMPO_SAMPLE_RATE = 40
TEMPO_WINDOW = 12
MIN_TEMPO_SECONDS = 6
NOTE_LIFETIME = 0.72


def estimate_bpm(peaks):
    """从均匀采样的音量峰值中寻找重复的起音间隔。"""
    levels = np.log1p(15 * np.asarray(peaks, dtype=float))
    onset = np.maximum(0, levels[2:] - levels[:-2])
    if len(onset) < TEMPO_SAMPLE_RATE * MIN_TEMPO_SECONDS - 2 or onset.std() < 0.035:
        return None
    onset -= onset.mean()
    # 只在合理的音乐速度区间找峰，并用相邻点细化到采样格之间。
    first = math.ceil(60 * TEMPO_SAMPLE_RATE / 190)
    last = math.floor(60 * TEMPO_SAMPLE_RATE / 60)
    correlations = {}
    for lag in range(first - 1, last + 2):
        previous, current = onset[:-lag], onset[lag:]
        norm = np.linalg.norm(previous) * np.linalg.norm(current)
        correlations[lag] = float(previous @ current / norm) if norm else 0
    candidates = [lag for lag in range(first, last + 1)
                  if correlations[lag] >= correlations[lag - 1]
                  and correlations[lag] >= correlations[lag + 1]]
    best_lag = max(candidates, key=correlations.get, default=None)
    strongest = correlations[best_lag] if best_lag is not None else 0
    if strongest < 0.28:
        return None
    # 相关性也会在两拍、三拍后出现。较短的整倍数候选仍足够强时，优先选单拍。
    lag = min(candidate for candidate in candidates if candidate == best_lag or (
        correlations[candidate] >= strongest * 0.75
        and any(abs(best_lag - multiple * candidate) <= 1.5 for multiple in (2, 3))
    ))
    left, center, right = (correlations[lag + offset] for offset in (-1, 0, 1))
    curvature = left - 2 * center + right
    correction = 0.5 * (left - right) / curvature if curvature < 0 else 0
    return 60 * TEMPO_SAMPLE_RATE / (lag + correction)


class TempoTracker:
    def __init__(self):
        self.peaks = deque(maxlen=TEMPO_SAMPLE_RATE * TEMPO_WINDOW)
        self.previous_time = self.next_sample = None
        self.previous_peak = 0
        self.estimate_after = 0
        self.candidate = self.bpm = None

    def sample(self, now, peak):
        if self.previous_time is None or now - self.previous_time > 0.4:
            self.peaks.clear()
            self.candidate = None
            self.previous_time = self.next_sample = now
            self.previous_peak = peak
        duration = now - self.previous_time
        while self.next_sample <= now:
            fraction = (self.next_sample - self.previous_time) / duration if duration > 0 else 1
            self.peaks.append(self.previous_peak + (peak - self.previous_peak) * fraction)
            self.next_sample += 1 / TEMPO_SAMPLE_RATE
        self.previous_time, self.previous_peak = now, peak
        if len(self.peaks) >= TEMPO_SAMPLE_RATE * MIN_TEMPO_SECONDS and now >= self.estimate_after:
            self.estimate_after = now + 1.1
            estimate = estimate_bpm(self.peaks)
            if estimate is not None and self.candidate is not None and abs(estimate - self.candidate) <= 5:
                self.bpm = (estimate + self.candidate) / 2
            self.candidate = estimate


def music_process_names(source):
    from .media_cover import MUSIC_PACKAGES, is_music_client

    if not is_music_client(source):
        return frozenset()
    package = source.casefold().partition("!")[0]
    for app in MUSIC_PACKAGES:
        if package == app or package.startswith(app + "_"):
            if app == "appleinc.applemusicwin":
                return frozenset(("applemusic", "amplibraryagent"))
            if app == "microsoft.zunemusic":
                return frozenset(("zunemusic", "music.ui", "microsoft.media.player"))
            return frozenset((app.rsplit(".", 1)[-1],))
    return frozenset((PureWindowsPath(package).stem,))


class OutputMeter:
    def __init__(self):
        from comtypes import COMError
        from psutil import Error, Process
        from pycaw.pycaw import AudioUtilities, IAudioMeterInformation, IAudioSessionControl2, ISimpleAudioVolume

        self.audio = AudioUtilities
        self.process = Process
        self.session_control = IAudioSessionControl2
        self.interfaces = IAudioMeterInformation, ISimpleAudioVolume
        self.error = COMError
        self.process_error = Error
        self.source = None
        self.volume = None
        self.sessions = []
        self.refresh_at = 0

    def read(self, now, source):
        if source != self.source:
            self.source = source
            self.refresh_at = 0
            self.sessions = []
        if not source:
            return 0.0
        if now >= self.refresh_at:
            self.refresh_at = now + 1
            self.sessions = []
            names = music_process_names(source)
            if not names:
                return 0.0
            try:
                manager = self.audio.GetAudioSessionManager()
                if manager is None:
                    return 0.0
                self.volume = self.audio.GetSpeakers().EndpointVolume
                enumerator = manager.GetSessionEnumerator()
                for index in range(enumerator.GetCount()):
                    try:
                        control = enumerator.GetSession(index).QueryInterface(self.session_control)
                        pid = control.GetProcessId()
                        if pid and PureWindowsPath(self.process(pid).name().casefold()).stem in names:
                            self.sessions.append(tuple(control.QueryInterface(interface) for interface in self.interfaces))
                    except (self.error, self.process_error):
                        continue
            except (self.error, OSError, AttributeError):
                return 0.0
        try:
            if self.sessions and not self.volume.GetMute():
                return max((float(meter.GetPeakValue()) for meter, volume in self.sessions if not volume.GetMute()),
                           default=0.0)
        except self.error:
            self.sessions = []
            self.refresh_at = 0
        return 0.0


class PlaybackMotion:
    def __init__(self):
        self.audible_since = self.last_audible = None
        self.active = False
        self.level = self.amount = self.phase = 0.0
        self.tempo = TempoTracker()
        self.strum_bpm = PREVIEW_BPM
        self.note_started = None
        self.recent_peak = self.previous_peak = 0.0

    def step(self, now, dt, peak, eligible=True):
        was_active = self.active
        if not eligible:
            peak = 0.0
            self.active = False
            self.audible_since = self.last_audible = self.note_started = None
        elif peak >= 0.012:
            if self.audible_since is None:
                self.audible_since = now
            self.last_audible = now
            if now - self.audible_since >= 0.22:
                self.active = True
        else:
            if self.last_audible is None or now - self.last_audible > 0.10:
                self.audible_since = None
            if self.last_audible is None or now - self.last_audible > 0.7:
                self.active = False
        # 音符响应新的重音，不由 BPM、拨弦相位或固定计时器循环触发。
        accent = peak >= max(0.08, 1.28 * self.recent_peak) and peak - self.previous_peak >= 0.025
        available = self.note_started is None or now - self.note_started >= NOTE_LIFETIME
        if self.active and (not was_active or (accent and available)):
            self.note_started = now
        self.recent_peak = max(peak, self.recent_peak * math.exp(-dt / 5.5))
        self.previous_peak = peak
        if self.last_audible is not None and now - self.last_audible < 2.5:
            self.tempo.sample(now, peak)
        elif self.tempo.previous_time is not None:
            self.tempo = TempoTracker()
        # 快起慢落，跟随强弱。短暂提示音和音符间的停顿不使表情频繁跳进跳出。
        target = min(1, math.sqrt(max(0, peak) * 2))
        self.level += (target - self.level) * (1 - math.exp(-dt * (22 if target > self.level else 8)))
        self.amount += (float(self.active) - self.amount) * (1 - math.exp(-dt * (7 if self.active else 10)))
        bpm = self.tempo.bpm if self.tempo.bpm is not None else PREVIEW_BPM
        self.strum_bpm += (bpm - self.strum_bpm) * (1 - math.exp(-dt * 3))
        self.phase = (self.phase + dt * self.strum_bpm / 60 * math.tau) % math.tau
        return self.amount, math.sin(self.phase) * self.level
