from __future__ import annotations

import argparse
from dataclasses import dataclass
from typing import Iterable

import numpy as np
import pandas as pd
from sklearn.metrics import cohen_kappa_score, f1_score

DEFAULT_STATES = ["deep_focus", "fragmented_switch", "fatigue_drift"]


@dataclass
class DetectorBenchmark:
    name: str
    n_minutes: int
    accuracy: float
    cohens_kappa: float
    macro_f1: float
    false_alert_rate: float
    alert_recall: float
    alerts_per_hour: float
    state_flips_per_hour: float
    mean_dwell_minutes: float


def rule_baseline_predict(
    df: pd.DataFrame,
    switch_col: str = "switch_rate_5m",
    input_col: str = "input_intensity_5m",
    high_switch_threshold: float = 3.0,
    low_input_threshold: float = 0.25,
) -> pd.Series:
    """
    Simple threshold rule baseline:
    - switch_rate_5m >= high_switch_threshold -> 'fragmented_switch'
    - input_intensity_5m <= low_input_threshold -> 'fatigue_drift'
    - otherwise -> 'deep_focus'
    """
    preds = np.full(len(df), "deep_focus", dtype=object)
    preds[df[input_col].to_numpy() <= low_input_threshold] = "fatigue_drift"
    preds[df[switch_col].to_numpy() >= high_switch_threshold] = "fragmented_switch"
    return pd.Series(preds, index=df.index)


def compute_stability_metrics(
    states: pd.Series,
    session_ids: pd.Series | None = None,
) -> tuple[float, float]:
    """
    Compute:
    1. state_flips_per_hour: state transitions per 60 active minutes within sessions.
    2. mean_dwell_minutes: average contiguous run length of a predicted state.
    """
    if len(states) == 0:
        return 0.0, 0.0

    if session_ids is None:
        session_ids = pd.Series(["default"] * len(states), index=states.index)

    total_flips = 0
    run_lengths: list[int] = []

    for _, group_states in states.groupby(session_ids, sort=False):
        vals = group_states.to_numpy()
        if len(vals) == 0:
            continue
        changes = vals[1:] != vals[:-1]
        total_flips += int(np.sum(changes))

        run_len = 1
        for is_change in changes:
            if is_change:
                run_lengths.append(run_len)
                run_len = 1
            else:
                run_len += 1
        run_lengths.append(run_len)

    flips_per_hour = (total_flips / len(states)) * 60.0
    mean_dwell = float(np.mean(run_lengths)) if run_lengths else 0.0
    return float(flips_per_hour), mean_dwell


def benchmark_detector(
    df: pd.DataFrame,
    name: str,
    pred_col: str,
    true_col: str = "manual_state",
    session_col: str | None = "session_id",
    alert_states: tuple[str, ...] = ("fragmented_switch",),
) -> DetectorBenchmark:
    """Evaluate a single detector on accuracy, false alert rate, and stability."""
    y_true = df[true_col].astype(str).to_numpy()
    y_pred = df[pred_col].astype(str).to_numpy()

    accuracy = float(np.mean(y_true == y_pred))
    kappa_labels = [*DEFAULT_STATES, "unknown"] if "unknown" in y_pred else DEFAULT_STATES
    kappa = float(cohen_kappa_score(y_true, y_pred, labels=kappa_labels))
    macro_f1 = float(
        f1_score(y_true, y_pred, labels=DEFAULT_STATES, average="macro", zero_division=0)
    )

    pred_alert = np.isin(y_pred, alert_states)
    true_alert = np.isin(y_true, alert_states)
    true_focus = y_true == "deep_focus"

    false_alert_rate = (
        float(np.sum(pred_alert & true_focus) / np.sum(true_focus))
        if np.sum(true_focus) > 0
        else 0.0
    )
    alert_recall = (
        float(np.sum(pred_alert & true_alert) / np.sum(true_alert))
        if np.sum(true_alert) > 0
        else 0.0
    )

    session_series = (
        df[session_col]
        if (session_col and session_col in df.columns)
        else pd.Series(["s0"] * len(df), index=df.index)
    )
    rising_triggers = 0
    for idx in df.groupby(session_series, sort=False).groups.values():
        seg = pred_alert[df.index.get_indexer(idx)]
        if len(seg) > 0:
            rising_triggers += int(seg[0]) + int(np.sum(seg[1:] & ~seg[:-1]))

    alerts_per_hour = (rising_triggers / len(df)) * 60.0
    flips_per_hour, mean_dwell = compute_stability_metrics(
        df[pred_col].astype(str), session_series
    )

    return DetectorBenchmark(
        name=name,
        n_minutes=len(df),
        accuracy=accuracy,
        cohens_kappa=kappa,
        macro_f1=macro_f1,
        false_alert_rate=false_alert_rate,
        alert_recall=alert_recall,
        alerts_per_hour=float(alerts_per_hour),
        state_flips_per_hour=flips_per_hour,
        mean_dwell_minutes=mean_dwell,
    )


def compare_models(
    df: pd.DataFrame,
    hmm_col: str = "hmm_state",
    rule_col: str = "rule_state",
    true_col: str = "manual_state",
    session_col: str | None = "session_id",
) -> pd.DataFrame:
    """Return a side-by-side comparison table of HMM vs. Rule Baseline."""
    clean = df.dropna(subset=[hmm_col, rule_col, true_col]).copy()
    results = [
        benchmark_detector(clean, "Rule_Baseline", rule_col, true_col, session_col),
        benchmark_detector(clean, "HMM_Detector", hmm_col, true_col, session_col),
    ]
    rows = [
        {
            "Detector": r.name,
            "Minutes": r.n_minutes,
            "Accuracy": round(r.accuracy, 3),
            "Cohen_Kappa": round(r.cohens_kappa, 3),
            "Macro_F1": round(r.macro_f1, 3),
            "False_Alert_Rate": round(r.false_alert_rate, 3),
            "Alert_Recall": round(r.alert_recall, 3),
            "Triggers_Per_Hr": round(r.alerts_per_hour, 2),
            "State_Flips_Per_Hr": round(r.state_flips_per_hour, 2),
            "Mean_Dwell_Min": round(r.mean_dwell_minutes, 2),
        }
        for r in results
    ]
    return pd.DataFrame(rows)


def generate_synthetic_session(seed: int = 42, n_minutes: int = 180) -> pd.DataFrame:
    """Simulate 3 hours of behavioral minutes with brief doc-lookup spikes."""
    rng = np.random.default_rng(seed)
    true_states = (
        ["deep_focus"] * 65
        + ["fragmented_switch"] * 35
        + ["deep_focus"] * 50
        + ["fatigue_drift"] * 30
    )[:n_minutes]

    switch_rate = []
    input_intensity = []
    hmm_pred = []

    for i, st in enumerate(true_states):
        if st == "deep_focus":
            if i in (20, 21, 115, 116):
                sw = rng.uniform(3.2, 4.2)
            else:
                sw = rng.uniform(0.2, 1.4)
            inp = rng.uniform(0.65, 1.0)
            hmm_pred.append("deep_focus" if rng.random() > 0.04 else "fragmented_switch")
        elif st == "fragmented_switch":
            sw = rng.uniform(2.8, 5.5)
            inp = rng.uniform(0.35, 0.75)
            hmm_pred.append("fragmented_switch" if rng.random() > 0.10 else "deep_focus")
        else:
            sw = rng.uniform(0.5, 2.2)
            inp = rng.uniform(0.05, 0.32)
            hmm_pred.append("fatigue_drift" if rng.random() > 0.12 else "fragmented_switch")

        switch_rate.append(sw)
        input_intensity.append(inp)

    df = pd.DataFrame(
        {
            "ts_minute": range(1733120400, 1733120400 + n_minutes * 60, 60),
            "session_id": ["session_1"] * n_minutes,
            "switch_rate_5m": switch_rate,
            "input_intensity_5m": input_intensity,
            "manual_state": true_states,
            "hmm_state": hmm_pred,
        }
    )
    df["rule_state"] = rule_baseline_predict(df)
    return df


def main(argv: Iterable[str] | None = None) -> None:
    parser = argparse.ArgumentParser(
        description="Compare HMM focus state detector vs. window-switch threshold rule."
    )
    parser.add_argument(
        "--csv",
        type=str,
        default=None,
        help="Optional CSV with manual_state, hmm_state, and feature columns.",
    )
    parser.add_argument("--switch-threshold", type=float, default=3.0)
    parser.add_argument("--input-threshold", type=float, default=0.25)
    args = parser.parse_args(list(argv) if argv is not None else None)

    if args.csv is None:
        df = generate_synthetic_session()
        print("Running benchmark on synthetic 3-hour work session (with doc-lookup spikes)...\n")
    else:
        df = pd.read_csv(args.csv)
        if "rule_state" not in df.columns:
            df["rule_state"] = rule_baseline_predict(
                df,
                high_switch_threshold=args.switch_threshold,
                low_input_threshold=args.input_threshold,
            )

    summary_df = compare_models(df)
    print(summary_df.to_string(index=False))

    rule_row = summary_df.loc[summary_df["Detector"] == "Rule_Baseline"].iloc[0]
    hmm_row = summary_df.loc[summary_df["Detector"] == "HMM_Detector"].iloc[0]

    print("\nKey Takeaways:")
    print(
        f"- Accuracy lift        : {hmm_row['Accuracy'] - rule_row['Accuracy']:+.3f} "
        f"(Kappa {hmm_row['Cohen_Kappa'] - rule_row['Cohen_Kappa']:+.3f})"
    )
    print(
        f"- False Alert Rate diff: {hmm_row['False_Alert_Rate'] - rule_row['False_Alert_Rate']:+.3f} "
        "(lower = fewer interruptions during true deep focus)"
    )
    print(
        f"- State Flips / Hour   : {rule_row['State_Flips_Per_Hr']:.2f} (Rule) -> "
        f"{hmm_row['State_Flips_Per_Hr']:.2f} (HMM) "
        f"(Mean dwell: {rule_row['Mean_Dwell_Min']:.1f}m -> {hmm_row['Mean_Dwell_Min']:.1f}m)"
    )


if __name__ == "__main__":
    main()
