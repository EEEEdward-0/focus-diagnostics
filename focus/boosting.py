"""支持缺失值的监督式梯度提升树，模型以 XGBoost JSON 保存。"""

import numpy as np

from .activity_evidence import EVIDENCE_FEATURES
from .app_roles import ROLE_NAMES
from .features import CONTEXT_FEATURES, RECENT_FEATURES, behavior_matrix

BOOSTING = "xgboost_v1"
UNKNOWN = "unknown"


def matrix(frame, use_context, recent=False, activity=False):
    extra = [
        *(CONTEXT_FEATURES if use_context else []), *(RECENT_FEATURES if recent else []),
        *(EVIDENCE_FEATURES if activity else []),
    ]
    return np.column_stack((behavior_matrix(frame), frame.reindex(columns=extra).to_numpy(dtype=float)))


def fit_boosting(frame, labels, splits, states, use_context=True, recent=None, activity=None):
    import xgboost as xgb

    observed = frame[frame["session_id"].notna() & frame["is_imputed"].eq(0)]
    labeled = observed.merge(labels[["ts_minute", "manual_state"]], on="ts_minute", validate="one_to_one")
    labeled = labeled[labeled["manual_state"].isin(states)]
    dates = labeled["local_date"].map(splits)
    train, valid = labeled[dates.eq("train")], labeled[dates.eq("validation")]
    if len(valid) < 10 or any(train["manual_state"].eq(state).sum() < 10 for state in states):
        raise ValueError("Gradient boosting requires 10 training labels per state and 10 validation labels.")
    if use_context and not train.reindex(columns=CONTEXT_FEATURES).gt(0).any().any():
        raise ValueError("No training labels with automatic context. Collect context or use --without-context.")
    identifiers = {name: index for index, name in enumerate(states)}
    has_activity = train.reindex(columns=EVIDENCE_FEATURES).gt(0).any().any()
    if activity and not has_activity:
        raise ValueError("No training labels with page or scroll events.")
    if activity is None:
        activity_options = (False, True) if use_context and has_activity else (False,)
    else:
        activity_options = (activity,)
    recent_options = (False, True) if recent is None else (recent,)
    candidates = []
    for use_recent, use_activity in [(r, a) for a in activity_options for r in recent_options]:
        train_set, valid_set = (
            xgb.DMatrix(matrix(split, use_context, use_recent, use_activity),
                        label=split["manual_state"].map(identifiers), nthread=1)
            for split in (train, valid)
        )
        booster = xgb.train(
            {"objective": "multi:softprob", "num_class": len(states), "eval_metric": "mlogloss", "tree_method": "hist",
             "max_depth": 4, "min_child_weight": 8, "eta": 0.07, "lambda": 2, "nthread": 1, "seed": 17},
            train_set, num_boost_round=160, evals=[(valid_set, "validation")],
            early_stopping_rounds=12, verbose_eval=False,
        )
        rounds = booster.best_iteration + 1
        validation_logloss = booster.best_score
        booster = booster[:rounds]
        probabilities = booster.predict(valid_set)
        correct = probabilities.argmax(axis=1) == valid_set.get_label()
        accuracy = float(correct.mean())
        threshold = 0.0
        if use_activity:
            confidence = probabilities.max(axis=1)
            # 验证集上至少保留八成覆盖率，且必须提高已判定分钟的准确率。
            for cutoff in (0.55, 0.60, 0.65, 0.70):
                known = confidence >= cutoff
                if known.mean() >= 0.8 and correct[known].mean() >= accuracy + 0.02:
                    threshold = cutoff
        candidates.append({
            "decoder": BOOSTING, "labels": list(states), "context": use_context, "recent": use_recent, "rounds": rounds,
            "activity": use_activity, "confidence_threshold": threshold,
            "validation_accuracy": accuracy, "validation_logloss": validation_logloss,
            "model_json": booster.save_raw(raw_format="json").decode("utf-8"),
        })
    # 同分时保留原特征集。测试日期不会传入早停、特征组选择或模型拟合。
    return max(candidates, key=lambda model: model["validation_accuracy"])


def load_booster(model_json):
    import xgboost as xgb

    booster = xgb.Booster(params={"nthread": 1})
    booster.load_model(bytearray(model_json, "utf-8"))
    return booster


def model_matrix(frame, payload):
    return matrix(frame, payload["context"], payload.get("recent", False), payload.get("activity", False))


def personal_matrix(frame, payload, base, labels=None):
    import xgboost as xgb

    behavior = model_matrix(frame, payload)
    logit = base.inplace_predict(behavior, predict_type="margin")
    app = frame["app_role"].to_numpy()
    data = np.column_stack((behavior, logit, *(app == role for role in ROLE_NAMES)))
    return xgb.DMatrix(data, label=labels, base_margin=logit, nthread=1)


def boosting_states(frame, payload, abstain=True):
    states = np.full(len(frame), UNKNOWN, dtype=object)
    confidence = np.zeros(len(frame))
    observed = frame["is_imputed"].eq(0).to_numpy()
    if observed.any():
        booster = load_booster(payload["model_json"])
        actual = frame.iloc[observed]
        if "personalization" in payload:
            adapter = load_booster(payload["personalization"]["model_json"])
            probabilities = adapter.predict(personal_matrix(actual, payload, booster))
        else:
            probabilities = booster.inplace_predict(model_matrix(actual, payload))
        states[observed] = np.asarray(payload["labels"])[probabilities.argmax(axis=1)]
        confidence[observed] = probabilities.max(axis=1)
        if abstain:
            states[confidence < payload.get("confidence_threshold", 0)] = UNKNOWN
    return states, confidence
