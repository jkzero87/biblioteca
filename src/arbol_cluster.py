#!/usr/bin/env python3
"""Tree phase 1, step 2: hierarchical clustering of the card vectors into an unnamed tree.

Rules (docs/design-arbol.md):
- Level 1 holds 4 to 7 domains. Clustering runs over units: one unit per forced project (the mean of its cards)
  and one per card outside those projects, so a project's cards always land in a single domain.
- A forced project is a card project whose first path component under /home/jkzero is a first-level directory
  there (os.listdir, the same list as `ls`). It becomes its own level-2 node under its unit's domain.
- The other cards of a domain are grouped into topic nodes, so that the domain has at most 8 children.
- A node holding more than 8 cards is split into 2 to 8 child topics, up to depth 4. A depth-4 node keeps all its
  cards. Cards attach only to nodes without children.
- k is always chosen by the silhouette score (cosine) of average-linkage agglomerative clustering, ties to fewer.

Reads data/arbol/embeddings.npz and the cards' project from library.db (read-only); writes data/arbol/tree.json.
Usage: arbol_cluster.py [--db PATH] [--dir DIR] [--home /home/jkzero]
"""
import argparse
import json
import os
import sqlite3
import sys

import numpy as np
from sklearn.cluster import AgglomerativeClustering
from sklearn.metrics import silhouette_score

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
MAX_CHILDREN = 8
MAX_DEPTH = 4
DOMAINS = (4, 7)


def unit(v):
    """Vector scaled to unit length (zero stays zero)."""
    n = np.linalg.norm(v)
    return v / n if n > 0 else v


LINKAGE = "ward"


def model_for(k):
    """Ward on unit vectors (Euclidean on the unit sphere orders pairs like cosine); average uses cosine itself."""
    if LINKAGE == "ward":
        return AgglomerativeClustering(n_clusters=k, linkage="ward")
    return AgglomerativeClustering(n_clusters=k, metric="cosine", linkage="average")


def best_k(vectors, k_min, k_max):
    """Labels of the agglomerative clustering whose k in [k_min, k_max] has the best cosine silhouette."""
    n = len(vectors)
    k_max = min(k_max, n - 1)
    if n <= 2 or k_max < max(2, k_min):
        k = max(1, min(k_min, n))
        return (np.zeros(n, dtype=int) if k == 1 else model_for(k).fit_predict(vectors)), None
    best = None
    for k in range(max(2, k_min), k_max + 1):
        labels = model_for(k).fit_predict(vectors)
        if len(set(labels)) < 2:
            continue
        score = silhouette_score(vectors, labels, metric="cosine")
        if best is None or score > best[0] + 1e-9:
            best = (score, labels)
    if best is None:
        return np.zeros(n, dtype=int), None
    return best[1], float(best[0])


class Tree:
    def __init__(self, ids, vectors):
        self.ids = list(ids)
        self.vec = {cid: vectors[i] for i, cid in enumerate(ids)}
        self.nodes = []

    def add(self, parent, depth, kind, project=None):
        node = {"id": len(self.nodes), "parent": parent, "depth": depth, "kind": kind, "project": project,
                "children": [], "cards": [], "silhouette": None}
        self.nodes.append(node)
        if parent is not None:
            self.nodes[parent]["children"].append(node["id"])
        return node

    def fill(self, node, cards):
        """Attach cards to node, splitting while it has more than MAX_CHILDREN cards and depth allows."""
        if len(cards) <= MAX_CHILDREN or node["depth"] >= MAX_DEPTH:
            node["cards"] = sorted(cards)
            return
        labels, score = best_k(np.array([self.vec[c] for c in cards]), 2, MAX_CHILDREN)
        node["silhouette"] = score
        groups = {}
        for c, label in zip(cards, labels):
            groups.setdefault(int(label), []).append(c)
        if len(groups) < 2:
            node["cards"] = sorted(cards)
            return
        for _, members in sorted(groups.items(), key=lambda kv: (-len(kv[1]), kv[1][0])):
            self.fill(self.add(node["id"], node["depth"] + 1, "topic"), members)

    def centroid(self, node_id):
        cards = self.all_cards(node_id)
        return unit(np.mean([self.vec[c] for c in cards], axis=0))

    def all_cards(self, node_id):
        node = self.nodes[node_id]
        out = list(node["cards"])
        for ch in node["children"]:
            out += self.all_cards(ch)
        return out


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--db", default=os.path.join(ROOT, "data", "library.db"))
    ap.add_argument("--dir", default=os.path.join(ROOT, "data", "arbol"))
    ap.add_argument("--home", default="/home/jkzero")
    ap.add_argument("--linkage", choices=["ward", "average"], default="ward")
    ap.add_argument("--domains-from", choices=["cards", "units"], default="cards",
                    help="level-1 clustering over all cards (default) or over project/card units")
    ap.add_argument("--no-center", action="store_true", help="cluster raw e5 vectors instead of mean-centered ones")
    args = ap.parse_args()
    global LINKAGE
    LINKAGE = args.linkage
    emb = np.load(os.path.join(args.dir, "embeddings.npz"))
    ids = [str(x) for x in emb["ids"]]
    vectors = emb["vectors"]
    raw = {cid: emb["vectors"][i] for i, cid in enumerate(ids)}
    if not args.no_center:
        # e5 vectors share a large common direction (pairwise cosines are all high); removing the mean and
        # renormalizing spreads them so clusters are not decided by outliers.
        vectors = vectors - vectors.mean(axis=0, keepdims=True)
        vectors = vectors / np.linalg.norm(vectors, axis=1, keepdims=True)
    con = sqlite3.connect("file:%s?mode=ro" % args.db, uri=True)
    projects = dict(con.execute("SELECT id, project FROM cards").fetchall())
    con.close()
    home_dirs = set(os.listdir(args.home))
    prefix = args.home.rstrip("/") + "/"

    def forced(cid):
        path = projects.get(cid) or ""
        if not path.startswith(prefix):
            return None
        first = path[len(prefix):].split("/")[0]
        return first if first in home_dirs else None

    tree = Tree(ids, vectors)
    root = tree.add(None, 0, "root")
    by_project = {}
    loose = []
    for cid in ids:
        p = forced(cid)
        (by_project.setdefault(p, []) if p else loose).append(cid)
    if args.domains_from == "units":
        units = [("project", p, cards) for p, cards in sorted(by_project.items())] + [("card", None, [c]) for c in sorted(loose)]
        unit_vectors = np.array([unit(np.mean([tree.vec[c] for c in cards], axis=0)) for _, _, cards in units])
        labels, dom_score = best_k(unit_vectors, *DOMAINS)
        unit_labels = labels
    else:
        # Domains from all cards; then each forced project moves whole to the domain holding most of its cards
        # (ties: the larger domain). A domain left with no cards disappears.
        card_labels, dom_score = best_k(np.array([tree.vec[c] for c in ids]), *DOMAINS)
        label_of = {c: int(l) for c, l in zip(ids, card_labels)}
        size = {}
        for l in label_of.values():
            size[l] = size.get(l, 0) + 1
        units, unit_labels = [], []
        for p, cards in sorted(by_project.items()):
            votes = {}
            for c in cards:
                votes[label_of[c]] = votes.get(label_of[c], 0) + 1
            units.append(("project", p, cards))
            unit_labels.append(max(votes, key=lambda l: (votes[l], size[l], -l)))
        for c in sorted(loose):
            units.append(("card", None, [c]))
            unit_labels.append(label_of[c])
    root["silhouette"] = dom_score
    domains = {}
    for (kind, p, cards), label in zip(units, unit_labels):
        domains.setdefault(int(label), []).append((kind, p, cards))
    for _, members in sorted(domains.items(), key=lambda kv: -sum(len(m[2]) for m in kv[1])):
        dom = tree.add(root["id"], 1, "domain")
        projs = [m for m in members if m[0] == "project"]
        loose_cards = [m[2][0] for m in members if m[0] == "card"]
        for _, p, cards in sorted(projs, key=lambda m: -len(m[2])):
            tree.fill(tree.add(dom["id"], 2, "project", project=p), cards)
        if not projs:
            tree.fill(dom, loose_cards)
            continue
        if loose_cards:
            room = MAX_CHILDREN - len(projs)
            if len(loose_cards) <= MAX_CHILDREN or room <= 1:
                tree.fill(tree.add(dom["id"], 2, "topic"), loose_cards)
            else:
                topic_labels, _ = best_k(np.array([tree.vec[c] for c in loose_cards]), 2, room)
                groups = {}
                for c, label in zip(loose_cards, topic_labels):
                    groups.setdefault(int(label), []).append(c)
                for _, cards in sorted(groups.items(), key=lambda kv: -len(kv[1])):
                    tree.fill(tree.add(dom["id"], 2, "topic"), cards)
    for node in tree.nodes:
        # Stored centroids live in the raw e5 space, the space of card_embedding and of future cards; centering is
        # only a clustering aid.
        node["centroid"] = unit(np.mean([raw[c] for c in tree.all_cards(node["id"])], axis=0)).tolist()
        node["n_cards"] = len(tree.all_cards(node["id"]))
    out = {"model": str(emb["model"]), "revision": str(emb["revision"]), "home_dirs_matched": sorted(by_project),
           "nodes": tree.nodes}
    json.dump(out, open(os.path.join(args.dir, "tree.json"), "w"))
    per_depth = {}
    for n in tree.nodes:
        per_depth[n["depth"]] = per_depth.get(n["depth"], 0) + 1
    leaves = [n for n in tree.nodes if not n["children"]]
    print(json.dumps({"nodes": len(tree.nodes), "per_depth": per_depth, "leaves": len(leaves),
                      "domain_silhouette": dom_score, "forced_projects": {p: len(c) for p, c in sorted(by_project.items())},
                      "loose_cards": len(loose), "max_cards_in_leaf": max(n["n_cards"] for n in leaves),
                      "single_child_nodes": sum(1 for n in tree.nodes if len(n["children"]) == 1)}))
    return 0


if __name__ == "__main__":
    sys.exit(main())
