"""构造固定种子的配对回放。上下文只能从实际的窗口事件中得到。"""

from collections import Counter
from datetime import datetime, timedelta

import numpy as np

from .activity_evidence import PageHistory, ScrollMinute
from .context import SOURCES, ContextSampler, save_minute_signals
from .features import calendar
from .store import database, save_raw

PAIR_PROFILES = (
    ("cross_app_purpose", (5, 0.65, 16, 47), ("deep_focus", "fragmented_switch"), ("related", "outside")),
    ("same_app_distinct_windows", (5, 0, 13, 45), ("deep_focus", "fragmented_switch"), ("related", "outside")),
    ("same_app_unresolved", (5, 0, 13, 45), ("deep_focus", "fragmented_switch"), ("related", "related")),
    ("quiet_reading_or_drift", (0.5, 0, 1, 21), ("deep_focus", "fatigue_drift"), ("related", "related")),
    ("different_activity_reference", (1.2, 0.14, 30, 52), ("deep_focus", "fatigue_drift"), ("unknown", "unknown")),
)
DAYS = 64
MINUTES = 26


def window_history(mode):
    sampler = ContextSampler()
    now = -300

    def watch(window, seconds):
        nonlocal now
        for _ in range(seconds):
            sampler.sample(now, window)
            now += 1

    anchor = "other-a" if mode == "outside" else "reference"
    watch(anchor, 32)
    if mode != "unknown":
        for extra in ("other-a", "other-b"):
            if extra != anchor:
                for _ in range(2):
                    watch(extra, 8)
                    watch(anchor, 8)
    if mode == "outside":
        watch("reference", 190)
    return sampler, now


def activity_trace(rng, scenario, side, minute):
    pages, wheel = PageHistory(), ScrollMinute()
    changes = returns = 0
    if scenario == "same_app_unresolved":
        page = "anchor"
        pages.observe(page)
        for event in range(int(rng.integers(3, 10))):
            alternatives = [name for name in ("anchor", "guide", "reference") if name != page]
            # 两组都可能回看已有页面，也都可能访问新页面。
            page = str(rng.choice(alternatives)) if rng.random() < (0.82, 0.30)[side] else (minute, event)
            changed, returned = pages.observe(page)
            changes += changed
            returns += returned
    elif scenario == "quiet_reading_or_drift":
        pulses = int(rng.integers(4, 10))
        spaced = rng.random() < (0.78, 0.28)[side]
        start = rng.uniform(2, 20)
        for event in range(pulses):
            moment = start + event * (rng.uniform(3, 4) if spaced else 0.12)
            if wheel.last is not None:
                moment = max(moment, wheel.last + 0.1)
            wheel.observe(moment, -1 if spaced or rng.random() < 0.5 else 1)
    return changes, returns, *wheel.summary()


def write_replay(path, activity=False):
    rng = np.random.default_rng(610937)
    start = datetime(2026, 2, 2, 8)
    with database(path) as conn:
        if conn.execute("SELECT 1 FROM raw_minute_metrics LIMIT 1").fetchone():
            raise ValueError("Replay requires an empty database. Choose a new --db path.")
        conn.execute("""CREATE TABLE IF NOT EXISTS synthetic_context (
            ts_minute INTEGER PRIMARY KEY REFERENCES raw_minute_metrics(ts_minute), scenario TEXT NOT NULL
        )""")
        for day in range(DAYS):
            date = start + timedelta(days=day)
            for pair, (scenario, profile, states, modes) in enumerate(PAIR_PROFILES):
                switches, share, keys, active_mean = profile
                day_gain = rng.uniform(0.76, 1.24)
                readings = []
                for _ in range(MINUTES):
                    total = int(rng.poisson(switches * day_gain))
                    readings.append((total, int(rng.binomial(total, share)), int(rng.poisson(keys * day_gain)),
                                     int(rng.poisson(3 + keys * 0.52)), int(rng.integers(0, 5)),
                                     int(np.clip(rng.normal(active_mean, 5), 7, 60))))
                for side, (state, mode) in enumerate(zip(states, modes, strict=True)):
                    slot = pair * 2 + side
                    base = int((date + timedelta(minutes=slot * 34)).timestamp())
                    sampler, now = window_history(mode)
                    window = 0
                    rows, truth, annotations, samples = [], [], [], []
                    activity_rows = []
                    for minute, (total, cross, key, move, click, seconds) in enumerate(readings):
                        ts = base + 60 * minute
                        label_day, minute_of_day = calendar(ts)
                        if scenario == "different_activity_reference" and side == 1:
                            key, move, click, seconds = key // 12, move // 5, click // 3, max(7, seconds // 3)
                        if activity and scenario == "same_app_unresolved":
                            total = cross = 0  # 一个前台浏览器窗口，变化发生在窗口内部。
                        cuts = {60 * i // (total + 1) for i in range(1, total + 1)}
                        counts = Counter()
                        for second in range(60):
                            if second in cuts:
                                window = 1 - window
                            counts[sampler.sample(now, ("other-a", "other-b")[window])] += 1
                            now += 1
                        process = "chrome" if activity and scenario == "same_app_unresolved" else (
                            "firefox" if minute % 2 else "code" if cross else "chrome"
                        )
                        category = "ide" if process == "code" else "browser"
                        rows.append((ts, label_day, minute_of_day, process, category, total, cross,
                                     key, move, click, seconds, 0, ts))
                        truth.append((ts, state))
                        annotation = scenario
                        if activity:
                            signal = np.random.default_rng(np.random.SeedSequence([8817, day, pair, minute]))
                            hold = pair in (2, 3) and signal.random() < 0.24
                            if hold:
                                annotation = f"{scenario}_no_signal"
                            evidence = (0, 0, 0, 0, 0) if hold else activity_trace(signal, scenario, side, minute)
                        annotations.append((ts, annotation))
                        samples.append((ts, total, key, move + click, counts))
                        if activity:
                            activity_rows.append((ts, *evidence))
                    save_raw(conn, rows)
                    conn.executemany("INSERT INTO manual_labels VALUES (?,?)", truth)
                    conn.executemany("INSERT INTO synthetic_context VALUES (?,?)", annotations)
                    if activity:
                        conn.executemany("INSERT INTO minute_activity_evidence VALUES (?,?,?,?,?,?)", activity_rows)
                    for ts, total, key, pointer, counts in samples:
                        save_minute_signals(conn, ts, 240, dict.fromkeys(SOURCES, 240),
                                            {"window": total, "keyboard": key, "pointer": pointer, "input_status": 0},
                                            counts)
