"""固定训练切分，复测加入短时特征后的梯度提升树。"""

import argparse
from pathlib import Path

import pandas as pd
from sklearn.metrics import accuracy_score, f1_score

from focus.boosting import boosting_states, fit_boosting
from focus.context import usable_history, with_context_relations
from focus.features import features
from focus.model import STATES, split_days
from focus.store import database


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("db", type=Path)
    parser.add_argument("--without-context", action="store_true")
    parser.add_argument("--training-days", type=int, help="Also test training on the earliest N training dates")
    args = parser.parse_args()
    with database(args.db) as conn:
        raw = pd.read_sql_query("SELECT * FROM raw_minute_metrics ORDER BY ts_minute", conn)
        frame = features(with_context_relations(conn, usable_history(conn, raw)))
        labels = pd.read_sql_query("SELECT ts_minute, manual_state FROM manual_labels", conn)
    active = frame[frame["session_id"].notna() & frame["is_imputed"].eq(0)]
    splits = split_days(active)
    test = active[active["local_date"].map(splits).eq("test")].merge(labels, on="ts_minute")
    test = test[test["manual_state"].isin(STATES)]
    if test.empty:
        parser.error("No test labels on the final held-out dates.")
    original, recent = (
        fit_boosting(frame, labels, splits, STATES, not args.without_context, recent=profile, activity=False)
        for profile in (False, True)
    )
    selected = max((original, recent), key=lambda model: model["validation_accuracy"])
    models = [("original", original), ("selected", selected)]
    if args.training_days is not None:
        train_days = [day for day, split in splits.items() if split == "train"]
        if not 0 < args.training_days < len(train_days):
            parser.error("--training-days must be smaller than the full training split and at least 1.")
        excluded = set(train_days[args.training_days:])
        limited = {day: split for day, split in splits.items() if day not in excluded}
        short = fit_boosting(frame, labels, limited, STATES, not args.without_context,
                             recent=selected["recent"], activity=False)
        models.append((f"selected_{args.training_days}d", short))
    print(f"Test: {test['local_date'].nunique()} days, {len(test)} labeled minutes")
    print(f"Selected by validation accuracy: {'recent' if selected['recent'] else 'original'}")
    truth = test["manual_state"]
    focus, fragmented = truth.eq("deep_focus"), truth.eq("fragmented_switch")
    rows = []
    for name, model in models:
        prediction, _ = boosting_states(test, model)
        predicted_fragment = prediction == "fragmented_switch"
        rows.append({
            "model": name, "recent": model["recent"],
            "rounds": model["rounds"], "validation_accuracy": model["validation_accuracy"],
            "test_accuracy": accuracy_score(truth, prediction),
            "macro_f1": f1_score(truth, prediction, labels=STATES, average="macro", zero_division=0),
            "false_fragment": predicted_fragment[focus].mean() if focus.any() else float("nan"),
            "fragment_recall": predicted_fragment[fragmented].mean() if fragmented.any() else float("nan"),
        })
    print(pd.DataFrame(rows).to_string(index=False, float_format=lambda value: f"{value:.4f}"))


if __name__ == "__main__":
    main()
