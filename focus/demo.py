from datetime import datetime, timedelta

import numpy as np

from .experiment import assign_day, register, update_outcomes
from .features import calendar
from .model import analyze
from .store import database, save_raw


def demo(path, large=False, annual=False):
    if large or annual:
        from .corpus import YEAR_MINUTES, large_corpus

        with database(path) as conn:
            if conn.execute("SELECT 1 FROM raw_minute_metrics LIMIT 1").fetchone():
                raise ValueError("Demo requires an empty database. Choose a new --db path.")
            rows, labels, contexts = large_corpus(annual=annual)
            save_raw(conn, rows)
            conn.executemany("INSERT INTO manual_labels VALUES (?,?)", labels)
            conn.execute(
                """CREATE TABLE IF NOT EXISTS synthetic_context (
                    ts_minute INTEGER PRIMARY KEY REFERENCES raw_minute_metrics(ts_minute),
                    scenario TEXT NOT NULL
                )"""
            )
            conn.executemany("INSERT INTO synthetic_context VALUES (?,?)", contexts)
        if annual:
            print(f"Annual synthetic baseline: {YEAR_MINUTES:,} calendar minutes, "
                  f"{len(rows):,} recorded, {len(labels):,} labeled online")
            return analyze(path, train=True, algorithm="boosting", use_context=False)
        return analyze(path, train=True)

    rng = np.random.default_rng(42)
    rows, labels, candidates = [], [], []
    start = datetime(2026, 11, 16, 9)
    for offset in range(14):
        morning = start + timedelta(days=offset)
        # 每天生成上午和下午两个会话，包含明确的空闲和行为切换片段。
        for hour in (0, 5):
            base = int((morning + timedelta(hours=hour)).timestamp())
            mix = (("deep_focus", 28), ("fragmented_switch", 16), ("idle", 5),
                   ("deep_focus", 25), ("fatigue_drift", 16))
            minute = 0
            for state, count in mix:
                for step in range(count):
                    ts = base + minute * 60
                    minute += 1
                    day, clock = calendar(ts)
                    if state == "idle":
                        category, process = "system", "inactive"
                        switches, cross, keys, moves, clicks, active = (0,) * 6
                    elif state == "deep_focus":
                        category, process = ("browser", "firefox") if hour else ("ide", "code")
                        switches, cross = int(rng.integers(0, 3)), 0
                        keys, moves, clicks, active = rng.integers([12, 8, 1, 46], [40, 25, 5, 61])
                        # 模拟少输入但保持在线的阅读，以及一次密集的资料查询。
                        if count == 28 and 10 <= step < 16:
                            switches, keys, moves, clicks = 0, 0, step % 3, 0
                        elif count == 28 and step == 22:
                            switches, cross = 15, 7
                    elif state == "fragmented_switch":
                        category, process = (("im", "wechat"), ("browser", "chrome"))[step % 2]
                        switches = int(rng.integers(5, 10))
                        cross = int(rng.integers(3, switches + 1))
                        keys, moves, clicks, active = rng.integers([3, 10, 4, 37], [20, 34, 12, 60])
                        if offset in (3, 4, 10, 11) and step == 7:
                            candidates.append((ts, day))
                    else:
                        category, process = "browser", "chrome"
                        switches, cross = int(rng.integers(0, 2)), 0
                        keys, moves, clicks, active = rng.integers([0, 0, 0, 8], [3, 4, 2, 24])
                    rows.append((ts, day, clock, process, category, switches, cross,
                                 int(keys), int(moves), int(clicks), int(active), int(state == "idle"), ts))
                    if state != "idle":
                        labels.append((ts, state))
    with database(path) as conn:
        # 演示数据必须写入空库，防止合成记录混入真实采集。
        if conn.execute("SELECT 1 FROM raw_minute_metrics LIMIT 1").fetchone():
            raise ValueError("Demo requires an empty database. Choose a new --db path.")
        save_raw(conn, rows)
        conn.executemany("INSERT INTO manual_labels VALUES (?,?)", labels)
        for ts, day in candidates:
            assign_day(conn, day)
            register(conn, ts, day, "fragmented_switch", "synthetic_demo")
    version, size = analyze(path, train=True)
    with database(path) as conn:
        update_outcomes(conn, version)
    return version, size
