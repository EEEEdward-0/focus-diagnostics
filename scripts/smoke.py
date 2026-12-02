"""采集半小时真实桌面记录，再检查来源健康和推断。"""

import argparse
import sqlite3
import subprocess
import sys
import time
from contextlib import closing
from datetime import datetime
from pathlib import Path

from focus.context import MIN_MINUTE_SAMPLES, MIN_SOURCE_COVERAGE, SOURCES
from focus.model import analyze
from focus.personalization import latest_base
from focus.store import database

DURATION_SECONDS = 30 * 60


def seed_model(path, model_db):
    if model_db is None or not model_db.is_file():
        return None
    with closing(sqlite3.connect(f"{model_db.resolve().as_uri()}?mode=ro", uri=True)) as source:
        base = latest_base(source)
    if base:
        with database(path) as target:
            target.execute("INSERT INTO model_runs VALUES (?,?,?)", (base[0], int(time.time()), base[1]))
    return base


def collection_summary(path):
    with database(path) as conn:
        recorded = conn.execute("SELECT COUNT(*) FROM raw_minute_metrics").fetchone()[0]
        healthy, online = conn.execute(
            """WITH healthy AS (
                SELECT ts_minute FROM collector_heartbeats GROUP BY ts_minute
                HAVING COUNT(*)=? AND MIN(samples)>=? AND MIN(observed-?*samples)>=0
            )
            SELECT COUNT(*), COALESCE(SUM(r.is_idle=0),0)
            FROM healthy JOIN raw_minute_metrics r USING(ts_minute)""",
            (len(SOURCES), MIN_MINUTE_SAMPLES, MIN_SOURCE_COVERAGE),
        ).fetchone()
        browser, scroll = conn.execute(
            "SELECT COUNT(page_changes), COUNT(NULLIF(scroll_bursts,0)) FROM minute_activity_evidence"
        ).fetchone()
    return recorded, healthy, online, browser, scroll


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--model-db", type=Path, help="Optional database containing a trained base model")
    args = parser.parse_args()
    if sys.platform != "win32":
        parser.error("Live collection is implemented for Windows.")
    from focus.collector import collect

    path = Path("data") / f"smoke-{datetime.now():%Y%m%d-%H%M%S-%f}.sqlite"
    base = seed_model(path, args.model_db)
    print(f"Smoke database: {path.resolve()}", flush=True)
    print(f"Detector: {base[0] if base else 'rule baseline'} | collection: 30 minutes | alerts: disabled", flush=True)
    start = time.monotonic()
    collect(path, duration=DURATION_SECONDS, experiment=False)
    interrupted = time.monotonic() - start < DURATION_SECONDS
    recorded, healthy, online, browser, scroll = collection_summary(path)
    print(f"Recorded minutes: {recorded} | all four sources healthy: {healthy} | healthy online: {online}")
    print(f"Minutes with browser page sampling: {browser} | minutes with scroll events: {scroll}")
    if not online:
        parser.exit(1, "No healthy online minute. Inference smoke check could not run.\n")
    version, predictions = analyze(path)
    print(f"Inference completed: {version}, {predictions} state rows.")
    if interrupted or recorded < 29:
        print("Collection incomplete for a 30-minute smoke test. Review the available records below.")
    print("Training was skipped. Open the local URL printed by the dashboard.", flush=True)
    subprocess.run([sys.executable, "-B", "-m", "focus", "--db", str(path), "dashboard"], check=True)


if __name__ == "__main__":
    main()
