"""生成可复现的合成行为数据，情境和状态标签单独存储。"""

from datetime import datetime, timedelta

import numpy as np

from .features import calendar

# 每个情境指定状态、应用组合和大致行为强度。观测根据会话节奏随机变化。
# 指标顺序为每分钟切窗均值、跨类别切换比例、键盘、移动、点击、活跃秒。
PROFILES = {
    "coding": ("deep_focus", ("ide", "browser"), (1.3, 0.18, 29, 14, 3, 53)),
    "writing": ("deep_focus", ("other", "browser"), (0.9, 0.25, 36, 11, 3, 50)),
    "quiet_reading": ("deep_focus", ("browser", "other"), (0.3, 0.12, 0.6, 2, 0.5, 23)),
    "purposeful_lookup": ("deep_focus", ("ide", "browser", "other"), (4.8, 0.62, 11, 22, 7, 49)),
    "scheduled_collaboration": ("deep_focus", ("im", "browser", "other"), (2.5, 0.44, 9, 16, 4, 39)),
    "cross_app_distraction": ("fragmented_switch", ("browser", "im", "media"), (6.4, 0.72, 7, 23, 8, 45)),
    "single_app_distraction": ("fragmented_switch", ("browser",), (6.2, 0, 5, 21, 8, 45)),
    "notification_chasing": ("fragmented_switch", ("im", "browser", "ide"), (3.8, 0.51, 12, 19, 6, 43)),
    "quiet_drift": ("fatigue_drift", ("browser", "other"), (0.5, 0.10, 0.8, 2.5, 0.7, 22)),
    "passive_scrolling": ("fatigue_drift", ("browser", "media"), (1.2, 0.27, 1.7, 15, 3, 32)),
    "low_energy_work": ("fatigue_drift", ("ide", "other"), (1.5, 0.21, 8, 7, 2, 27)),
    "away": ("idle", ("system",), (0, 0, 0, 0, 0, 0)),
}
PROCESS = {
    "ide": ("code", "devenv"), "browser": ("chrome", "firefox", "msedge"),
    "im": ("wechat", "slack"), "media": ("spotify", "vlc"), "other": ("other",),
    "system": ("inactive",),
}
CORPUS_DAYS = 64
CORPUS_SEED = 610930
YEAR_DAYS = 365
YEAR_MINUTES = YEAR_DAYS * 24 * 60


def large_corpus(annual=False):
    rows, labels, contexts = [], [], []
    start = datetime(2026, 1, 1 if annual else 5)
    days, seed = (YEAR_DAYS, 610931) if annual else (CORPUS_DAYS, CORPUS_SEED)
    names = tuple(PROFILES)
    for offset, day_seed in enumerate(np.random.SeedSequence(seed).spawn(days)):
        rng = np.random.default_rng(day_seed)
        date = start + timedelta(days=offset)
        day_mix = rng.dirichlet([5, 4, 3, 3, 2, 3, 2, 2, 3, 2, 2, 2])
        slots = rng.choice(5, size=int(rng.choice((3, 4, 5), p=(0.18, 0.64, 0.18))),
                           replace=False)
        daily_activity = rng.normal(0, 4)
        for slot in sorted(slots):
            minute_start = 8 * 60 + 148 * int(slot) + int(rng.integers(-16, 17))
            length = int(rng.integers(73, 101))
            first = int((date + timedelta(minutes=minute_start)).timestamp())
            session_mix = 0.75 * day_mix + 0.25 * rng.dirichlet(np.ones(len(PROFILES)))
            rhythm = float(rng.uniform(0.76, 1.24))
            position, previous_profile = 0, None
            while position < length:
                weights = session_mix.copy()
                if previous_profile is not None:
                    weights[previous_profile] *= 0.2
                index = int(rng.choice(len(names), p=weights / weights.sum()))
                name = names[index]
                state, apps, (switch_mean, cross_prob, keys, moves, clicks, seconds) = PROFILES[name]
                duration = int(rng.integers(3, 12) if state == "idle" else rng.integers(6, 23))
                category = rng.choice(apps)
                episode_activity = float(rng.normal(0, 5.5))
                for _ in range(min(duration, length - position)):
                    ts = first + position * 60
                    position += 1
                    day, minute = calendar(ts)
                    if state == "idle":
                        switches = crosses = k = m = clicks_observed = active = 0
                    else:
                        intensity = rhythm * float(rng.lognormal(0, 0.26))
                        switches = int(rng.poisson(switch_mean * intensity))
                        crosses = int(rng.binomial(switches, cross_prob))
                        if crosses:
                            available = [app for app in apps if app != category]
                            if available:
                                category = rng.choice(available)
                        k, m, clicks_observed = (int(v) for v in rng.poisson(
                            np.array((keys, moves, clicks)) * intensity,
                        ))
                        active = int(np.clip(rng.normal(seconds + daily_activity + episode_activity, 8), 5, 60))
                    process = rng.choice(PROCESS[category])
                    rows.append((ts, day, minute, str(process), str(category), switches, crosses,
                                 k, m, clicks_observed, active, int(state == "idle"), ts))
                    contexts.append((ts, name))
                    if state != "idle":
                        labels.append((ts, state))
                previous_profile = index
    return rows, labels, contexts
