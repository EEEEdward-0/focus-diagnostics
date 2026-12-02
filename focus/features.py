from datetime import datetime

import numpy as np
import pandas as pd

from .activity_evidence import EVIDENCE_FEATURES
from .app_roles import app_role

MODEL_FEATURES = [
    "switch_rate_5m",
    "switch_rate_15m",
    "cat_switch_ratio_5m",
    "input_intensity_5m",
    "input_burstiness_5m",
    "active_ratio_5m",
    "streak_same_cat_min",
]
FEATURE_COLUMNS = [
    "ts_minute", "local_date", "session_id", "is_imputed",
    *MODEL_FEATURES[:6], "idle_streak_min", "streak_same_cat_min",
    "mins_since_deep_focus", "hour_sin", "hour_cos", "is_weekend",
]
CONTEXT_FEATURES = ["context_same", "context_other"]
RECENT_FEATURES = [
    "window_switches", "category_switches", "key_events", "mouse_moves", "mouse_clicks",
    "active_seconds", "switch_rate_2m", "input_intensity_2m", "active_ratio_2m",
]
LIVE_EVIDENCE = ["window_switches", "category_switches", "app_role", "context_relation", *CONTEXT_FEATURES]


def behavior_matrix(frame):
    values = frame[MODEL_FEATURES].to_numpy(dtype=float, copy=True)
    values[:, -1] = np.log1p(values[:, -1])
    return np.column_stack((values, values[:, 0] * values[:, 2]))


def calendar(ts):
    dt = datetime.fromtimestamp(ts)
    return dt.date().isoformat(), dt.hour * 60 + dt.minute


def minute_grid(raw):
    records = []
    previous = None
    for row in raw.sort_values("ts_minute").to_dict("records"):
        row["is_imputed"] = 0
        # 只有同一天且两端都在线的短缺口才前向填充，并保留补齐标记。
        if previous and not previous["is_idle"] and not row["is_idle"]:
            gap = (row["ts_minute"] - previous["ts_minute"]) // 60
            if 2 <= gap <= 3 and row["local_date"] == previous["local_date"]:
                for step in range(1, gap):
                    ts = previous["ts_minute"] + 60 * step
                    date, minute = calendar(ts)
                    records.append({
                        **previous, "ts_minute": ts, "local_date": date,
                        "minute_of_day": minute, "is_imputed": 1,
                    })
        records.append(row)
        previous = row
    return pd.DataFrame(records)


def features(raw):
    if raw.empty:
        return pd.DataFrame(columns=[*FEATURE_COLUMNS, *LIVE_EVIDENCE, *RECENT_FEATURES[2:], *EVIDENCE_FEATURES])
    grid = minute_grid(raw)
    idle = grid["is_idle"].astype(bool)
    # 采集缺口、跨日和空闲状态变化都切断滚动统计，防止前一段影响下一段。
    boundary = (
        grid["ts_minute"].diff().ne(60)
        | grid["local_date"].ne(grid["local_date"].shift())
        | idle.ne(idle.shift())
    )
    segment = grid["ts_minute"].where(boundary).ffill().astype("int64")
    grid["session_id"] = segment.astype(str).where(~idle, None)
    groups = grid.groupby(segment, sort=False)

    def rolling(values, size, method):
        window = values.groupby(segment).rolling(size, min_periods=1)
        return getattr(window, method)().droplevel(0).reindex(grid.index)

    switches = grid["window_switches"]
    inputs = grid["key_events"] + grid["mouse_moves"] + grid["mouse_clicks"]
    mean_input = rolling(inputs, 5, "mean")
    grid["switch_rate_5m"] = rolling(switches, 5, "mean")
    grid["switch_rate_15m"] = rolling(switches, 15, "mean")
    # 用窗口内的切换总次数作分母，让每次切换权重相同。
    grid["cat_switch_ratio_5m"] = (
        rolling(grid["category_switches"], 5, "sum")
        / rolling(switches, 5, "sum").replace(0, np.nan)
    ).fillna(0).clip(0, 1)
    grid["input_intensity_5m"] = np.log1p(mean_input)
    grid["input_burstiness_5m"] = (
        rolling(inputs, 5, "std").fillna(0) / mean_input.replace(0, np.nan)
    ).fillna(0)
    grid["active_ratio_5m"] = rolling(grid["active_seconds"], 5, "mean") / 60
    # 短窗口保留状态改变时的信号，统计只使用当前及过去已观测分钟。
    observed = grid["is_imputed"].eq(0)
    grid["switch_rate_2m"] = rolling(switches.where(observed), 2, "mean")
    grid["input_intensity_2m"] = np.log1p(rolling(inputs.where(observed), 2, "mean"))
    grid["active_ratio_2m"] = rolling(grid["active_seconds"].where(observed), 2, "mean") / 60
    grid["idle_streak_min"] = (groups.cumcount() + 1).where(idle, 0)
    category_boundary = boundary | grid["app_category"].ne(grid["app_category"].shift())
    grid["streak_same_cat_min"] = (
        grid.groupby(category_boundary.cumsum()).cumcount() + 1
    ).where(~idle, 0)
    grid["mins_since_deep_focus"] = None
    cycle = 2 * np.pi * grid["minute_of_day"] / 1440
    grid["hour_sin"], grid["hour_cos"] = np.sin(cycle), np.cos(cycle)
    grid["is_weekend"] = (pd.to_datetime(grid["local_date"]).dt.day_of_week >= 5).astype(int)
    grid["app_role"] = grid["dominant_process"].map(app_role) if "dominant_process" in grid else "unknown"
    if "context_relation" not in grid:
        grid["context_relation"] = "unknown"
    for column in CONTEXT_FEATURES:
        if column not in grid:
            grid[column] = np.nan
    return grid.reindex(columns=[*FEATURE_COLUMNS, *LIVE_EVIDENCE, *RECENT_FEATURES[2:], *EVIDENCE_FEATURES])
