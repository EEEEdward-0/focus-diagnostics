import json
import sys
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import pandas as pd
import pytest
from streamlit.testing.v1 import AppTest
from threadpoolctl import threadpool_limits

from focus.app_roles import APP_PRIOR_VERSION, app_role, role_log_bias
from focus.context import SOURCES, ContextSampler, allows_intervention, save_minute_signals, usable_history
from focus.corpus import CORPUS_DAYS, PROFILES, large_corpus
from focus.demo import demo
from focus.experiment import assign_day, register, set_feedback
from focus.features import MODEL_FEATURES, calendar, features
from focus.model import CAUSAL_DECODER, STATES, causal_states, latest_model, split_days
from focus.store import database, save_raw


def test_features_reset_at_idle_gaps_and_midnight():
    base = int(datetime(2026, 11, 16, 23, 50).timestamp())
    records = []
    for i, idle in [(0, 0), (3, 0), (4, 1), (5, 0), (9, 0), (10, 0)]:
        ts = base + i * 60
        day, minute = calendar(ts)
        records.append({
            "ts_minute": ts, "local_date": day, "minute_of_day": minute, "is_idle": idle,
            "app_category": "ide", "window_switches": i, "category_switches": 0,
            "key_events": 1, "mouse_moves": 0, "mouse_clicks": 0, "active_seconds": 60,
        })
    out = features(pd.DataFrame(records))
    assert out["is_imputed"].tolist() == [0, 1, 1, 0, 0, 0, 0, 0]
    assert out["streak_same_cat_min"].tolist() == [1, 2, 3, 4, 0, 1, 1, 1]
    assert out.iloc[3]["switch_rate_5m"] == 0.75
    assert out.iloc[5]["switch_rate_5m"] == 5
    assert pd.isna(out.iloc[4]["session_id"])
    assert out.iloc[6]["session_id"] != out.iloc[7]["session_id"]


def test_chronological_splits():
    days = pd.DataFrame({"local_date": [f"2026-11-{day:02}" for day in range(1, 15)]})
    splits = split_days(days)
    assert list(splits.values()) == ["train"] * 9 + ["validation"] * 2 + ["test"] * 3


def test_large_corpus_has_ten_thousand_training_minutes_and_varied_days():
    raw, labels, contexts = large_corpus()
    assert len(set(row[0] for row in raw)) == len(raw) == len(contexts)
    active = [row for row in raw if not row[11]]
    assert len(active) == len(labels)
    splits = split_days(pd.DataFrame({"local_date": [row[1] for row in active]}))
    assert len(splits) == CORPUS_DAYS
    assert sum(splits[row[1]] == "train" for row in active) >= 10_000
    labels_and_contexts = dict(contexts)
    scenarios = {name: set() for name in ("train", "validation", "test")}
    for row in raw:
        scenarios[splits[row[1]]].add(labels_and_contexts[row[0]])
    assert all(names == set(PROFILES) for names in scenarios.values())
    day_sequences = pd.DataFrame({"date": [row[1] for row in raw],
                                  "scenario": [labels_and_contexts[row[0]] for row in raw]})
    assert day_sequences.groupby("date")["scenario"].agg(tuple).nunique() == CORPUS_DAYS


def test_auto_context_learns_repeated_returns_and_keeps_new_windows_unknown():
    sampler = ContextSampler()
    assert sampler.sample(0, "editor") == (None, "unknown")
    context, relation = sampler.sample(25, "editor")
    assert context and relation == "same_context"
    assert sampler.sample(27, "docs") == (context, "unknown")
    assert sampler.sample(38, "editor") == (context, "same_context")
    assert sampler.sample(40, "docs") == (context, "unknown")
    sampler.sample(48, "editor")
    assert sampler.sample(51, "docs") == (context, "same_context")
    assert sampler.sample(53, "new") == (context, "unknown")
    for now in range(73, 234, 20):
        current, relation = sampler.sample(now, "new")
    assert current != context and relation == "same_context"
    assert sampler.sample(235, "docs") == (current, "other_context")


def test_quality_and_context_gate_only_allows_supported_other_context(tmp_path):
    timestamps = [60, 120, 180]
    with database(tmp_path / "context.sqlite") as conn:
        save_raw(conn, [(ts, "2026-11-16", 0, "code", "ide", 9, 5, 0, 0, 0, 55, 0, ts)
                        for ts in timestamps])
        assert allows_intervention(conn, timestamps)
        for ts in timestamps:
            save_minute_signals(conn, ts, 240, {source: 240 for source in SOURCES},
                                dict.fromkeys(SOURCES, 0), {("context-a", "other_context"): 42})
        assert allows_intervention(conn, timestamps)
        conn.execute("UPDATE minute_task_context SET other_context_seconds=0,unknown_seconds=60 WHERE ts_minute=120")
        assert not allows_intervention(conn, timestamps)
        conn.execute("UPDATE minute_task_context SET other_context_seconds=42,unknown_seconds=0 WHERE ts_minute=120")
        conn.execute("UPDATE collector_heartbeats SET observed=0 WHERE source='keyboard' AND ts_minute=180")
        assert not allows_intervention(conn, timestamps)
        raw = pd.DataFrame({"ts_minute": timestamps})
        assert usable_history(conn, raw)["ts_minute"].tolist() == [60, 120]


def test_app_roles_provide_bounded_evidence_without_bypassing_confirmation():
    assert app_role("Blender.exe") == app_role("Code.exe") == "productivity"
    assert app_role("steamwebhelper.EXE") == "entertainment"
    assert app_role("chrome.exe") == "unknown"
    assert role_log_bias("entertainment", "unknown") == (0, 0, 0)
    assert role_log_bias("entertainment", "same_context")[0] > 0
    payload = {
        "decoder": CAUSAL_DECODER, "center": [0] * 8, "scale": [1] * 8,
        "means": [[0] * 8] * 3, "covariance": [[1] * 8] * 3,
        "labels": list(STATES), "start": [1 / 3] * 3, "transition": [[1 / 3] * 3] * 3,
    }
    frame = pd.DataFrame({name: [0.0, 0.0] for name in MODEL_FEATURES}).assign(
        ts_minute=[60, 120], session_id="session", is_imputed=0, window_switches=7,
        category_switches=4, active_ratio_5m=0.7, app_role="entertainment", context_relation="other_context",
    )
    assert causal_states(frame, payload)[0].tolist() == ["deep_focus"] * 2
    payload["app_prior"] = APP_PRIOR_VERSION
    assert causal_states(frame, payload)[0].tolist() == ["deep_focus", "fragmented_switch"]
    frame["context_relation"] = "unknown"
    assert causal_states(frame, payload)[0].tolist() == ["deep_focus"] * 2


@pytest.mark.skipif(sys.platform != "win32", reason="Windows foreground window")
def test_foreground_uses_psutil_process_lifetime_and_handles_process_exit(monkeypatch):
    import ctypes

    from focus import collector

    def pid_for_window(_hwnd, target):
        ctypes.cast(target, ctypes.POINTER(collector.wintypes.DWORD)).contents.value = 123
        return 1

    user = SimpleNamespace(GetForegroundWindow=lambda: 99, GetWindowThreadProcessId=pid_for_window)
    replies = iter((
        {"name": "Blender.EXE", "create_time": 100.0},
        {"name": "steam.exe", "create_time": 200.0},
        {"name": None, "create_time": 200.0},
        {"name": "code.exe", "create_time": None},
    ))
    monkeypatch.setattr(collector.psutil, "Process", lambda _pid: SimpleNamespace(as_dict=lambda **_: next(replies)))
    assert collector.foreground(user) == ((99, 123, 100.0), "blender", "other")
    assert collector.foreground(user) == ((99, 123, 200.0), "steam", "media")
    assert collector.foreground(user) == ((99, 123, 200.0), "other", "other")
    assert collector.foreground(user) == (None, "other", "other")

    def exited(pid):
        raise collector.psutil.NoSuchProcess(pid)

    monkeypatch.setattr(collector.psutil, "Process", exited)
    assert collector.foreground(user) == (None, "other", "other")


@pytest.mark.skipif(sys.platform != "win32", reason="Windows collector")
def test_collector_keeps_only_complete_aggregate_minutes(tmp_path, monkeypatch):
    from focus import collector

    class Listener:
        def __init__(self, **callbacks):
            self.callbacks = callbacks

        def start(self):
            return None

        def stop(self):
            return None

        def is_alive(self):
            return True

    base = int(datetime(2026, 11, 16, 9).timestamp())
    path = tmp_path / "collector.sqlite"
    clock = 30.0
    listeners = {}

    def listener(**callbacks):
        listeners.update(callbacks)
        return Listener(**callbacks)

    def advance(seconds):
        nonlocal clock
        clock += seconds
        listeners["on_press"](object(), False)
        listeners["on_press"](object(), True)
        if clock in (61, 61.25, 65):
            listeners["on_scroll"](0, 0, 0, -1 if clock != 61.25 else 1, False)
        listeners["on_scroll"](0, 0, 0, 1, True)

    def window_title(_hwnd, buffer, _size):
        buffer.value = "local-test-title-B" if 70 <= clock < 80 else "local-test-title-A"
        return len(buffer.value)

    monkeypatch.setattr(collector, "time", SimpleNamespace(
        time=lambda: base + clock, monotonic=lambda: clock, sleep=advance,
    ))
    monkeypatch.setattr(collector, "windows_api", lambda: (
        SimpleNamespace(GetLastInputInfo=lambda _: True, GetWindowTextW=window_title, GetForegroundWindow=lambda: 123),
        SimpleNamespace(GetTickCount=lambda: 0),
    ))
    monkeypatch.setattr(collector, "foreground", lambda *_: ((123, 1, 0), "chrome", "browser"))
    monkeypatch.setattr(collector.keyboard, "Listener", listener)
    monkeypatch.setattr(collector.mouse, "Listener", listener)
    collector.collect(path, duration=91, experiment=False)
    with database(path) as conn:
        rows = conn.execute(
            "SELECT ts_minute,dominant_process,app_category,key_events,active_seconds FROM raw_minute_metrics",
        ).fetchall()
        sources = conn.execute(
            "SELECT source,observed,samples,events FROM collector_heartbeats ORDER BY source",
        ).fetchall()
        context = conn.execute("SELECT same_context_seconds FROM minute_task_context").fetchone()
        evidence = conn.execute("SELECT * FROM minute_activity_evidence").fetchall()
    assert rows == [(base + 60, "chrome", "browser", 240, 60)]
    assert sources == [
        ("input_status", 240, 240, 0), ("keyboard", 240, 240, 240),
        ("pointer", 240, 240, 0), ("window", 240, 240, 0),
    ]
    assert context == (60.0,)
    assert evidence == [(base + 60, 2, 1, 2, 1, 4.0)]
    assert b"local-test-title" not in path.read_bytes()


def test_experiment_cooldown_cap_and_feedback(tmp_path):
    path = tmp_path / "events.sqlite"
    today = datetime(2026, 11, 16)
    with database(path) as conn:
        group = assign_day(conn, today.date().isoformat())
        next_week = (today + timedelta(days=7)).date().isoformat()
        assert assign_day(conn, next_week) != group
        if group == "control":
            today += timedelta(days=7)
        day = today.date().isoformat()
        ts = int(today.timestamp())
        ids = [register(conn, ts + minutes * 60, day, "fragmented_switch", "test")
               for minutes in (0, 1, 45, 90, 135, 180)]
        assert [item is not None for item in ids] == [True, False, True, True, True, False]
    set_feedback(path, ids[0], "accepted_break")
    with database(path) as conn:
        assert conn.execute("SELECT user_action FROM intervention_logs WHERE intervention_id=?", (ids[0],)).fetchone() == ("accepted_break",)


@pytest.fixture(scope="module")
def sample_db(tmp_path_factory):
    path = tmp_path_factory.mktemp("demo") / "test.sqlite"
    with threadpool_limits(limits=1):
        version, size = demo(path)
    return path, version, size


def test_demo_pipeline(sample_db):
    path, version, size = sample_db
    assert size == 2520
    with database(path) as conn:
        groups = conn.execute(
            "SELECT split,COUNT(*) FROM focus_states WHERE model_version=? GROUP BY split", (version,),
        ).fetchall()
        assert dict(groups) == {"test": 540, "train": 1620, "validation": 360}
        assert conn.execute("SELECT COUNT(*) FROM focus_states WHERE changepoint_flag=1").fetchone()[0] > 0
        assert conn.execute("SELECT COUNT(*) FROM intervention_logs WHERE post_30m_switch_rate IS NOT NULL").fetchone()[0] > 0
        assert conn.execute("PRAGMA integrity_check").fetchone() == ("ok",)


def test_causal_replay_matches_saved_states_and_handles_focus_edge_cases(sample_db):
    path, version, _ = sample_db
    with database(path) as conn:
        _, stored = latest_model(conn)
        payload = json.loads(stored)
        assert payload["decoder"] == CAUSAL_DECODER
        day = max(date for date, split in payload["splits"].items() if split == "test")
        raw = pd.read_sql_query(
            "SELECT * FROM raw_minute_metrics WHERE local_date=? ORDER BY ts_minute",
            conn, params=(day,),
        ).iloc[:90]
        saved = pd.read_sql_query(
            "SELECT ts_minute,predicted_state,state_confidence FROM focus_states WHERE model_version=?",
            conn, params=(version,),
        ).set_index("ts_minute")

    # 对每个测试点只给当时已采集到的数据，状态和置信度都应与批量回放一致。
    for index in (0, 14, 22, 24, 28, 33, 77, 88):
        prefix = features(raw.iloc[:index + 1]).dropna(subset=["session_id"])
        current_session = prefix.iloc[-1]["session_id"]
        states, confidence = causal_states(prefix[prefix["session_id"].eq(current_session)], payload)
        expected = saved.loc[raw.iloc[index]["ts_minute"]]
        assert states[-1] == expected["predicted_state"]
        assert confidence[-1] == pytest.approx(expected["state_confidence"])
    assert saved.loc[raw.iloc[10:16]["ts_minute"], "predicted_state"].eq("deep_focus").all()
    assert saved.loc[raw.iloc[22:28]["ts_minute"], "predicted_state"].eq("deep_focus").all()
    assert saved.loc[raw.iloc[32:42]["ts_minute"], "predicted_state"].eq("fragmented_switch").all()


def test_imputed_switch_cannot_confirm_fragmentation(sample_db):
    path, _, _ = sample_db
    with database(path) as conn:
        _, stored = latest_model(conn)
        raw = pd.read_sql_query(
            "SELECT * FROM raw_minute_metrics ORDER BY ts_minute LIMIT 33", conn,
        )
    frame = features(raw.drop(index=29))
    assert frame.iloc[29]["is_imputed"] == 1
    assert frame.iloc[29]["category_switches"] >= 2
    states, _ = causal_states(frame, json.loads(stored))
    assert states[29] != "fragmented_switch"
    assert states[30] != "fragmented_switch"
    assert states[31] == "fragmented_switch"


def test_dashboard(sample_db, monkeypatch):
    path, _, _ = sample_db
    monkeypatch.setenv("FOCUS_DB", str(path))
    app = AppTest.from_file(Path(__file__).resolve().parents[1] / "focus" / "dashboard.py").run(timeout=20)
    assert not app.exception
    assert len(app.metric) >= 4
    assert len(app.get("plotly_chart")) == 1
    assert any(widget.label == "查看日期" for widget in app.selectbox)
    app.segmented_control(key="focus_chart_selector").set_value("rhythm").run()
    assert not app.exception
    assert len(app.get("plotly_chart")) == 1
    assert all(widget.label != "查看日期" for widget in app.selectbox)
    app.toggle[0].set_value(False).run()
    assert not app.exception
    assert not app.get("plotly_chart")
    app.toggle[0].set_value(True).run()
    assert not app.exception
    assert app.segmented_control(key="focus_chart_selector").value == "rhythm"
    end = next(widget for widget in app.sidebar.selectbox if widget.label == "结束日期")
    end.set_value("2026-11-16").run()
    start = next(widget for widget in app.sidebar.selectbox if widget.label == "起始日期")
    start.set_value("2026-11-17").run()
    assert not app.exception
    assert next(widget for widget in app.sidebar.selectbox if widget.label == "结束日期").value == "2026-11-17"
    button = next(button for button in app.button if button.label == "保存反馈")
    button.click().run()
    assert not app.exception
    assert app.success[0].value == "已保存 0 条修改。"
    assert next(button for button in app.button if button.label == "学习我的习惯").disabled


def test_dashboard_shows_sensor_quality_and_app_role_before_training(tmp_path, monkeypatch):
    path = tmp_path / "signals.sqlite"
    monkeypatch.setenv("FOCUS_DB", str(path))
    with database(path) as conn:
        save_raw(conn, [(60, "2026-11-16", 0, "blender", "other", 0, 0, 0, 0, 0, 55, 0, 60)])
        observed = dict.fromkeys(SOURCES, 240)
        observed["keyboard"] = 0
        save_minute_signals(conn, 60, 240, observed, dict.fromkeys(SOURCES, 0),
                            {("context-a", "same_context"): 45, ("context-a", "unknown"): 15})
    dashboard = Path(__file__).resolve().parents[1] / "focus" / "dashboard.py"
    app = AppTest.from_file(dashboard).run(timeout=20)
    assert not app.exception
    quality = app.sidebar.dataframe[0].value.set_index("来源")
    assert quality.at["键盘", "状态"] == "不足"
    assert quality.at["鼠标", "状态"] == "正常"
    assert quality.at["鼠标", "事件数"] == 0
    assert any("主导应用标签：生产力" == caption.value for caption in app.sidebar.caption)
