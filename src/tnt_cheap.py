#!/usr/bin/env python3
"""v5 step 4: the cheap classifier that phase 3 insertion will use.

Features: e5-small embeddings of each summary ("passage: " + tema + que_se_hizo + entidades,
data/arbol/ficha_embeddings.npz). Labels: the 27B's assignment (data/arbol/assignments.json), cut per level.
One logistic regression per level (1 to 4; a card whose path is shorter has no label at that level) plus one for
the whole leaf path. Accuracy is measured with 5-fold cross-validation against the 27B labels: stratified when
every class has at least 5 cards, otherwise plain shuffled folds; a class absent from a training fold cannot be
predicted, which counts as an error. The final models (fit on all cards) are saved to data/arbol/cheap_classifier.joblib
with the embedding model name and revision.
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


def level_label(path, level):
    parts = path.split("/")
    return "/".join(parts[:level]) if len(parts) >= level else None


def cv_predict(x, y):
    counts = {}
    for v in y:
        counts[v] = counts.get(v, 0) + 1
    if len(counts) < 2:
        return np.array(y), "single class"
    if min(counts.values()) >= 5:
        folds, kind = StratifiedKFold(n_splits=5, shuffle=True, random_state=0), "stratified"
    else:
        folds, kind = KFold(n_splits=5, shuffle=True, random_state=0), "shuffled (some classes have < 5 cards)"
    clf = LogisticRegression(max_iter=5000, C=4.0)
    preds = np.empty(len(y), dtype=object)
    for train, test in folds.split(x, y):
        ytr = np.array(y)[train]
        if len(set(ytr)) < 2:
            preds[test] = ytr[0]
            continue
        clf.fit(x[train], ytr)
        preds[test] = clf.predict(x[test])
    return preds, kind


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--dir", default=os.path.join(ROOT, "data", "arbol"))
    args = ap.parse_args()
    emb = np.load(os.path.join(args.dir, "ficha_embeddings.npz"))
    ids = [str(x) for x in emb["ids"]]
    x = emb["vectors"]
    assign = json.load(open(os.path.join(args.dir, "assignments.json")))["assignments"]
    paths = [assign[c]["path"] for c in ids]
    report, models, leaf_pred = {}, {}, None
    for level in (1, 2, 3, 4, "hoja"):
        y = paths if level == "hoja" else [level_label(p, level) for p in paths]
        keep = [i for i, v in enumerate(y) if v is not None]
        if len(keep) < 10:
            report[str(level)] = {"cards": len(keep), "note": "muy pocas tarjetas con este nivel"}
            continue
        xs, ys = x[keep], [y[i] for i in keep]
        preds, kind = cv_predict(xs, ys)
        acc = float(np.mean([p == t for p, t in zip(preds, ys)]))
        majority = max(set(ys), key=ys.count)
        report[str(level)] = {"cards": len(keep), "classes": len(set(ys)), "accuracy_cv5": round(acc, 3),
                              "majority_baseline": round(ys.count(majority) / len(ys), 3), "folds": kind}
        if len(set(ys)) >= 2:
            models[str(level)] = LogisticRegression(max_iter=5000, C=4.0).fit(xs, ys)
        if level == "hoja":
            leaf_pred = {ids[i]: p for i, p in zip(keep, preds)}
    joblib.dump({"models": models, "embedding_model": str(emb["model"]), "embedding_revision": str(emb["revision"]),
                 "features": "passage: tema. que_se_hizo. entidades"}, os.path.join(args.dir, "cheap_classifier.joblib"))
    disagree = [{"card": c, "llm": assign[c]["path"], "cheap": leaf_pred[c], "source": assign[c]["source"]}
                for c in ids if leaf_pred and leaf_pred[c] != assign[c]["path"]]
    json.dump({"report": report, "disagreements": disagree}, open(os.path.join(args.dir, "cheap_report.json"), "w"),
              ensure_ascii=False, indent=1)
    print(json.dumps({"report": report, "disagreements": len(disagree)}, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
