"""按窗口驻留与返回模式自动估计工作上下文。"""

from collections import Counter
from uuid import uuid4

from .activity_evidence import with_activity_evidence

SOURCES = ("window", "keyboard", "pointer", "input_status")
MIN_SOURCE_COVERAGE = 0.8
MIN_MINUTE_SAMPLES = 180
ANCHOR_SECONDS = 25
SWITCH_CONTEXT_SECONDS = 180
MAX_LOOKUP_SECONDS = 90


class ContextSampler:
    def __init__(self):
        self.context = self.window = self.started = self.last_seen = None
        self.came_from_context = False
        self.owners = {}
        self.returns = Counter()

    def sample(self, now, window):
        if self.last_seen is not None and now - self.last_seen > 30:
            self.context = self.window = None
            self.came_from_context = False
        if window is not None:
            self.last_seen = now
        owner = self.owners.get(window)
        if window != self.window:
            previous_owner = self.owners.get(self.window)
            if self.context is not None and owner == self.context and self.came_from_context:
                # 只有重复出现且回到同一上下文的短程访问，才自动归并。
                duration = now - self.started
                if self.window is not None and previous_owner is None and 2 <= duration <= MAX_LOOKUP_SECONDS:
                    key = (self.context, self.window)
                    self.returns[key] += 1
                    if self.returns[key] >= 2:
                        self.owners[self.window] = self.context
            self.came_from_context = self.context is not None and previous_owner == self.context
            self.window, self.started = window, now

        if window is None:
            return self.context, "unknown"
        dwell = now - self.started
        if ((self.context is None and dwell >= ANCHOR_SECONDS)
                or (self.context is not None and owner != self.context and dwell >= SWITCH_CONTEXT_SECONDS)):
            owner = owner or uuid4().hex
            self.owners[window] = self.context = owner

        if self.context is None or owner is None:
            return self.context, "unknown"
        return self.context, "same_context" if owner == self.context else "other_context"


def save_minute_signals(conn, ts, samples, observations, event_counts, context_seconds):
    conn.executemany(
        "INSERT OR IGNORE INTO collector_heartbeats VALUES (?,?,?,?,?)",
        [(ts, source, observations[source], samples, event_counts[source]) for source in SOURCES],
    )
    contexts = {context for context, _ in context_seconds}
    totals = Counter()
    for (_, relation), seconds in context_seconds.items():
        totals[relation] += seconds
    conn.execute("INSERT OR IGNORE INTO minute_task_context VALUES (?,?,?,?,?,?)", (
        ts, next(iter(contexts)) if len(contexts) == 1 else None,
        round(totals["same_context"], 2), round(totals["other_context"], 2),
        round(totals["unknown"], 2), int(len(contexts) > 1),
    ))


def allows_intervention(conn, minutes):
    timestamps = tuple(int(ts) for ts in minutes)
    placeholders = ",".join("?" for _ in timestamps)
    heartbeats = conn.execute(
        f"SELECT observed,samples FROM collector_heartbeats WHERE ts_minute IN ({placeholders})",
        timestamps,
    ).fetchall()
    if not heartbeats:
        return True  # 旧库缺少来源元数据，沿用已有判断。
    if len(heartbeats) != len(SOURCES) * len(timestamps) or any(
        samples < MIN_MINUTE_SAMPLES or observed < MIN_SOURCE_COVERAGE * samples
        for observed, samples in heartbeats
    ):
        return False
    rows = conn.execute(
        f"SELECT context_id,other_context_seconds,mixed FROM minute_task_context WHERE ts_minute IN ({placeholders})",
        timestamps,
    ).fetchall()
    if len(rows) != len(timestamps) or any(mixed for _, _, mixed in rows):
        return False
    contexts = {context for context, _, _ in rows}
    return len(contexts) == 1 and None not in contexts and all(seconds >= 30 for _, seconds, _ in rows)


def usable_history(conn, raw):
    if raw.empty:
        return raw
    failures = conn.execute(
        """SELECT ts_minute FROM collector_heartbeats
        WHERE ts_minute BETWEEN ? AND ?
        GROUP BY ts_minute
        HAVING COUNT(*) != ? OR MIN(samples) < ? OR MIN(observed - ? * samples) < 0""",
        (int(raw["ts_minute"].min()), int(raw["ts_minute"].max()), len(SOURCES),
         MIN_MINUTE_SAMPLES, MIN_SOURCE_COVERAGE),
    ).fetchall()
    return raw[~raw["ts_minute"].isin([ts for (ts,) in failures])]


def with_context_relations(conn, raw):
    if raw.empty:
        return raw
    rows = conn.execute(
        """SELECT ts_minute, same_context_seconds, other_context_seconds, unknown_seconds
        FROM minute_task_context WHERE ts_minute BETWEEN ? AND ? AND mixed=0 AND context_id IS NOT NULL""",
        (int(raw["ts_minute"].min()), int(raw["ts_minute"].max())),
    )
    same, other, relations = {}, {}, {}
    for ts, related, outside, unknown in rows:
        total = related + outside + unknown
        if total:
            same[ts], other[ts] = related / total, outside / total
        if related >= 30:
            relations[ts] = "same_context"
        elif outside >= 30:
            relations[ts] = "other_context"
    raw = raw.assign(
        context_relation=raw["ts_minute"].map(lambda ts: relations.get(ts, "unknown")),
        context_same=raw["ts_minute"].map(same),
        context_other=raw["ts_minute"].map(other),
    )
    return with_activity_evidence(conn, raw)
