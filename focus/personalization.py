"""用本地状态纠正训练一个轻量的梯度提升树修正层。"""

import hashlib
import json

import pandas as pd

from .boosting import BOOSTING, UNKNOWN, boosting_states, load_booster, personal_matrix

MIN_TRAIN = 24
MIN_HOLDOUT = 8


def latest_base(conn):
    return conn.execute(
        """SELECT model_version, payload FROM model_runs
        WHERE json_extract(payload, '$.decoder')=?
        AND json_type(payload, '$.personalization') IS NULL ORDER BY rowid DESC LIMIT 1""", (BOOSTING,),
    ).fetchone()


def read_feedback(conn):
    return conn.execute("SELECT ts_minute, state FROM minute_feedback ORDER BY ts_minute").fetchall()


def feedback_digest(rows):
    return hashlib.sha256(json.dumps(rows).encode("utf-8")).hexdigest()


def save_feedback(conn, timestamp, state, states):
    if state in states:
        conn.execute(
            """INSERT INTO manual_labels VALUES (?,?)
            ON CONFLICT(ts_minute) DO UPDATE SET manual_state=excluded.manual_state""", (timestamp, state),
        )
        conn.execute("INSERT OR REPLACE INTO minute_feedback VALUES (?,?)", (timestamp, state))
    elif not state:
        conn.execute("DELETE FROM manual_labels WHERE ts_minute=?", (timestamp,))


def fit_personalization(frame, feedback, base, base_version, day_split):
    import xgboost as xgb

    if len(feedback) < MIN_TRAIN + 2 * MIN_HOLDOUT:
        raise ValueError("Need at least 40 corrected minutes before learning a personal model.")
    base_end = max((day for day, split in base["splits"].items() if split in ("train", "validation")), default="")
    eligible = frame["session_id"].notna() & frame["is_imputed"].eq(0) & frame["local_date"].gt(base_end)
    labels = pd.DataFrame(feedback, columns=["ts_minute", "feedback_state"])
    rated = frame.loc[eligible].merge(labels, on="ts_minute", validate="one_to_one")
    rated = rated[rated["feedback_state"].isin(base["labels"])]
    if rated["local_date"].nunique() < 5:
        raise ValueError("Need feedback from at least five dates after the base model's validation period.")
    splits = day_split(rated)
    grouped = rated["local_date"].map(splits)
    train, valid, test = (rated[grouped.eq(split)] for split in ("train", "validation", "test"))
    if len(train) < MIN_TRAIN or min(len(valid), len(test)) < MIN_HOLDOUT or train["feedback_state"].nunique() < 2:
        raise ValueError("Need 24 training corrections across at least two states and 8 each for validation and test.")
    indices = {state: index for index, state in enumerate(base["labels"])}
    booster = load_booster(base["model_json"])
    train_set, valid_set = (
        personal_matrix(data, base, booster, data["feedback_state"].map(indices)) for data in (train, valid)
    )
    adapter = xgb.train(
        {"objective": "multi:softprob", "num_class": len(indices), "eval_metric": "mlogloss", "tree_method": "hist",
         "max_depth": 2, "min_child_weight": 2, "lambda": 8, "eta": 0.15, "nthread": 1, "seed": 17},
        train_set, num_boost_round=48, evals=[(valid_set, "validation")], early_stopping_rounds=8, verbose_eval=False,
    )
    personal = {
        "base_version": base_version, "feedback_digest": feedback_digest(feedback),
        "train_count": len(train), "validation_count": len(valid), "test_count": len(test),
        "test_start": test["local_date"].min(), "test_end": test["local_date"].max(),
        "model_json": adapter[:adapter.best_iteration + 1].save_raw(raw_format="json").decode("utf-8"),
    }
    payload = {**base, "personalization": personal, "splits": splits}
    base_prediction, _ = boosting_states(test, base)
    new_prediction, _ = boosting_states(test, payload)
    truth = test["feedback_state"].to_numpy()
    original, improved = int((base_prediction == truth).sum()), int((new_prediction == truth).sum())
    base_coverage = float((base_prediction != UNKNOWN).mean())
    personal_coverage = float((new_prediction != UNKNOWN).mean())
    false_alerts = (truth == "deep_focus") & (new_prediction == "fragmented_switch") & (base_prediction != "fragmented_switch")
    if improved - original < 2 or personal_coverage < base_coverage or false_alerts.any():
        raise ValueError(
            f"Personal model not activated. Later feedback: {original}/{len(test)} baseline, "
            f"{improved}/{len(test)} personal. Need two more correct predictions, no coverage loss "
            "and no newly misclassified deep-focus minutes marked as frequent switching."
        )
    personal.update(base_correct=original, personal_correct=improved,
                    base_coverage=base_coverage, personal_coverage=personal_coverage)
    return payload
