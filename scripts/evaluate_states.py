from __future__ import annotations

import argparse
from dataclasses import dataclass
from typing import Iterable

import numpy as np
import pandas as pd
from sklearn.metrics import (
    classification_report,
    cohen_kappa_score,
    confusion_matrix,
)

DEFAULT_STATES = ["deep_focus", "fragmented_switch", "fatigue_drift"]


@dataclass
class EvaluationSummary:
    n_samples: int
    overall_accuracy: float
    cohens_kappa: float
    macro_f1: float
    weighted_f1: float
    per_class_recall: dict[str, float]
    confusion_df: pd.DataFrame
    report_text: str


def validate_and_align(
    df: pd.DataFrame,
    pred_col: str,
    true_col: str,
    labels: list[str] | None = None,
) -> tuple[pd.DataFrame, list[str]]:
    """Drop rows with missing labels and determine the ordered label list."""
    required = {pred_col, true_col}
    missing_cols = required - set(df.columns)
    if missing_cols:
        raise ValueError(f"Missing required columns: {sorted(missing_cols)}")

    clean = df.dropna(subset=[pred_col, true_col]).copy()
    clean[pred_col] = clean[pred_col].astype(str).str.strip()
    clean[true_col] = clean[true_col].astype(str).str.strip()

    if clean.empty:
        raise ValueError("No valid non-null rows remaining after filtering.")

    if labels is None:
        observed = sorted(set(clean[true_col]).union(set(clean[pred_col])))
        ordered_labels = [s for s in DEFAULT_STATES if s in observed] + [
            s for s in observed if s not in DEFAULT_STATES
        ]
    else:
        ordered_labels = list(labels)

    return clean, ordered_labels


def evaluate_hmm_states(
    df: pd.DataFrame,
    pred_col: str = "predicted_state",
    true_col: str = "manual_state",
    labels: list[str] | None = None,
) -> EvaluationSummary:
    """Compute confusion matrix and agreement metrics for HMM state predictions."""
    clean, ordered_labels = validate_and_align(df, pred_col, true_col, labels)
    y_true = clean[true_col].to_numpy()
    y_pred = clean[pred_col].to_numpy()

    cm = confusion_matrix(y_true, y_pred, labels=ordered_labels)
    confusion_df = pd.DataFrame(
        cm,
        index=[f"true:{lbl}" for lbl in ordered_labels],
        columns=[f"pred:{lbl}" for lbl in ordered_labels],
    )

    overall_accuracy = float(np.mean(y_true == y_pred))
    kappa = float(cohen_kappa_score(y_true, y_pred, labels=ordered_labels))

    report_dict = classification_report(
        y_true,
        y_pred,
        labels=ordered_labels,
        output_dict=True,
        zero_division=0,
    )
    report_text = classification_report(
        y_true,
        y_pred,
        labels=ordered_labels,
        digits=3,
        zero_division=0,
    )

    per_class_recall = {
        lbl: float(report_dict[lbl]["recall"])
        for lbl in ordered_labels
        if lbl in report_dict
    }

    return EvaluationSummary(
        n_samples=len(clean),
        overall_accuracy=overall_accuracy,
        cohens_kappa=kappa,
        macro_f1=float(report_dict["macro avg"]["f1-score"]),
        weighted_f1=float(report_dict["weighted avg"]["f1-score"]),
        per_class_recall=per_class_recall,
        confusion_df=confusion_df,
        report_text=report_text,
    )


def top_mismatches(
    df: pd.DataFrame,
    pred_col: str = "predicted_state",
    true_col: str = "manual_state",
    top_k: int = 5,
) -> pd.DataFrame:
    """Rank the most frequent (true_state -> predicted_state) error pairs."""
    clean = df.dropna(subset=[pred_col, true_col]).copy()
    mismatches = clean[clean[pred_col] != clean[true_col]]
    if mismatches.empty:
        return pd.DataFrame(columns=[true_col, pred_col, "count", "share_of_errors"])

    grouped = (
        mismatches.groupby([true_col, pred_col], as_index=False)
        .size()
        .rename(columns={"size": "count"})
        .sort_values("count", ascending=False)
        .head(top_k)
    )
    grouped["share_of_errors"] = (grouped["count"] / len(mismatches)).round(3)
    return grouped.reset_index(drop=True)


def run_demo_evaluation() -> None:
    """Run a sample evaluation on synthetic audited minutes."""
    sample_data = pd.DataFrame(
        {
            "ts_minute": range(1733120400, 1733120400 + 30 * 60, 60),
            "app_category": (
                ["ide"] * 10
                + ["browser"] * 8
                + ["im"] * 6
                + ["browser"] * 6
            ),
            "manual_state": (
                ["deep_focus"] * 9
                + ["fragmented_switch"] * 1
                + ["fragmented_switch"] * 7
                + ["fatigue_drift"] * 1
                + ["fatigue_drift"] * 6
                + ["fragmented_switch"] * 6
            ),
            "predicted_state": (
                ["deep_focus"] * 8
                + ["fragmented_switch"] * 2
                + ["fragmented_switch"] * 6
                + ["deep_focus"] * 2
                + ["fatigue_drift"] * 5
                + ["fragmented_switch"] * 1
                + ["fragmented_switch"] * 4
                + ["fatigue_drift"] * 2
            ),
        }
    )

    summary = evaluate_hmm_states(sample_data)
    print(f"Evaluated minutes: {summary.n_samples}")
    print(f"Overall Accuracy : {summary.overall_accuracy:.3f}")
    print(f"Cohen's Kappa    : {summary.cohens_kappa:.3f}")
    print(f"Macro F1         : {summary.macro_f1:.3f}")
    print(f"Weighted F1      : {summary.weighted_f1:.3f}\n")

    print("Confusion Matrix (rows = ground truth, cols = HMM prediction):")
    print(summary.confusion_df.to_string(), "\n")

    print("Classification Report:")
    print(summary.report_text)

    print("Top Error Pairs:")
    print(top_mismatches(sample_data).to_string(index=False))


def main(argv: Iterable[str] | None = None) -> None:
    parser = argparse.ArgumentParser(
        description="Evaluate HMM focus state predictions against manual labels."
    )
    parser.add_argument(
        "--csv",
        type=str,
        default=None,
        help="Path to CSV containing manual and predicted state columns.",
    )
    parser.add_argument("--true-col", type=str, default="manual_state")
    parser.add_argument("--pred-col", type=str, default="predicted_state")
    args = parser.parse_args(list(argv) if argv is not None else None)

    if args.csv is None:
        run_demo_evaluation()
        return

    df = pd.read_csv(args.csv)
    summary = evaluate_hmm_states(df, pred_col=args.pred_col, true_col=args.true_col)
    print(f"Evaluated minutes: {summary.n_samples}")
    print(f"Overall Accuracy : {summary.overall_accuracy:.3f}")
    print(f"Cohen's Kappa    : {summary.cohens_kappa:.3f}")
    print(f"Macro F1         : {summary.macro_f1:.3f}")
    print(f"Weighted F1      : {summary.weighted_f1:.3f}\n")
    print(summary.confusion_df.to_string(), "\n")
    print(summary.report_text)
    print("Top Error Pairs:")
    print(top_mismatches(df, pred_col=args.pred_col, true_col=args.true_col).to_string(index=False))


if __name__ == "__main__":
    main()
