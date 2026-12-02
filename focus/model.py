import itertools
import json
import time
from collections import deque
from uuid import uuid4

import numpy as np
import pandas as pd
import ruptures as rpt
from hmmlearn.hmm import GaussianHMM
from scipy.special import logsumexp
from sklearn.preprocessing import RobustScaler

from .app_roles import APP_PRIOR_VERSION, role_log_bias
from .boosting import BOOSTING, boosting_states, fit_boosting
from .context import usable_history, with_context_relations
from .features import FEATURE_COLUMNS, MODEL_FEATURES, behavior_matrix, features
from .personalization import feedback_digest, fit_personalization, latest_base, read_feedback
from .store import database, save_features

STATES = ("deep_focus", "fragmented_switch", "fatigue_drift")
RULE = "rule_v1"
CAUSAL_DECODER = "causal_v2"


def split_days(active):
    dates = sorted(active["local_date"].unique())
    if len(dates) < 3:
        raise ValueError("HMM training requires at least three active dates.")
    train_end = max(1, min(int(len(dates) * 0.70), len(dates) - 2))
    valid_end = max(train_end + 1, min(int(len(dates) * 0.85), len(dates) - 1))
    return {
        day: "train" if i < train_end else "validation" if i < valid_end else "test"
        for i, day in enumerate(dates)
    }


def observations(frame, payload):
    if payload.get("decoder") == CAUSAL_DECODER:
        return behavior_matrix(frame)
    return frame[MODEL_FEATURES].to_numpy(dtype=float, copy=True)


def transform(frame, payload):
    return np.clip(
        (observations(frame, payload) - payload["center"]) / payload["scale"], -5, 5,
    )


def lengths(frame):
    starts = frame["session_id"].ne(frame["session_id"].shift()) | frame["ts_minute"].diff().ne(60)
    return frame.groupby(starts.cumsum(), sort=False).size().tolist()


def fit(active, splits):
    observed = active[active["is_imputed"].eq(0)]
    train = observed[observed["local_date"].map(splits).eq("train")]
    valid = observed[observed["local_date"].map(splits).eq("validation")]
    if len(train) < 30 or len(valid) < 10:
        raise ValueError("HMM needs at least 30 training and 10 validation minutes.")
    # 缩放参数只从训练日期估计，验证和推断共用同一组参数。
    payload = {"decoder": CAUSAL_DECODER, "app_prior": APP_PRIOR_VERSION}
    scaler = RobustScaler().fit(observations(train, payload))
    payload.update(center=scaler.center_.tolist(), scale=scaler.scale_.tolist())
    x, y = transform(train, payload), transform(valid, payload)
    if len(np.unique(x, axis=0)) < 4:
        raise ValueError("HMM needs at least four distinct training feature vectors.")
    best = {}
    train_lengths, valid_lengths = lengths(train), lengths(valid)
    for k in (3, 4):
        # 对角线先验略高，使模型在观察较少时倾向于维持当前状态。
        prior = np.full((k, k), 1.1) + np.eye(k) * 2
        for seed in (11, 23, 47):
            model = GaussianHMM(
                k, covariance_type="diag", n_iter=70, random_state=seed,
                transmat_prior=prior, implementation="scaling",
            ).fit(x, train_lengths)
            score = model.score(y, valid_lengths) / len(y)
            if np.isfinite(score) and (k not in best or score > best[k][0]):
                best[k] = (score, model)
    if 3 not in best:
        raise ValueError("HMM training produced no finite three-state model.")
    _, model = best[3]
    means = model.means_
    switch, _, cross, inputs, _, active_ratio, dwell, cross_rate = means.T
    semantic = np.column_stack((
        -switch + 1.35 * active_ratio + 0.6 * dwell,
        switch + 0.5 * cross + cross_rate,
        -inputs - 1.5 * active_ratio,
    ))
    # 训练得到的状态编号没有固定语义，选择总分最高的一对一标签映射。
    mapping = max(itertools.permutations(range(3)), key=lambda p: semantic[range(3), p].sum())
    payload.update(
        labels=[STATES[i] for i in mapping],
        start=model.startprob_.tolist(), transition=model.transmat_.tolist(),
        means=means.tolist(), covariance=model.covars_.diagonal(axis1=1, axis2=2).tolist(),
        candidates={
            str(k): {"validation_loglik_per_min": score,
                     "aic": candidate.aic(x, train_lengths),
                     "bic": candidate.bic(x, train_lengths)}
            for k, (score, candidate) in best.items()
        },
    )
    return payload


def restore(payload):
    model = GaussianHMM(3, covariance_type="diag", implementation="scaling")
    model.startprob_ = np.array(payload["start"])
    model.transmat_ = np.array(payload["transition"])
    model.means_ = np.array(payload["means"])
    model.covars_ = np.array(payload["covariance"])
    return model


def causal_states(frame, payload):
    """逐分钟计算过滤后验，离线回放和实时触发共用。"""
    matrix = transform(frame, payload)
    means = np.asarray(payload["means"])
    variances = np.maximum(payload["covariance"], 1e-9)
    emissions = -0.5 * (
        np.log(2 * np.pi * variances) + (matrix[:, None, :] - means) ** 2 / variances
    ).sum(axis=2)
    with np.errstate(divide="ignore"):
        start = np.log(payload["start"])
        transition = np.log(payload["transition"])
    modern = payload.get("decoder") == CAUSAL_DECODER
    imputed = frame["is_imputed"].to_numpy(dtype=bool)
    labels = np.asarray(payload["labels"])
    focused, fragmented, fatigue = (int(np.flatnonzero(labels == label)[0]) for label in STATES)
    if payload.get("app_prior") == APP_PRIOR_VERSION:
        # 加权只改变本分钟的少量证据，不改写将来或依赖事后任务标注。
        tag_bias = np.asarray([role_log_bias(role, relation)
                               for role, relation in zip(frame["app_role"], frame["context_relation"])])
        if len(tag_bias):
            emissions[:, [focused, fragmented, fatigue]] += tag_bias
    states, confidence = [], []
    # 使用会话 ID 重置先验。短缺口仍按状态转移推进，但不重用上一分钟的输入证据。
    sessions = frame["session_id"].to_numpy()
    last_session = confirmed = None
    streak = 0
    switch_evidence = deque(maxlen=3)
    if modern:
        windows = frame["window_switches"].to_numpy()
        categories = frame["category_switches"].to_numpy()
        activity = frame["active_ratio_5m"].to_numpy()
    for index, (session, emission) in enumerate(zip(sessions, emissions)):
        if session != last_session:
            filtered = start.copy()
            confirmed, streak = None, 0
            switch_evidence.clear()
        else:
            filtered = logsumexp(filtered[:, None] + transition, axis=0)
        filtered = filtered + (0 if modern and imputed[index] else emission)
        filtered -= logsumexp(filtered)
        ranking = np.argsort(-filtered, kind="stable")
        candidate = int(ranking[0])
        if not modern:
            confirmed = candidate
        else:
            switch_evidence.append(not imputed[index] and windows[index] >= 4 and categories[index] >= 2)
            if imputed[index]:
                streak = 0
            else:
                streak = streak + 1 if candidate == fragmented else 0
                # 单次密集查询会在滚动特征里重复出现，确认前核对两分钟的实际切换。
                if candidate == fragmented and not (streak >= 2 and sum(switch_evidence) >= 2):
                    candidate = next(int(state) for state in ranking if state != fragmented)
                # 输入少但持续在线时，避免仅凭低输入将阅读归为疲劳。
                if candidate == fatigue and activity[index] >= 0.65:
                    candidate = focused
                confirmed = candidate
        selected = confirmed if confirmed is not None else candidate
        states.append(labels[selected])
        confidence.append(float(np.exp(filtered[selected])))
        last_session = session
    return np.asarray(states), np.asarray(confidence)


def rule(frame, switch_threshold=3, input_threshold=0.25):
    return np.select(
        [frame["switch_rate_5m"].ge(switch_threshold), frame["input_intensity_5m"].le(input_threshold)],
        ["fragmented_switch", "fatigue_drift"], default="deep_focus",
    )


def latest_model(conn):
    return conn.execute(
        "SELECT model_version,payload FROM model_runs ORDER BY rowid DESC LIMIT 1"
    ).fetchone()


def diagnose(raw, frame, version, payload=None, splits=None):
    active = frame[frame["session_id"].notna()]
    states = pd.Series("idle", index=frame.index)
    confidence = pd.Series(1.0, index=frame.index)
    if len(active):
        if payload is None:
            states.loc[active.index] = rule(active)
            confidence.loc[active.index] = 0.0
        elif payload.get("decoder") == CAUSAL_DECODER:
            predicted, certainty = causal_states(active, payload)
            states.loc[active.index] = predicted
            confidence.loc[active.index] = certainty
        elif payload.get("decoder") == BOOSTING:
            predicted, certainty = boosting_states(active, payload)
            states.loc[active.index] = predicted
            confidence.loc[active.index] = certainty
        else:
            # 保留旧版报告的平滑口径，避免相同模型版本下的历史结果改变含义。
            _, posterior = restore(payload).score_samples(transform(active, payload), lengths(active))
            states.loc[active.index] = np.array(payload["labels"])[posterior.argmax(axis=1)]
            confidence.loc[active.index] = posterior.max(axis=1)
    result = pd.DataFrame({
        "ts_minute": frame["ts_minute"], "model_version": version,
        "predicted_state": states, "state_confidence": confidence,
        "changepoint_flag": 0, "trigger_category": None, "work_minutes": None,
        "split": frame["local_date"].map(splits or {}).fillna("unassigned"),
    })
    categories = raw.set_index("ts_minute")["app_category"]
    for _, group in active.groupby("session_id", sort=False):
        indices = group.index.to_numpy()
        labels = states.loc[indices].to_numpy()
        ts = group["ts_minute"].to_numpy()
        result.loc[indices, "work_minutes"] = range(1, len(group) + 1)
        last_focus = None
        for index, timestamp, label in zip(indices, ts, labels):
            if last_focus is not None:
                frame.at[index, "mins_since_deep_focus"] = int((timestamp - last_focus) // 60)
            if label == "deep_focus":
                last_focus = timestamp
        if len(group) < 6:
            continue
        signal = group[["switch_rate_5m", "input_intensity_5m", "active_ratio_5m"]].to_numpy()
        scale = signal.std(axis=0)
        scaled = signal / np.where(scale > 0, scale, 1)
        breaks = rpt.Pelt(model="l2", min_size=3, jump=1).fit(scaled).predict(pen=3 * np.log(len(group)))
        # PELT 返回的最后一个边界是序列终点。只在实际变点附近查找专注中断。
        for boundary in breaks[:-1]:
            result.at[indices[boundary], "changepoint_flag"] = 1
            for i in range(max(1, boundary - 2), min(len(group), boundary + 3)):
                if labels[i - 1] == "deep_focus" and labels[i] != "deep_focus":
                    lead = categories.reindex(ts[max(0, i - 3):i]).dropna()
                    if len(lead):
                        modes = set(lead.mode())
                        result.at[indices[i], "trigger_category"] = next(
                            category for category in reversed(lead.tolist()) if category in modes
                        )
    return result


def analyze(path, train=False, algorithm="hmm", use_context=True, personalize=False):
    with database(path) as conn:
        raw = pd.read_sql_query("SELECT * FROM raw_minute_metrics ORDER BY ts_minute", conn)
        raw = with_context_relations(conn, usable_history(conn, raw))
        previous = latest_model(conn)
        if personalize:
            base = latest_base(conn)
            feedback = read_feedback(conn)
        if train and algorithm == "boosting":
            labels = pd.read_sql_query("SELECT ts_minute,manual_state FROM manual_labels", conn)
    if raw.empty:
        raise ValueError("No usable raw minutes. Run demo or collect data first.")
    frame = features(raw)
    version, payload, splits = RULE, None, None
    if personalize:
        if base is None:
            raise ValueError("Train a base gradient-boosting model before learning from feedback.")
        if previous:
            current = json.loads(previous[1]).get("personalization", {})
            if current.get("base_version") == base[0] and current.get("feedback_digest") == feedback_digest(feedback):
                raise ValueError("The active personal model already uses this feedback.")
        payload = fit_personalization(frame, feedback, json.loads(base[1]), base[0], split_days)
        splits = payload["splits"]
        version = f"xgb_personal_v1_{uuid4().hex[:8]}"
    elif train:
        active = frame[frame["session_id"].notna()]
        splits = split_days(active[active["is_imputed"].eq(0)])
        if algorithm == "boosting":
            payload = fit_boosting(active, labels, splits, STATES, use_context)
            feature_set = "context" if use_context else "behavior"
            revision = "v3" if payload["activity"] else "v2" if payload["recent"] else "v1"
            prefix = f"xgb_{feature_set}_{revision}"
        else:
            payload = fit(active, splits)
            prefix = "hmm_v3_k3"
        payload["splits"] = splits
        version = f"{prefix}_{uuid4().hex[:8]}"
    elif previous:
        version, stored = previous
        payload = json.loads(stored)
        splits = payload["splits"]
    result = diagnose(raw, frame, version, payload, splits)
    with database(path) as conn:
        if personalize:
            # 在计算期间有新反馈或训练版本时，放弃旧快照，避免覆盖较新的结果。
            conn.execute("BEGIN IMMEDIATE")
            if latest_model(conn) != previous or read_feedback(conn) != feedback:
                raise ValueError("Feedback or the active model changed during training. Try again.")
        if train or personalize:
            conn.execute("INSERT INTO model_runs VALUES (?,?,?)", (version, int(time.time()), json.dumps(payload)))
        save_features(conn, frame[FEATURE_COLUMNS])
        conn.executemany(
            "INSERT OR REPLACE INTO focus_states VALUES (?,?,?,?,?,?,?,?)",
            result.itertuples(index=False, name=None),
        )
    return version, len(result)
