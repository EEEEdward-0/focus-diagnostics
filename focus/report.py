import json

import pandas as pd

from scripts.benchmark_baseline import compare_models, compute_stability_metrics, rule_baseline_predict
from scripts.evaluate_states import evaluate_hmm_states, top_mismatches

from .boosting import BOOSTING, UNKNOWN
from .model import RULE, latest_model
from .store import database


def report(path, split, csv):
    with database(path) as conn:
        run = latest_model(conn)
        version = run[0] if run else RULE
        payload = json.loads(run[1]) if run else {}
        boosted = payload.get("decoder") == BOOSTING
        frame = pd.read_sql_query(
            """SELECT f.*,s.predicted_state,s.predicted_state AS hmm_state,s.split,
            CASE WHEN ? THEN p.state ELSE l.manual_state END AS manual_state
            FROM feature_minute_vectors f JOIN focus_states s USING (ts_minute)
            LEFT JOIN manual_labels l USING (ts_minute)
            LEFT JOIN minute_feedback p USING (ts_minute)
            WHERE s.model_version=? AND f.session_id IS NOT NULL
            AND (?='all' OR s.split=?) ORDER BY ts_minute""",
            conn, params=(int("personalization" in payload), version, split, split),
        )
    if frame.empty or frame["manual_state"].notna().sum() == 0:
        raise ValueError("No evaluated labels in this split. Use the dashboard to label minutes or select --split all.")
    frame["rule_state"] = rule_baseline_predict(frame)
    if csv:
        frame.to_csv(csv, index=False, encoding="utf-8-sig")
    summary = evaluate_hmm_states(frame)
    print(f"Model: {version} | Split: {split} | Labels: {summary.n_samples}")
    if personal := payload.get("personalization"):
        print(f"Activation holdout: {personal['test_start']} to {personal['test_end']} | "
              f"Base: {personal['base_correct']}/{personal['test_count']} | "
              f"Personal: {personal['personal_correct']}/{personal['test_count']}")
    print(f"Accuracy: {summary.overall_accuracy:.3f} | Kappa: {summary.cohens_kappa:.3f}")
    if payload.get("activity"):
        labeled = frame.dropna(subset=["manual_state"])
        decided = labeled[labeled["predicted_state"].ne(UNKNOWN)]
        covered_accuracy = decided["predicted_state"].eq(decided["manual_state"]).mean()
        print(f"Coverage: {len(decided) / len(labeled):.3f} | Accuracy on decided minutes: {covered_accuracy:.3f}")
    print(summary.confusion_df.to_string())
    print(summary.report_text)
    print(top_mismatches(frame).to_string(index=False))
    if run:
        # 分类指标只用有人工标签的分钟，稳定性则保留完整会话，避免抽样制造虚假跳变。
        comparison = compare_models(frame).drop(
            columns=["Triggers_Per_Hr", "State_Flips_Per_Hr", "Mean_Dwell_Min"],
        )
        if boosted:
            comparison["Detector"] = comparison["Detector"].replace({"HMM_Detector": "Gradient_Boosting"})
        print(comparison.to_string(index=False))
        print("Stability on full contiguous sequences (including unlabeled minutes):")
        for name, col in (("Rule", "rule_state"), ("Gradient boosting" if boosted else "HMM", "hmm_state")):
            flips, dwell = compute_stability_metrics(frame[col], frame["session_id"])
            alerted = frame[col].eq("fragmented_switch")
            rising = alerted & (~alerted.shift(fill_value=False) | frame["session_id"].ne(frame["session_id"].shift()))
            print(f"{name}: {flips:.2f} flips/hr, {dwell:.2f} min mean dwell, {rising.sum() * 60 / len(frame):.2f} alert starts/hr")
