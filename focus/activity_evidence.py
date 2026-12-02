"""只持久化页面切换和滚动节奏的分钟级聚合。"""

import pandas as pd

EVIDENCE_FEATURES = [
    "page_changes", "page_returns", "scroll_bursts", "scroll_reversals", "scroll_span",
]


class PageHistory:
    def __init__(self):
        self.recent = []

    def observe(self, page):
        if page is None:
            self.recent.clear()
            return 0, 0
        if self.recent and page == self.recent[-1]:
            return 0, 0
        changed, returned = bool(self.recent), page in self.recent
        self.recent.append(page)
        del self.recent[:-8]
        return int(changed), int(returned)


class ScrollMinute:
    def __init__(self):
        self.first = self.last = None
        self.direction = 0
        self.bursts = self.reversals = 0

    def observe(self, now, direction):
        if self.first is None:
            self.first = now
        if self.last is None or now - self.last >= 0.8:
            self.bursts += 1
        elif direction != self.direction:
            self.reversals += 1
        self.last, self.direction = now, direction

    def summary(self):
        return self.bursts, self.reversals, 0 if self.first is None else self.last - self.first


def with_activity_evidence(conn, raw):
    if raw.empty:
        return raw
    evidence = pd.read_sql_query(
        """SELECT * FROM minute_activity_evidence WHERE ts_minute BETWEEN ? AND ?""",
        conn, params=(int(raw["ts_minute"].min()), int(raw["ts_minute"].max())),
    )
    return raw.merge(evidence, on="ts_minute", how="left", validate="one_to_one")
