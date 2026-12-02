import json
import os
import time
from datetime import datetime
from pathlib import Path

import pandas as pd
import plotly.express as px
import streamlit as st

from focus.app_roles import ROLE_NAMES, app_role
from focus.context import MIN_MINUTE_SAMPLES, MIN_SOURCE_COVERAGE
from focus.experiment import effects, state_runs
from focus.model import RULE, STATES, analyze
from focus.personalization import save_feedback
from focus.store import DEFAULT_DB, database

LABELS = {
    "deep_focus": "深度专注", "fragmented_switch": "高频切换",
    "fatigue_drift": "低活跃漂移", "idle": "空闲", "unknown": "证据不足",
}
COLORS = dict(zip(LABELS.values(), ["#18a981", "#e98e40", "#8877d2", "#a6b0bc", "#64748b"]))
WEEKDAYS = ["周一", "周二", "周三", "周四", "周五", "周六", "周日"]
CHARTS = {"timeline": "状态时间轴", "rhythm": "专注时段", "drivers": "中断前活动"}
CHART_MOTION = """
<style>
@keyframes focus-chart-enter {
    from { opacity: 0; transform: translateY(6px); }
    to { opacity: 1; transform: translateY(0); }
}
@media (prefers-reduced-motion: no-preference) {
    .st-key-focus-chart-timeline,
    .st-key-focus-chart-rhythm,
    .st-key-focus-chart-drivers {
        animation: focus-chart-enter 220ms ease-out both;
    }
}
</style>
"""


def load(path):
    with database(path) as conn:
        runs = pd.read_sql_query("SELECT * FROM model_runs ORDER BY rowid DESC", conn)
        versions = [*runs["model_version"], RULE]
        selected = st.sidebar.selectbox(
            "分析版本", versions, format_func=lambda v: "规则基线" if v == RULE else v,
            help="梯度提升树使用分钟级特征，HMM 使用行为序列，规则基线使用固定阈值。",
        )
        frame = pd.read_sql_query(
            """SELECT f.*,s.predicted_state,s.state_confidence,s.changepoint_flag,
                s.trigger_category,s.work_minutes,s.split,r.window_switches,r.active_seconds,r.app_category,
                l.manual_state
            FROM feature_minute_vectors f JOIN focus_states s USING(ts_minute)
            LEFT JOIN raw_minute_metrics r USING(ts_minute) LEFT JOIN manual_labels l USING(ts_minute)
            WHERE s.model_version=? ORDER BY ts_minute""", conn, params=(selected,),
        )
    return selected, runs, frame


def overview(frame, start, end):
    range_frame = frame[frame["local_date"].between(start, end)]
    # 时间轴保留补齐分钟以便展示连续状态，指标只统计实际观察到的分钟。
    actual = range_frame[range_frame["is_imputed"].eq(0)]
    active = actual[actual["predicted_state"].ne("idle")].copy()
    focus = active["predicted_state"].eq("deep_focus")
    one, two, three, four = st.columns(4)
    one.metric("有效在线", f"{active['active_seconds'].sum() / 60:.0f} 分钟")
    two.metric("深度专注", f"{focus.sum()} 分钟")
    share = f"{active['predicted_state'].eq('fragmented_switch').mean():.1%}" if len(active) else "—"
    three.metric("高频切换占比", share)
    four.metric("已标注", f"{actual['manual_state'].notna().sum()} 分钟")

    st.subheader("统计图")
    if st.toggle("展开统计图", value=True):
        chart = st.segmented_control(
            "选择统计图", list(CHARTS), default=st.session_state.get("last_focus_chart", "timeline"),
            format_func=CHARTS.get, selection_mode="single", required=True,
            label_visibility="collapsed", key="focus_chart_selector",
            on_change=lambda: st.session_state.update(last_focus_chart=st.session_state.focus_chart_selector),
        )
        # 每种视图独立挂载，切换时只构建当前图表，也会重新触发进入动效。
        with st.container(key=f"focus-chart-{chart}"):
            if chart == "timeline":
                timeline_chart(range_frame)
            elif chart == "rhythm":
                rhythm_chart(active, actual)
            else:
                drivers_chart(actual)
    return actual


def timeline_chart(range_frame):
    day = st.selectbox("查看日期", sorted(range_frame["local_date"].unique(), reverse=True))
    selected = range_frame[range_frame["local_date"].eq(day)]
    runs = state_runs(selected)
    runs["开始"] = runs["ts_minute"].map(datetime.fromtimestamp)
    runs["结束"] = runs["开始"] + pd.to_timedelta(runs["minutes"], unit="min")
    runs["状态"] = runs["state"].map(LABELS)
    fig = px.timeline(runs, x_start="开始", x_end="结束", y="状态", color="状态",
                      color_discrete_map=COLORS, hover_data=["minutes"])
    fig.update_layout(height=350, showlegend=False, margin={"l": 8, "r": 8, "t": 16, "b": 8})
    st.plotly_chart(fig, width="stretch")
    points = selected[selected["changepoint_flag"].eq(1)]["ts_minute"]
    if len(points):
        st.caption("检测到变点　" + "、".join(datetime.fromtimestamp(ts).strftime("%H:%M") for ts in points))


def rhythm_chart(active, actual):
    if active.empty:
        st.info("所选日期内没有有效在线记录。")
    else:
        clock = active["ts_minute"].map(datetime.fromtimestamp)
        active["星期"] = clock.dt.day_of_week.map(dict(enumerate(WEEKDAYS)))
        active["时段"] = clock.dt.floor("30min").dt.strftime("%H:%M")
        active["focus"] = active["predicted_state"].eq("deep_focus")
        grid = active.pivot_table(index="星期", columns="时段", values="focus", aggfunc="mean").reindex(WEEKDAYS)
        fig = px.imshow(grid, aspect="auto", zmin=0, zmax=1, color_continuous_scale="Teal",
                        labels={"color": "深度专注占比"})
        fig.update_layout(height=320, coloraxis_colorbar_tickformat=".0%")
        st.plotly_chart(fig, width="stretch")
        buckets = active.groupby("时段").agg(观察分钟=("focus", "size"), 专注占比=("focus", "mean"),
                                            切换次数每分钟=("window_switches", "mean"))
        deep_runs = state_runs(actual)
        deep_runs = deep_runs[deep_runs["state"].eq("deep_focus")].copy()
        deep_runs["时段"] = deep_runs["ts_minute"].map(
            lambda ts: datetime.fromtimestamp(ts).replace(minute=datetime.fromtimestamp(ts).minute // 30 * 30).strftime("%H:%M")
        )
        buckets["专注段中位分钟"] = deep_runs.groupby("时段")["minutes"].median()
        st.dataframe(buckets.style.format({"专注占比": "{:.1%}", "切换次数每分钟": "{:.2f}"}))


def drivers_chart(actual):
    flagged = actual.dropna(subset=["trigger_category"])
    if flagged.empty:
        st.info("所选日期内没有与变点邻近的深度专注中断。")
    else:
        counts = flagged.groupby("trigger_category").agg(
            中断次数=("trigger_category", "size"), 中断前会话中位分钟=("work_minutes", "median"),
        ).sort_values("中断次数", ascending=False)
        st.bar_chart(counts["中断次数"])
        st.dataframe(counts)
        st.caption("类别取自状态跃迁前 1–3 分钟的记录。频次反映时间关联。")


def audit(path, frame):
    st.subheader("识别反馈")
    if version := st.session_state.pop("trained_personal_feedback", None):
        st.success(f"已启用个人模型 {version}。")
    dates = sorted(frame["local_date"].unique(), reverse=True)
    day = st.selectbox("反馈日期", dates)
    eligible = frame[frame["local_date"].eq(day) & frame["predicted_state"].ne("idle")]
    if eligible.empty:
        st.info("该日期没有可标注的在线分钟。")
        return
    # 日期作为随机种子，确保刷新页面后仍看到同一批待标注分钟。
    sample = eligible.sample(n=min(15, len(eligible)), random_state=int(day.replace("-", "")))
    fields = sample.sort_values("ts_minute")[
        ["ts_minute", "app_category", "window_switches", "manual_state", "predicted_state"]
    ].copy()
    fields["时间"] = fields["ts_minute"].map(lambda ts: datetime.fromtimestamp(ts).strftime("%H:%M"))
    fields["predicted_state"] = fields["predicted_state"].map(LABELS)
    fields["manual_state"] = fields["manual_state"].map(LABELS).fillna("")
    options = {LABELS[state]: state for state in STATES}
    fields = fields.set_index("ts_minute")[["时间", "app_category", "window_switches", "predicted_state", "manual_state"]]
    edited = st.data_editor(
        fields, key=f"labels-{day}", hide_index=True,
        disabled=["时间", "app_category", "window_switches", "predicted_state"],
        column_config={
            "app_category": "应用类别", "window_switches": "窗口切换", "predicted_state": "模型判断",
            "manual_state": st.column_config.SelectboxColumn("你的判断", options=["", *options]),
        },
    )
    if st.button("保存反馈"):
        changes = edited["manual_state"].fillna("")
        changes = changes[changes.ne(fields["manual_state"])]
        with database(path) as conn:
            for ts, choice in changes.items():
                save_feedback(conn, int(ts), options.get(choice, ""), STATES)
        st.success(f"已保存 {len(changes)} 条修改。")
    with database(path) as conn:
        corrections = conn.execute("SELECT COUNT(*) FROM minute_feedback").fetchone()[0]
    st.caption(f"已保存 {corrections} 条反馈。先训练一版基础梯度提升树，再用此后至少 5 个日期的反馈学习个人习惯。")
    if st.button("学习我的习惯", disabled=corrections < 40):
        try:
            version, _ = analyze(path, personalize=True)
        except ValueError as exc:
            st.info(str(exc))
        else:
            st.session_state["trained_personal_feedback"] = version
            st.rerun()


def experiment_view(path, frame, logs, days):
    st.subheader("干预实验")
    if days.empty:
        st.info("启用干预实验后，这里会显示每天的分组和结果。")
        return
    st.caption("按工作日或周末及任务类型分层。每组少于两天时仅显示描述统计。")
    day = st.selectbox("任务记录日期", sorted(days["local_date"], reverse=True))
    task = st.text_input("当天的主要任务类型", value=days.loc[days["local_date"].eq(day), "task_type"].iloc[0],
                         key=f"task-{day}")
    if st.button("保存任务类型"):
        with database(path) as conn:
            conn.execute("UPDATE experiment_days SET task_type=? WHERE local_date=?", (task.strip(), day))
        st.rerun()
    daily, tests = effects(frame, days, logs)
    st.dataframe(daily, hide_index=True)
    st.dataframe(tests, hide_index=True)
    if not daily.empty:
        st.download_button("导出每日指标", daily.to_csv(index=False).encode("utf-8-sig"), "focus_daily.csv", "text/csv")
    if not logs.empty:
        responses = logs[logs["exp_group"].eq("treatment")]
        if len(responses):
            st.metric("休息采纳率", f"{responses['user_action'].eq('accepted_break').mean():.1%}")
        st.dataframe(logs.assign(
            时间=logs["ts_triggered"].map(datetime.fromtimestamp),
        ).drop(columns=["ts_triggered"]), hide_index=True)


@st.fragment(run_every="5s")
def source_context_view(path):
    with st.expander("自动任务上下文"):
        with database(path) as conn:
            runtime = conn.execute("SELECT last_seen FROM collector_runtime WHERE id=1").fetchone()
            latest = conn.execute("SELECT MAX(ts_minute) FROM collector_heartbeats").fetchone()[0]
            if latest is not None:
                raw = conn.execute("SELECT dominant_process FROM raw_minute_metrics WHERE ts_minute=?",
                                   (latest,)).fetchone()
                signals = pd.read_sql_query(
                    "SELECT source,observed,samples,events FROM collector_heartbeats WHERE ts_minute=?",
                    conn, params=(latest,),
                )
                contexts = pd.read_sql_query(
                    "SELECT * FROM minute_task_context WHERE ts_minute BETWEEN ? AND ?",
                    conn, params=(latest - 59 * 60, latest),
                )
        online = runtime is not None and 0 <= time.time() - runtime[0] < 8
        st.caption("采集器在线" if online else "采集器当前未在线")
        if latest is None:
            st.caption("新版采集器完成首个整分钟后，这里会显示分源心跳和窗口关联。")
            return
        st.caption(f"最近完整分钟 {datetime.fromtimestamp(latest):%m-%d %H:%M}")
        if raw:
            role = ROLE_NAMES[app_role(raw[0])]
            st.caption(f"主导应用标签：{role}")
        names = {"window": "前台窗口", "keyboard": "键盘", "pointer": "鼠标", "input_status": "系统输入状态"}
        signals["来源"] = signals["source"].map(names)
        signals["可用样本"] = signals["observed"].astype(str) + " / " + signals["samples"].astype(str)
        healthy = signals["samples"].ge(MIN_MINUTE_SAMPLES) & (
            signals["observed"].ge(MIN_SOURCE_COVERAGE * signals["samples"])
        )
        signals["状态"] = healthy.map({True: "正常", False: "不足"})
        st.dataframe(signals[["来源", "状态", "可用样本", "events"]].rename(columns={"events": "事件数"}),
                     hide_index=True)
        totals = contexts[["same_context_seconds", "other_context_seconds", "unknown_seconds"]].sum() / 60
        st.caption(f"近一小时　同上下文 {totals.iloc[0]:.1f} 分钟 · 其他上下文 {totals.iloc[1]:.1f} 分钟"
                   f" · 未知 {totals.iloc[2]:.1f} 分钟")
        st.caption("根据窗口驻留和短程返回自动归并。系统只显示无名上下文关联，不保存窗口标题。")


def main():
    st.set_page_config(page_title="专注分析", page_icon="📊", layout="wide")
    st.html(CHART_MOTION)
    st.title("专注分析")
    path = Path(os.environ.get("FOCUS_DB", DEFAULT_DB))
    st.sidebar.header("数据与筛选")
    version, models, frame = load(path)
    st.sidebar.caption(f"本地数据库：{path.name}")
    with st.sidebar.expander("数据库位置"):
        st.code(str(path), language=None, wrap_lines=True)
    with st.sidebar:
        source_context_view(path)
    if frame.empty:
        st.info("这个分析版本还没有结果。先运行 demo，或采集后运行 analyze / train。")
        return
    if version != RULE:
        meta = json.loads(models.loc[models["model_version"].eq(version), "payload"].iloc[0])
        if "candidates" not in meta:
            flavor = "行为＋自动上下文" if meta["context"] else "仅行为"
            st.sidebar.caption(f"梯度提升树 · {flavor} · {meta['rounds']} 轮")
            if meta.get("activity"):
                st.sidebar.caption("使用页面切换和滚动节奏。低置信度分钟显示为「证据不足」。")
            if personal := meta.get("personalization"):
                st.sidebar.caption(
                    f"个人反馈留出集 · 基础模型 {personal['base_correct']}/{personal['test_count']} · "
                    f"个人模型 {personal['personal_correct']}/{personal['test_count']}"
                )
    if version != RULE and "candidates" in meta:
        with st.sidebar.expander("如何解读模型候选"):
            st.caption("看板使用三状态模型，与人工标注的三种在线状态对应。四状态候选用于对照。")
            candidates = pd.DataFrame(meta["candidates"]).T
            candidates.index.name = "状态数"
            st.dataframe(
                candidates, column_config={
                    "validation_loglik_per_min": st.column_config.NumberColumn(
                        "验证似然／分钟", help="在同一验证集上，数值越高，拟合越好。", format="%.3f",
                    ),
                    "aic": st.column_config.NumberColumn("AIC", help="计入模型复杂度，越低越好。", format="%.1f"),
                    "bic": st.column_config.NumberColumn("BIC", help="对复杂模型惩罚更强，越低越好。", format="%.1f"),
                },
            )
    dates = sorted(frame["local_date"].unique())
    st.sidebar.caption("日期包含首尾两天，适用于总览、抽样标注和干预结果。")
    start = st.sidebar.selectbox("起始日期", dates, key=f"start-{version}")
    end_dates = [day for day in reversed(dates) if day >= start]
    end_key = f"end-{version}"
    if end_key in st.session_state and st.session_state[end_key] not in end_dates:
        st.session_state[end_key] = start
    end = st.sidebar.selectbox("结束日期", end_dates, key=end_key)
    actual = overview(frame, start, end)
    audit(path, actual)
    current = version == (models.iloc[0]["model_version"] if not models.empty else RULE)
    if current:
        with database(path) as conn:
            logs = pd.read_sql_query(
                "SELECT * FROM intervention_logs WHERE local_date BETWEEN ? AND ? ORDER BY ts_triggered",
                conn, params=(start, end),
            )
            days = pd.read_sql_query(
                "SELECT * FROM experiment_days WHERE local_date BETWEEN ? AND ? ORDER BY local_date",
                conn, params=(start, end),
            )
        experiment_view(path, actual, logs, days)
    else:
        st.sidebar.caption("干预结果仅随最新分析版本显示。")


main()
