"""Compare two recoverability estimators on the same untouched events."""
from collections import defaultdict

from sklearn.metrics import brier_score_loss, precision_recall_fscore_support

from data.split_check import training_split


def comparison(events, scores):
    groups = defaultdict(list)
    train, _ = training_split()
    for row in train:
        groups[row["error_reason"]].append(int(row["ground_truth"]["is_recoverable"]))
    rates = {name: sum(values)/len(values) for name, values in groups.items()}
    prior = sum(map(sum, groups.values()))/len(train)
    labels = [int(row["ground_truth"]["is_recoverable"]) for row in events]
    result = {}
    for name, p in [("model", scores), ("reason", [rates.get(e["error_reason"], prior) for e in events])]:
        precision, recall, f1, _ = precision_recall_fscore_support(
            labels, [x >= 0.5 for x in p], average="binary", zero_division=0)
        result[name] = dict(precision=float(precision), recall=float(recall), f1=float(f1),
                            brier=float(brier_score_loss(labels, p)))
    return result
