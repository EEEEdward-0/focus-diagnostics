"""用 TaskPit 的公开选段评估相邻应用动作是否跨任务。"""

import argparse
from pathlib import Path

import numpy as np
import pandas as pd
from sklearn.metrics import average_precision_score, balanced_accuracy_score
from xgboost import XGBClassifier


def read_excerpt(path):
    logs = pd.read_csv(path)
    duration = pd.to_timedelta(logs["Duration"]).dt.total_seconds()
    window = logs["Window title"]
    task = logs["Manual annotation"]
    # 只读取当前及过去的窗口关系，应用名和窗口哈希本身都不输入模型。
    signals = pd.DataFrame({
        "app_changed": logs["Application"].ne(logs["Application"].shift()),
        "window_changed": window.ne(window.shift()),
        "window_return": window.eq(window.shift(2)) & window.ne(window.shift()),
        "previous_dwell": np.log1p(duration.shift()),
    }).iloc[1:]
    return signals, task.ne(task.shift()).iloc[1:]


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("excerpts", nargs=2, type=Path)
    paths = parser.parse_args().excerpts
    data = [read_excerpt(path) for path in paths]
    for index, (test, truth) in enumerate(data):
        train, target = data[1 - index]
        model = XGBClassifier(
            n_estimators=40, max_depth=2, learning_rate=0.08, min_child_weight=1, reg_lambda=4,
            scale_pos_weight=(~target).sum() / target.sum(), n_jobs=1, random_state=17,
        )
        model.fit(train, target)
        score = model.predict_proba(test)[:, 1]
        print(f"Held out {paths[index].stem}: {len(test)} transitions, {truth.sum()} task changes")
        for name, estimate in (("app-change", test["app_changed"]), ("boosted-window-history", score)):
            print(f"  {name}: balanced accuracy={balanced_accuracy_score(truth, estimate >= 0.5):.3f}, "
                  f"average precision={average_precision_score(truth, estimate):.3f}")


if __name__ == "__main__":
    main()
