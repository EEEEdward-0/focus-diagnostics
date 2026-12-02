import sqlite3
from contextlib import contextmanager
from pathlib import Path

DEFAULT_DB = Path("data/focus.sqlite")
SCHEMA = """
CREATE TABLE IF NOT EXISTS raw_minute_metrics (
    ts_minute INTEGER PRIMARY KEY,
    local_date TEXT NOT NULL,
    minute_of_day INTEGER NOT NULL,
    dominant_process TEXT NOT NULL,
    app_category TEXT NOT NULL,
    window_switches INTEGER NOT NULL,
    category_switches INTEGER NOT NULL,
    key_events INTEGER NOT NULL,
    mouse_moves INTEGER NOT NULL,
    mouse_clicks INTEGER NOT NULL,
    active_seconds INTEGER NOT NULL,
    is_idle INTEGER NOT NULL,
    created_at INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_raw_date_mod ON raw_minute_metrics(local_date, minute_of_day);
CREATE TABLE IF NOT EXISTS feature_minute_vectors (
    ts_minute INTEGER PRIMARY KEY,
    local_date TEXT NOT NULL,
    session_id TEXT,
    is_imputed INTEGER NOT NULL,
    switch_rate_5m REAL NOT NULL,
    switch_rate_15m REAL NOT NULL,
    cat_switch_ratio_5m REAL NOT NULL,
    input_intensity_5m REAL NOT NULL,
    input_burstiness_5m REAL NOT NULL,
    active_ratio_5m REAL NOT NULL,
    idle_streak_min INTEGER NOT NULL,
    streak_same_cat_min INTEGER NOT NULL,
    mins_since_deep_focus INTEGER,
    hour_sin REAL NOT NULL,
    hour_cos REAL NOT NULL,
    is_weekend INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_feat_date_session ON feature_minute_vectors(local_date, session_id);
CREATE TABLE IF NOT EXISTS focus_states (
    ts_minute INTEGER NOT NULL,
    model_version TEXT NOT NULL,
    predicted_state TEXT NOT NULL,
    state_confidence REAL NOT NULL,
    changepoint_flag INTEGER NOT NULL,
    trigger_category TEXT,
    work_minutes INTEGER,
    split TEXT NOT NULL,
    PRIMARY KEY(ts_minute, model_version)
);
CREATE TABLE IF NOT EXISTS model_runs (
    model_version TEXT PRIMARY KEY,
    trained_at INTEGER NOT NULL,
    payload TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS intervention_logs (
    intervention_id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts_triggered INTEGER NOT NULL,
    local_date TEXT NOT NULL,
    exp_group TEXT NOT NULL,
    rule_name TEXT NOT NULL,
    state_before TEXT NOT NULL,
    user_action TEXT NOT NULL DEFAULT 'none',
    post_15m_focus_min REAL,
    post_30m_switch_rate REAL,
    UNIQUE(ts_triggered)
);
CREATE INDEX IF NOT EXISTS idx_interv_date_group ON intervention_logs(local_date, exp_group);
CREATE TABLE IF NOT EXISTS experiment_days (
    local_date TEXT PRIMARY KEY,
    exp_group TEXT NOT NULL,
    task_type TEXT NOT NULL DEFAULT ''
);
CREATE TABLE IF NOT EXISTS manual_labels (
    ts_minute INTEGER PRIMARY KEY REFERENCES raw_minute_metrics(ts_minute),
    manual_state TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS minute_feedback (
    ts_minute INTEGER PRIMARY KEY REFERENCES manual_labels(ts_minute) ON DELETE CASCADE,
    state TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS collector_heartbeats (
    ts_minute INTEGER NOT NULL REFERENCES raw_minute_metrics(ts_minute),
    source TEXT NOT NULL,
    observed INTEGER NOT NULL,
    samples INTEGER NOT NULL,
    events INTEGER NOT NULL,
    PRIMARY KEY (ts_minute, source)
);
CREATE TABLE IF NOT EXISTS collector_runtime (
    id INTEGER PRIMARY KEY CHECK (id=1),
    last_seen REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS minute_task_context (
    ts_minute INTEGER PRIMARY KEY REFERENCES raw_minute_metrics(ts_minute),
    context_id TEXT,
    same_context_seconds REAL NOT NULL,
    other_context_seconds REAL NOT NULL,
    unknown_seconds REAL NOT NULL,
    mixed INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS minute_activity_evidence (
    ts_minute INTEGER PRIMARY KEY REFERENCES raw_minute_metrics(ts_minute),
    page_changes INTEGER,
    page_returns INTEGER,
    scroll_bursts INTEGER,
    scroll_reversals INTEGER,
    scroll_span REAL
);
"""


@contextmanager
def database(path=DEFAULT_DB):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path, timeout=30)
    try:
        # WAL 允许看板读取数据库时，后台采集继续提交新的分钟记录。
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA foreign_keys=ON")
        conn.executescript(SCHEMA)
        with conn:
            yield conn
    finally:
        conn.close()


def save_raw(conn, rows):
    conn.executemany(
        "INSERT OR IGNORE INTO raw_minute_metrics VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
        rows,
    )


def save_features(conn, frame):
    # 将 pandas 缺失值转换为 SQLite 可写入的 NULL。
    values = frame.astype(object).where(frame.notna(), None)
    conn.executemany(
        "INSERT OR REPLACE INTO feature_minute_vectors VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        values.itertuples(index=False, name=None),
    )
