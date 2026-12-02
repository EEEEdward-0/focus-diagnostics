import json
import subprocess
import sys
from datetime import date

import pandas as pd
from scipy.stats import mannwhitneyu

from .boosting import BOOSTING, boosting_states
from .context import allows_intervention, usable_history, with_context_relations
from .features import features
from .model import CAUSAL_DECODER, causal_states, latest_model, rule
from .store import database

DAILY_CAP = 4
COOLDOWN_MINUTES = 45
ACTIONS = ("none", "accepted_break", "dismissed", "ignored")


def assign_day(conn, day):
    # 按周一开始的自然周交替，让相邻两周的同一星期几交换组别。
    local_date = date.fromisoformat(day)
    group = ("control", "treatment")[((local_date.toordinal() - 1) // 7) % 2]
    conn.execute("INSERT OR IGNORE INTO experiment_days(local_date,exp_group) VALUES (?,?)", (day, group))
    return conn.execute("SELECT exp_group FROM experiment_days WHERE local_date=?", (day,)).fetchone()[0]


def register(conn, ts, day, state, reason):
    group = assign_day(conn, day)
    count, last = conn.execute(
        "SELECT COUNT(*),MAX(ts_triggered) FROM intervention_logs WHERE local_date=?", (day,),
    ).fetchone()
    if count >= DAILY_CAP or (last is not None and ts - last < COOLDOWN_MINUTES * 60):
        return None
    # 两组都记录触发机会，只有干预组返回通知所需的事件 ID。
    cursor = conn.execute(
        """INSERT OR IGNORE INTO intervention_logs
        (ts_triggered,local_date,exp_group,rule_name,state_before) VALUES (?,?,?,?,?)""",
        (ts, day, group, reason, state),
    )
    return cursor.lastrowid if cursor.rowcount and group == "treatment" else None


def consider_live(conn, ts):
    raw = pd.read_sql_query(
        """SELECT * FROM raw_minute_metrics WHERE local_date =
        (SELECT local_date FROM raw_minute_metrics WHERE ts_minute=?)
        AND ts_minute<=? ORDER BY ts_minute""", conn, params=(ts, ts),
    )
    if raw.empty:
        return None
    day = raw.iloc[-1]["local_date"]
    assign_day(conn, day)
    raw = with_context_relations(conn, usable_history(conn, raw))
    if raw.empty or raw.iloc[-1]["ts_minute"] != ts:
        return None
    frame = features(raw)
    session = frame.iloc[-1]["session_id"]
    if pd.isna(session):
        return None
    recent = frame[frame["session_id"].eq(session)]
    tail = recent.tail(3)
    if len(tail) < 3 or tail["is_imputed"].any():
        return None
    if not allows_intervention(conn, tail["ts_minute"]):
        return None
    stored = latest_model(conn)
    if stored:
        payload = json.loads(stored[1])
        if payload.get("decoder") == BOOSTING:
            states, _ = boosting_states(tail, payload)
            if all(state == "fragmented_switch" for state in states):
                return register(conn, ts, day, states[-1], "boosted_fragmented_streak_3m")
            return None
        states = causal_states(recent, payload)[0][-3:]
        if payload.get("decoder") == CAUSAL_DECODER:
            if all(state == "fragmented_switch" for state in states):
                return register(conn, ts, day, states[-1], "hmm_fragmented_streak_3m")
            return None
    else:
        states = rule(tail)
    if tail["switch_rate_5m"].ge(3).all():
        return register(conn, ts, day, states[-1], "high_switch_streak_3m")
    if stored and all(state == "fragmented_switch" for state in states):
        return register(conn, ts, day, states[-1], "hmm_fragmented_streak_3m")
    return None


def notify(path, intervention_id):
    try:
        subprocess.Popen(
            [sys.executable, "-m", "focus", "--db", str(path), "notify", str(intervention_id)],
            creationflags=subprocess.CREATE_NO_WINDOW,
        )
    except OSError:
        set_feedback(path, intervention_id, "ignored")


def set_feedback(path, intervention_id, action):
    if action not in ACTIONS:
        raise ValueError("Unknown feedback action.")
    with database(path) as conn:
        cursor = conn.execute(
            "UPDATE intervention_logs SET user_action=? WHERE intervention_id=? AND exp_group='treatment'",
            (action, intervention_id),
        )
        if not cursor.rowcount:
            raise ValueError("Treatment intervention was not found.")


def show_notification(path, intervention_id):
    import ctypes

    user = ctypes.WinDLL("user32")
    message_box = getattr(user, "MessageBoxTimeoutW", None)
    if message_box is None:
        set_feedback(path, intervention_id, "ignored")
        return
    message_box.argtypes = [ctypes.c_void_p, ctypes.c_wchar_p, ctypes.c_wchar_p,
                            ctypes.c_uint, ctypes.c_ushort, ctypes.c_uint]
    result = message_box(
        None, "最近几分钟切换较多。现在休息片刻吗？", "专注提示",
        0x00000004 | 0x00000020 | 0x00000100 | 0x00040000, 0, 25_000,
    )
    set_feedback(path, intervention_id, {6: "accepted_break", 7: "dismissed"}.get(result, "ignored"))


def update_outcomes(conn, version):
    logs = conn.execute("SELECT intervention_id,ts_triggered,local_date FROM intervention_logs").fetchall()
    for event_id, ts, day in logs:
        rows = conn.execute(
            """SELECT r.window_switches,s.predicted_state
            FROM raw_minute_metrics r JOIN focus_states s USING(ts_minute)
            WHERE s.model_version=? AND r.local_date=? AND r.ts_minute>? AND r.ts_minute<=?
            ORDER BY r.ts_minute""", (version, day, ts, ts + 1800),
        ).fetchall()
        observed_15 = conn.execute(
            """SELECT COUNT(*) FROM raw_minute_metrics r JOIN focus_states s USING(ts_minute)
            WHERE r.local_date=? AND r.ts_minute>? AND r.ts_minute<=? AND s.model_version=?""",
            (day, ts, ts + 900, version),
        ).fetchone()[0]
        # 只计算完整观察窗口，避免把采集缺口误计为低专注或低切换。
        focus = sum(state == "deep_focus" for _, state in rows[:15]) if observed_15 == 15 else None
        switches = sum(count for count, _ in rows) / 30 if len(rows) == 30 else None
        conn.execute(
            "UPDATE intervention_logs SET post_15m_focus_min=?,post_30m_switch_rate=? WHERE intervention_id=?",
            (focus, switches, event_id),
        )


def state_runs(frame):
    frame = frame.sort_values("ts_minute").copy()
    starts = (
        frame["ts_minute"].diff().ne(60)
        | frame["predicted_state"].ne(frame["predicted_state"].shift())
        | frame["session_id"].fillna("").ne(frame["session_id"].fillna("").shift())
        | frame["local_date"].ne(frame["local_date"].shift())
    )
    return frame.groupby(starts.cumsum()).agg(
        local_date=("local_date", "first"), ts_minute=("ts_minute", "first"),
        state=("predicted_state", "first"), minutes=("ts_minute", "size"),
    ).reset_index(drop=True)


def effects(frame, days, logs):
    columns = ["local_date", "exp_group", "task_type", "day_type", "focus_minutes",
               "mean_focus_run", "fragmented_share", "active_minutes", "active_time_minutes",
               "triggers"]
    if days.empty or frame.empty:
        return pd.DataFrame(columns=columns), pd.DataFrame()
    active = frame[frame["predicted_state"].ne("idle")].copy()
    active["focus"] = active["predicted_state"].eq("deep_focus")
    active["fragmented"] = active["predicted_state"].eq("fragmented_switch")
    daily = active.groupby("local_date").agg(
        focus_minutes=("focus", "sum"), fragmented_share=("fragmented", "mean"),
        active_minutes=("focus", "size"), active_time_minutes=("active_seconds", "sum"),
    ).reset_index()
    daily["active_time_minutes"] /= 60
    runs = state_runs(frame)
    means = runs[runs["state"].eq("deep_focus")].groupby("local_date")["minutes"].mean()
    daily["mean_focus_run"] = daily["local_date"].map(means)
    daily["triggers"] = daily["local_date"].map(logs.groupby("local_date").size()).fillna(0)
    daily = daily.merge(days, on="local_date")
    daily["day_type"] = pd.to_datetime(daily["local_date"]).dt.day_of_week.ge(5).map(
        {True: "周末", False: "工作日"}
    )
    tests = []
    # 自然日是比较单位，按工作日或周末及任务类型分层。
    for (day_type, task_type), group in daily.groupby(["day_type", "task_type"]):
        for metric in columns[4:]:
            control = group.loc[group["exp_group"].eq("control"), metric].dropna()
            treatment = group.loc[group["exp_group"].eq("treatment"), metric].dropna()
            p = mannwhitneyu(control, treatment, alternative="two-sided").pvalue if (
                len(control) >= 2 and len(treatment) >= 2
            ) else None
            tests.append({
                "day_type": day_type, "task_type": task_type, "metric": metric,
                "control_days": len(control), "treatment_days": len(treatment),
                "control_median": control.median(), "treatment_median": treatment.median(), "p": p,
            })
    return daily[columns], pd.DataFrame(tests)
