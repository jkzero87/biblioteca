#!/usr/bin/env python3
"""v6: the cheap classifier, limited to levels 1 and 2 of the tree.

Features: e5-small embeddings of each summary ("passage: " + tema + que_se_hizo + entidades,
data/arbol/ficha_embeddings.npz). Label: the 27B's v6 path (data/arbol/v6/assignments.json) cut to its first two
levels (a path with one level keeps it). One logistic regression predicts that level-2 route; level 1 is its first
segment. Confidence is the highest class probability.

The threshold comes from 5-fold cross-validation against the 27B labels, repeated over the fold seeds in SEEDS
(stratified when every class has at least 5 cards, otherwise plain shuffled folds; a class absent from a training
fold cannot be predicted): the lowest confidence at which level-2 accuracy over the pooled accepted out-of-fold
predictions is >= TARGET. Accuracies in the report are over the pooled predictions. Below it, a card goes to
the 'pendiente_consolidacion' state. The cheap classifier never chooses the leaf: below level 2 the leaf is decided
by the consolidation with the 27B (docs/design-arbol.md, v6).

Writes data/arbol/v6/cheap_classifier.joblib and data/arbol/v6/cheap_report.json.
Usage: tnt_cheap.py [--dir DIR]
"""
import argparse
import json
import os
import sys

import joblib
import numpy as np
from sklearn.linear_model import LogisticRegression
from sklearn.model_selection import KFold, StratifiedKFold

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
TARGET = 0.90
SEEDS = (0, 1, 2, 3, 4)
PENDING = "pendiente_consolidacion"


def level2(path):
    """The first two levels of a path."""
    return "/".join(path.split("/")[:2])


def cv_proba(x, y, seed=0):
    """Out-of-fold (labels, confidences, fold kind) for y over x."""
    counts = {}
    for v in y:
        counts[v] = counts.get(v, 0) + 1
    if min(counts.values()) >= 5:
        folds, kind = StratifiedKFold(n_splits=5, shuffle=True, random_state=seed), "stratified"
    else:
        folds, kind = KFold(n_splits=5, shuffle=True, random_state=seed), "shuffled (some classes have < 5 cards)"
    labels, conf = np.empty(len(y), dtype=object), np.zeros(len(y))
    ya = np.array(y, dtype=object)
    for train, test in folds.split(x, y):
        if len(set(ya[train])) < 2:
            labels[test], conf[test] = ya[train][0], 1.0
            continue
        clf = LogisticRegression(max_iter=5000, C=4.0).fit(x[train], ya[train])
        p = clf.predict_proba(x[test])
        labels[test] = clf.classes_[p.argmax(1)]
        conf[test] = p.max(1)
    return labels, conf, kind


def calibrate(labels, conf, truth, target=TARGET):
    """Lowest confidence threshold whose accepted predictions reach target accuracy.

    Returns (threshold, accepted accuracy, accepted fraction); (None, None, 0.0) when no threshold reaches it.
    """
    ok = np.array([a == b for a, b in zip(labels, truth)])
    for t in sorted(set(np.round(conf, 4))):
        keep = conf >= t
        if keep.any() and ok[keep].mean() >= target:
            return float(t), float(ok[keep].mean()), float(keep.mean())
    return None, None, 0.0


class CheapClassifier:
    """Level-2 router over a saved model: predict(card) -> (ruta_nivel2, confianza)."""

    def __init__(self, path):
        blob = joblib.load(path)
        self.model, self.threshold = blob["model"], blob["threshold"]
        self.embedding_model, self.revision = blob["embedding_model"], blob["embedding_revision"]
        self._encoder = None

    def _embed(self, card):
        if self._encoder is None:
            from sentence_transformers import SentenceTransformer
            self._encoder = SentenceTransformer(self.embedding_model, revision=self.revision, device="cpu")
        text = "%s. %s. %s" % (card["tema"], card["que_se_hizo"], ", ".join(card["entidades"]))
        return self._encoder.encode(["passage: " + text], normalize_embeddings=True, convert_to_numpy=True)

    def predict(self, card):
        """card: a summary with tema, que_se_hizo and entidades. Returns (level-2 route, confidence in [0, 1])."""
        p = self.model.predict_proba(self._embed(card))[0]
        return str(self.model.classes_[p.argmax()]), float(p.max())

    def route(self, card):
        """(route, confidence, state): state is 'aceptada', or 'pendiente_consolidacion' below the threshold."""
        r, c = self.predict(card)
        return r, c, ("aceptada" if self.threshold is not None and c >= self.threshold else PENDING)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--dir", default=os.path.join(ROOT, "data", "arbol"))
    args = ap.parse_args()
    emb = np.load(os.path.join(args.dir, "ficha_embeddings.npz"))
    ids = [str(x) for x in emb["ids"]]
    x = emb["vectors"]
    assign = json.load(open(os.path.join(args.dir, "v6", "assignments.json")))["assignments"]
    y2 = [level2(assign[c]["path"]) for c in ids]
    y1 = [p.split("/")[0] for p in y2]
    runs = [cv_proba(x, y2, seed=s) for s in SEEDS]
    kind = runs[0][2]
    pool_l = np.concatenate([r[0] for r in runs])
    pool_c = np.concatenate([r[1] for r in runs])
    threshold, acc_acc, frac = calibrate(pool_l, pool_c, y2 * len(SEEDS))
    labels, conf = runs[0][0], runs[0][1]
    acc2 = float(np.mean([a == b for a, b in zip(pool_l, y2 * len(SEEDS))]))
    acc1 = float(np.mean([a.split("/")[0] == b for a, b in zip(pool_l, y1 * len(SEEDS))]))
    keep_pool = pool_c >= threshold if threshold is not None else np.zeros(len(pool_c), bool)
    acc1_acc = float(np.mean([a.split("/")[0] == b for a, b, k in zip(pool_l, y1 * len(SEEDS), keep_pool) if k])) \
        if keep_pool.any() else None
    keep = conf >= threshold if threshold is not None else np.zeros(len(ids), bool)
    seeds = []  # accepted accuracy and pending share per fold seed at the pooled threshold
    for s, (lab, cf, _) in zip(SEEDS, runs):
        k = cf >= threshold if threshold is not None else np.zeros(len(ids), bool)
        a = float(np.mean([p == t for p, t, kk in zip(lab, y2, k) if kk])) if k.any() else None
        seeds.append({"seed": s, "accepted_accuracy": a and round(a, 3), "pending": round(1 - float(k.mean()), 3)})
    model = LogisticRegression(max_iter=5000, C=4.0).fit(x, np.array(y2, dtype=object))
    joblib.dump({"model": model, "threshold": threshold, "target": TARGET, "embedding_model": str(emb["model"]),
                 "embedding_revision": str(emb["revision"]), "features": "passage: tema. que_se_hizo. entidades",
                 "levels": 2}, os.path.join(args.dir, "v6", "cheap_classifier.joblib"))
    report = {"cards": len(ids), "classes_level1": len(set(y1)), "classes_level2": len(set(y2)), "folds": kind,
              "accuracy_level1_all": round(acc1, 3), "accuracy_level2_all": round(acc2, 3),
              "majority_baseline_level1": round(max(y1.count(v) for v in set(y1)) / len(y1), 3),
              "majority_baseline_level2": round(max(y2.count(v) for v in set(y2)) / len(y2), 3),
              "target": TARGET, "threshold": threshold and round(threshold, 4),
              "accuracy_level2_accepted": acc_acc and round(acc_acc, 3),
              "accuracy_level1_accepted": acc1_acc and round(acc1_acc, 3),
              "accepted": round(frac, 3), "pending": round(1 - frac, 3), "per_seed": seeds}
    rows = [{"card": c, "llm": y2[i], "cheap": labels[i], "confidence": round(float(conf[i]), 3)} for i, c in enumerate(ids)]
    json.dump({"report": report, "pending": [r for r, k in zip(rows, keep) if not k],
               "wrong_accepted": [r for r, k in zip(rows, keep) if k and r["llm"] != r["cheap"]]},
              open(os.path.join(args.dir, "v6", "cheap_report.json"), "w"), ensure_ascii=False, indent=1)
    print(json.dumps(report, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
