"""在固定的时间切分上对比行为模型和自动上下文模型。"""

import numpy as np
import pandas as pd
from sklearn.metrics import f1_score

from .activity_evidence import EVIDENCE_FEATURES
from .boosting import UNKNOWN, boosting_states, fit_boosting
from .context import usable_history, with_context_relations
from .features import CONTEXT_FEATURES, features
from .model import STATES, split_days
from .store import database


def paired_interval(scored):
    # 按天重抽样，保留同一天内分钟之间的相关性。
    daily = scored.groupby("local_date")["delta"].agg(["sum", "size"]).to_numpy()
    if len(daily) < 2:
        return None
    rng = np.random.default_rng(17)
    draws = daily[rng.integers(0, len(daily), size=(3000, len(daily)))].sum(axis=1)
    return tuple(np.quantile(draws[:, 0] / draws[:, 1], (0.025, 0.975)))


def benchmark_context(path, replay=False, activity=False):
    if replay:
        from .context_replay import write_replay
        write_replay(path, activity=activity)
    with database(path) as conn:
        raw = pd.read_sql_query("SELECT * FROM raw_minute_metrics ORDER BY ts_minute", conn)
        raw = with_context_relations(conn, usable_history(conn, raw))
        labels = pd.read_sql_query("SELECT ts_minute,manual_state FROM manual_labels", conn)
        synthetic = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='synthetic_context'"
        ).fetchone()
        scenarios = pd.read_sql_query("SELECT * FROM synthetic_context", conn) if synthetic else None
    frame = features(raw)
    active = frame[frame["session_id"].notna() & frame["is_imputed"].eq(0)]
    splits = split_days(active)
    tests = active[active["local_date"].map(splits).eq("test")]
    tests = tests.merge(labels, on="ts_minute")
    tests = tests[tests["manual_state"].isin(STATES)]
    if tests.empty:
        raise ValueError("No test labels on the final held-out dates.")
    if not tests[CONTEXT_FEATURES].gt(0).any().any():
        raise ValueError("The test labels have no automatically observed context to evaluate.")
    if activity and not tests[EVIDENCE_FEATURES].gt(0).any().any():
        raise ValueError("The test labels have no page or scroll events to evaluate.")
    truth = tests["manual_state"].to_numpy()
    rows, matches = [], []
    print("Site: synthetic window-event replay" if replay else
          "Site: synthetic corpus" if synthetic else "Site: local annotated session database")
    for use_context in (False, True):
        payload = fit_boosting(frame, labels, splits, STATES, use_context, recent=False, activity=False)
        predicted, _ = boosting_states(tests, payload)
        correct = predicted == truth
        matches.append(correct)
        focus, fragmented = truth == "deep_focus", truth == "fragmented_switch"
        alerted = predicted == "fragmented_switch"
        rows.append({
            "features": "behavior+context" if use_context else "behavior",
            "rounds": payload["rounds"], "accuracy": correct.mean(),
            "macro_f1": f1_score(truth, predicted, labels=STATES, average="macro", zero_division=0),
            "false_fragment": alerted[focus].mean() if focus.any() else np.nan,
            "fragment_recall": alerted[fragmented].mean() if fragmented.any() else np.nan,
        })
    scored = tests.assign(base_correct=matches[0], context_correct=matches[1],
                          delta=matches[1].astype(int) - matches[0].astype(int))
    known = scored[CONTEXT_FEATURES].max(axis=1).gt(0).mean()
    print(f"Test: {scored['local_date'].nunique()} days, {len(scored)} labeled minutes, "
          f"{known:.1%} with positive context evidence")
    print(pd.DataFrame(rows).to_string(index=False, float_format=lambda number: f"{number:.3f}"))
    interval = paired_interval(scored)
    print(f"Accuracy difference: {100 * scored['delta'].mean():+.2f} pp")
    if interval is not None:
        print(f"95% paired day-bootstrap interval: [{100 * interval[0]:+.2f}, {100 * interval[1]:+.2f}] pp")
    if scenarios is not None:
        breakdown = scored.merge(scenarios, on="ts_minute").groupby("scenario").agg(
            minutes=("delta", "size"), behavior=("base_correct", "mean"), with_context=("context_correct", "mean"),
        )
        print(breakdown.to_string(float_format=lambda number: f"{number:.3f}"))
    if activity:
        payload = fit_boosting(frame, labels, splits, STATES, recent=False, activity=True)
        forced, _ = boosting_states(tests, payload, abstain=False)
        selective, _ = boosting_states(tests, payload)
        scored = scored.assign(
            activity_correct=forced == truth, decided=selective != UNKNOWN, selective_correct=selective == truth,
        )
        print(f"Activity evidence: validation confidence threshold {payload['confidence_threshold']:.2f}")
        groups = [("all", scored)]
        if scenarios is not None:
            groups.extend(scored.merge(scenarios, on="ts_minute").groupby("scenario"))
        summary = [
            {"scenario": name, "minutes": len(group), "old_accuracy": group["context_correct"].mean(),
             "activity_accuracy": group["activity_correct"].mean(), "coverage": group["decided"].mean(),
             "covered_accuracy": group.loc[group["decided"], "selective_correct"].mean()}
            for name, group in groups
        ]
        print(pd.DataFrame(summary).to_string(index=False, float_format=lambda number: f"{number:.3f}"))
