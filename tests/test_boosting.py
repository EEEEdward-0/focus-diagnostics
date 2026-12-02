import json
import sqlite3

import pandas as pd
import pytest

from focus import context_replay
from focus.activity_evidence import EVIDENCE_FEATURES
from focus.boosting import BOOSTING, boosting_states, fit_boosting
from focus.context import with_context_relations
from focus.features import RECENT_FEATURES, features
from focus.model import STATES, analyze, split_days
from focus.personalization import read_feedback, save_feedback
from focus.store import database


def test_window_replay_and_boosting_holdout(tmp_path, monkeypatch):
    monkeypatch.setattr(context_replay, "DAYS", 8)
    monkeypatch.setattr(context_replay, "MINUTES", 8)
    path = tmp_path / "replay.sqlite"
    context_replay.write_replay(path)
    with sqlite3.connect(path) as conn:
        raw = pd.read_sql_query("SELECT * FROM raw_minute_metrics ORDER BY ts_minute", conn)
        labels = pd.read_sql_query("SELECT * FROM manual_labels", conn)
        raw = with_context_relations(conn, raw)
        frame = features(raw)
    prefix = features(raw.iloc[:5])
    pd.testing.assert_series_equal(prefix.iloc[-1][RECENT_FEATURES], frame.iloc[4][RECENT_FEATURES])
    assert frame[EVIDENCE_FEATURES].isna().all().all()
    splits = split_days(frame)
    held_out = frame[frame["local_date"].map(splits).eq("test")]
    test_times = held_out["ts_minute"]
    clean = fit_boosting(frame, labels, splits, STATES)
    altered = labels.copy()
    altered.loc[altered["ts_minute"].isin(test_times), "manual_state"] = "deep_focus"
    assert fit_boosting(frame, altered, splits, STATES)["model_json"] == clean["model_json"]
    recent = fit_boosting(frame, labels, splits, STATES, recent=True)
    assert recent["recent"] and set(boosting_states(held_out, recent)[0]).issubset(STATES)
    original = fit_boosting(frame, labels, splits, STATES, recent=False)
    original.pop("recent")  # 读取升级前落盘的模型。
    assert set(boosting_states(held_out, original)[0]).issubset(STATES)
    absent = held_out.drop(columns=["context_same", "context_other"])
    assert set(boosting_states(absent, clean)[0]).issubset(STATES)
    same_minute = held_out.iloc[:1].assign(is_imputed=1)
    pred, confidence = boosting_states(same_minute, clean)
    assert pred.tolist() == ["unknown"] and confidence.tolist() == [0]

    version, size = analyze(path, train=True, algorithm="boosting")
    assert version.startswith("xgb_context_") and size == len(frame)
    assert analyze(path) == (version, size)
    with database(path) as conn:
        assert len(read_feedback(conn)) == 0  # 回放标签不是用户反馈。
        timestamp = int(frame.iloc[0]["ts_minute"])
        save_feedback(conn, timestamp, STATES[0], STATES)
        assert read_feedback(conn) == [(timestamp, STATES[0])]
        save_feedback(conn, timestamp, STATES[1], STATES)
        assert read_feedback(conn) == [(timestamp, STATES[1])]
        save_feedback(conn, timestamp, "", STATES)
        assert len(read_feedback(conn)) == 0
    with pytest.raises(ValueError, match="at least 40 corrected minutes"):
        analyze(path, personalize=True)
    with sqlite3.connect(path) as conn:
        payload = conn.execute("SELECT payload FROM model_runs WHERE model_version=?", (version,)).fetchone()[0]
        assert json.loads(payload)["decoder"] == BOOSTING
        assert conn.execute(
            "SELECT COUNT(*) FROM focus_states WHERE model_version=?", (version,),
        ).fetchone() == (size,)
