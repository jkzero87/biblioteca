#!/usr/bin/env python3
"""Topic tree v3: top-down placement of the cards (docs/design-arbol.md).

1. Test sessions first, by behaviour (config/test_sessions.yaml): a session that wrote or edited a file or ran
   git is vetoed and never a test. Any other card is a test when its global duplicate group (the duplicate rule
   below, over all cards) has >= min_group_sessions sessions, or its user messages hold fewer than
   min_content_words content words, or its first message matches a probe prompt. Tests go to
   'pruebas-y-evaluaciones' before any cosine descent.
2. Level 1 is fixed (config/skeleton.yaml, name_source 'human'). Level 2 holds the projects of
   config/aliases.yaml (name_source 'rule') plus a 'general' node per domain. Nodes without cards are not created.
3. Every other card descends by content: at each level it takes the child whose description embedding has the
   highest cosine with the card. The project its working folder maps to adds placement.folder_prior to that
   project and its domain only when the card's cosine with that project is already >= folder_prior_min_cosine
   ('auto': calibrated here, see calibrate_prior).
4. Duplicates inside a node merge only when every pair of the group (complete linkage) has cosine >=
   duplicate_cosine, identical entity sets and content-word Jaccard >= duplicate_jaccard (src/arbol_rules.py),
   compared on the cards' first user messages. Merged cards go to card_merge; nothing is deleted.
5. Ward only splits a leaf holding more than max_leaf_cards canonical cards (2..max_children topics, cosine
   silhouette, vectors centered on the leaf's mean), down to max_depth.

Reads data/arbol/embeddings.npz, cards (cwd, start, first_message, files, source) from library.db (read-only),
the session logs (user messages, for the short-session rule) and the YAML files. Writes
data/arbol/tree_v2_unnamed.json (with stats, duplicate diagnostics and test routing) and prints the stats.
Usage: arbol_place.py [--db PATH] [--dir DIR] [--config DIR] [--out FILE]
"""
import argparse
import json
import os
import sqlite3
import sys

import numpy as np
import yaml
from sklearn.cluster import AgglomerativeClustering
from sklearn.metrics import silhouette_score

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import arbol_rules  # noqa: E402
from extract import HARNESS_PREFIXES  # noqa: E402

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def unit(v):
    n = np.linalg.norm(v)
    return v / n if n > 0 else v


def node_text(title, description, keywords=()):
    text = "%s. %s" % (title, description)
    if keywords:
        text += " Palabras clave: " + ", ".join(keywords) + "."
    return text


def split_labels(vectors, max_children):
    """Ward labels for 2..max_children clusters with the best cosine silhouette, on leaf-centered vectors."""
    x = vectors - vectors.mean(axis=0, keepdims=True)
    x = x / np.maximum(np.linalg.norm(x, axis=1, keepdims=True), 1e-12)
    best = None
    for k in range(2, min(max_children, len(x) - 1) + 1):
        labels = AgglomerativeClustering(n_clusters=k, linkage="ward").fit_predict(x)
        score = silhouette_score(x, labels, metric="cosine")
        if best is None or score > best[0] + 1e-9:
            best = (score, labels)
    return best


def complete_groups(cards, ok):
    """Complete-linkage groups in which every pair satisfies ok(a, b)."""
    if len(cards) < 2:
        return [list(cards)]
    allowed = np.zeros((len(cards), len(cards)), dtype=bool)
    for i, a in enumerate(cards):
        for j in range(i + 1, len(cards)):
            allowed[i, j] = allowed[j, i] = ok(a, cards[j])
    dist = np.where(allowed, 0.0, 1.0)
    np.fill_diagonal(dist, 0.0)
    labels = AgglomerativeClustering(n_clusters=None, metric="precomputed", linkage="complete",
                                     distance_threshold=0.5).fit_predict(dist)
    by = {}
    for i, label in enumerate(labels):
        by.setdefault(int(label), []).append(i)
    out = []
    for members in by.values():
        if not all(allowed[a, b] for a in members for b in members if a != b):
            raise AssertionError("complete linkage produced a group with a disallowed pair")
        out.append([cards[i] for i in members])
    return out


def merge_duplicates(cards, vec, start, text, cos_min, jaccard_min, conditions="abc", fuzzy=True):
    """Duplicate groups in one node under the chosen conditions ('abc' is the rule; subsets are diagnostics;
    fuzzy=False is the v3 exact-Jaccard rule). Returns (canonicals, merges); the canonical is the earliest card.
    """
    def ok(a, b):
        failed = arbol_rules.duplicate_verdict(float(vec[a] @ vec[b]), text[a], text[b], cos_min, jaccard_min,
                                               fuzzy=fuzzy) or []
        return not any(c in conditions for c in failed)
    canonicals, merges = [], []
    for members in complete_groups(sorted(cards), ok):
        members.sort(key=lambda c: ((start.get(c) or "9999"), c))
        canonicals.append(members[0])
        for m in members[1:]:
            merges.append({"card": m, "canonical": members[0], "cosine": round(float(vec[m] @ vec[members[0]]), 4)})
    return sorted(canonicals), merges


def calibrate_prior(cards, fp, proj_cos, files, home, folders_of):
    """Threshold on content cosine with the folder's project above which the folder prior may apply.

    Labels are mechanical: a card with a folder project is a positive when its touched files include a path
    under one of that project's folders (it worked in the project), a negative otherwise (it was only started
    there). The threshold maximizes Youden's J = TPR - FPR over the observed cosines; ties take the higher value.
    """
    rows = []
    for c in cards:
        p = fp.get(c)
        if not p:
            continue
        roots = [home + f for f in folders_of[p]]
        positive = any(any(path == r or path.startswith(r + "/") for r in roots) for path in files.get(c, []))
        rows.append((proj_cos[c], positive))
    pos = sum(1 for _, y in rows if y)
    neg = len(rows) - pos
    best = (-2.0, 1.0, 0, 0)
    for thr in sorted({round(x, 4) for x, _ in rows}):
        tp = sum(1 for x, y in rows if y and x >= thr)
        fpos = sum(1 for x, y in rows if not y and x >= thr)
        j = (tp / pos if pos else 0) - (fpos / neg if neg else 0)
        if j > best[0] + 1e-12 or (abs(j - best[0]) <= 1e-12 and thr > best[1]):
            best = (j, thr, tp, fpos)
    return {"threshold": best[1], "youden_j": round(best[0], 4), "positives": pos, "negatives": neg,
            "tp_at_threshold": best[2], "fp_at_threshold": best[3]}


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--db", default=os.path.join(ROOT, "data", "library.db"))
    ap.add_argument("--dir", default=os.path.join(ROOT, "data", "arbol"))
    ap.add_argument("--config", default=os.path.join(ROOT, "config"))
    ap.add_argument("--out", help="output file (default DIR/tree_v2_unnamed.json)")
    args = ap.parse_args()
    skel = yaml.safe_load(open(os.path.join(args.config, "skeleton.yaml")))
    aliases = yaml.safe_load(open(os.path.join(args.config, "aliases.yaml")))
    tests = yaml.safe_load(open(os.path.join(args.config, "test_sessions.yaml")))
    cfg = dict(skel["placement"])
    emb = np.load(os.path.join(args.dir, "embeddings.npz"))
    ids = [str(x) for x in emb["ids"]]
    vec = {c: emb["vectors"][i] for i, c in enumerate(ids)}
    con = sqlite3.connect("file:%s?mode=ro" % args.db, uri=True)
    rows = {r[0]: r[1:] for r in con.execute("SELECT id, cwd, start, first_message, files, source FROM cards")}
    con.close()
    cwd = {c: rows[c][0] for c in ids}
    start = {c: rows[c][1] for c in ids}
    first = {c: rows[c][2] or "" for c in ids}
    files = {c: json.loads(rows[c][3] or "[]") for c in ids}
    from sentence_transformers import SentenceTransformer
    model = SentenceTransformer(str(emb["model"]), device="cpu")

    def embed(text):
        return model.encode(["passage: " + text], normalize_embeddings=True, convert_to_numpy=True)[0]

    home = aliases["home"].rstrip("/") + "/"
    folders = aliases.get("folders") or {}
    projects = aliases["projects"]
    folders_of = {p: [f for f, q in folders.items() if q == p and f] for p in projects}

    def folder_project(c):
        """Project of the longest folders entry that is the card's cwd or one of its parents (relative to home)."""
        path = (cwd.get(c) or "").rstrip("/")
        if path == home.rstrip("/"):
            return folders.get("")
        if not path.startswith(home):
            return None
        rel = path[len(home):]
        best = None
        for key in folders:
            if key and (rel == key or rel.startswith(key + "/")) and (best is None or len(key) > len(best)):
                best = key
        return folders[best] if best is not None else None

    # 1. test routing by behaviour, before any cosine descent
    cos_min, jac_min = float(cfg["duplicate_cosine"]), float(cfg["duplicate_jaccard"])
    matchers = arbol_rules.probe_matchers(tests.get("probe_prompts") or [])
    veto, short_words, why_test, test_of = {}, {}, {}, {}
    for c in ids:
        src = rows[c][4]
        texts, calls = arbol_rules.session_activity(src, HARNESS_PREFIXES) if src and os.path.exists(src) else ([], [])
        short_words[c] = sum(len(arbol_rules.content_words(t)) for t in texts)
        ev = arbol_rules.real_work_evidence(calls)
        if ev:
            veto[c] = "%s:%s" % ev
    global_groups = complete_groups(ids, lambda a, b: arbol_rules.duplicate_verdict(
        float(vec[a] @ vec[b]), first[a], first[b], cos_min, jac_min) is None)
    group_size = {c: len(g) for g in global_groups for c in g}
    for c in ids:
        conds = []
        if group_size[c] >= int(tests["min_group_sessions"]):
            conds.append("duplicate-group")
        if short_words[c] < int(tests["min_content_words"]):
            conds.append("short")
        if arbol_rules.is_probe(first[c], matchers):
            conds.append("probe")
        why_test[c] = conds
        if conds and c not in veto:
            test_of[c] = conds[0]

    domains = skel["domains"]
    dom_vec = {d["slug"]: embed(node_text(d["title"], d["description"], d.get("keywords", []))) for d in domains}
    proj_vec = {p: embed(node_text(v["title"], v["description"])) for p, v in projects.items()}
    fp = {c: folder_project(c) for c in ids}
    proj_cos = {c: float(vec[c] @ proj_vec[fp[c]]) for c in ids if fp[c]}
    calib = calibrate_prior([c for c in ids if c not in test_of], fp, proj_cos, files, home, folders_of)
    setting = cfg.get("folder_prior_min_cosine", "auto")
    tau = calib["threshold"] if setting == "auto" else float(setting)
    prior = float(cfg["folder_prior"])
    stats = {"cards": len(ids), "test_routed": len(test_of), "vetoed_real_work": len(veto),
             "veto_stopped": sum(1 for c in veto if why_test[c]),
             "test_first_condition": {r: sum(1 for v in test_of.values() if v == r) for r in ("duplicate-group", "short", "probe")},
             "test_any_condition": {r: sum(1 for c in test_of if r in why_test[c]) for r in ("duplicate-group", "short", "probe")},
             "folder_project": sum(1 for c in ids if fp[c] and c not in test_of),
             "prior_applied": 0, "prior_changed_domain": 0, "prior_changed_project": 0, "prior_threshold": tau,
             "prior_calibration": calib}
    placed = {}
    for c in ids:
        if c in test_of:
            placed[c] = (tests["domain"], None)
            continue
        p = fp[c]
        use_prior = bool(p) and proj_cos[c] >= tau
        stats["prior_applied"] += use_prior
        fdom = projects[p]["domain"] if use_prior else None
        raw = {d: float(vec[c] @ v) for d, v in dom_vec.items() if d != tests["domain"]}
        dom = max(raw, key=lambda d: raw[d] + (prior if d == fdom else 0.0))
        stats["prior_changed_domain"] += dom != max(raw, key=raw.get)
        cands = {q: float(vec[c] @ proj_vec[q]) for q, v in projects.items() if v["domain"] == dom}
        cands[None] = raw[dom]
        proj = max(cands, key=lambda q: cands[q] + (prior if use_prior and q == p else 0.0))
        stats["prior_changed_project"] += proj != max(cands, key=cands.get)
        placed[c] = (dom, proj)

    nodes = []

    def add(parent, depth, slug, title, description, source, keys=()):
        n = {"id": len(nodes), "parent": parent, "depth": depth, "slug": slug, "title": title,
             "description": description, "name_source": source, "key_identifiers": list(keys), "aliases": [],
             "children": [], "cards": [], "merges": []}
        nodes.append(n)
        if parent is not None:
            nodes[parent]["children"].append(n["id"])
        return n

    # The root slug never appears in paths; it must not repeat any descendant's slug (no project is called raiz).
    root = add(None, 0, "raiz", "Raíz", "Raíz: todos los temas.", "rule")
    max_leaf, max_children, max_depth = int(cfg["max_leaf_cards"]), int(cfg["max_children"]), int(cfg["max_depth"])

    def fill(node, canonicals):
        if len(canonicals) <= max_leaf or node["depth"] >= max_depth:
            node["cards"] = sorted(canonicals)
            return
        score, labels = split_labels(np.array([vec[c] for c in canonicals]), max_children)
        node["split_silhouette"] = round(float(score), 4)
        groups = {}
        for c, label in zip(canonicals, labels):
            groups.setdefault(int(label), []).append(c)
        for _, members in sorted(groups.items(), key=lambda kv: (-len(kv[1]), kv[1][0])):
            fill(add(node["id"], node["depth"] + 1, None, None, None, "pending"), members)

    all_merges, variants, rejected, fuzzy_new = [], {"a": 0, "ab": 0, "ac": 0, "abc": 0, "abc_exact": 0}, [], []
    for d in domains:
        dom_cards = [c for c in ids if placed[c][0] == d["slug"]]
        if not dom_cards:
            continue
        dn = add(root["id"], 1, d["slug"], d["title"], d["description"], "human", d.get("keywords", []))
        groups = {}
        for c in dom_cards:
            groups.setdefault(placed[c][1], []).append(c)
        for proj in [p for p in projects if p in groups] + ([None] if None in groups else []):
            if proj is None:
                pn = add(dn["id"], 2, cfg["general_slug"], cfg["general_title"],
                         "Sesiones de %s que no son de ninguno de sus proyectos." % d["title"].lower(), "rule")
            else:
                pv = projects[proj]
                pn = add(dn["id"], 2, proj, pv["title"], pv["description"], "rule", folders_of[proj])
            members = sorted(groups[proj])
            for cond in ("a", "ab", "ac", "abc"):  # diagnostics: merges each condition subset would make here
                variants[cond] += len(merge_duplicates(members, vec, start, first, cos_min, jac_min, cond)[1])
            variants["abc_exact"] += len(merge_duplicates(members, vec, start, first, cos_min, jac_min, "abc", fuzzy=False)[1])
            for i, a in enumerate(members):  # pairs that pass (a) but fail the rule
                for b in members[i + 1:]:
                    cos = float(vec[a] @ vec[b])
                    failed = arbol_rules.duplicate_verdict(cos, first[a], first[b], cos_min, jac_min)
                    if cos >= cos_min and failed:
                        rejected.append({"a": a, "b": b, "cos": round(cos, 4), "failed": failed,
                                         "node": "%s/%s" % (d["slug"], pn["slug"])})
            canonicals, merges = merge_duplicates(members, vec, start, first, cos_min, jac_min)
            for m in merges:  # merged only thanks to the typo-tolerant Jaccard
                if arbol_rules.duplicate_verdict(m["cosine"], first[m["card"]], first[m["canonical"]], cos_min, jac_min,
                                                 fuzzy=False):
                    fuzzy_new.append(m)
            all_merges += merges
            fill(pn, canonicals)
    leaf_of = {c: n["id"] for n in nodes for c in n["cards"]}
    for m in all_merges:
        nodes[leaf_of[m["canonical"]]]["merges"].append(m)

    def subtree(n):
        out = list(n["cards"]) + [m["card"] for m in n["merges"]]
        for ch in n["children"]:
            out += subtree(nodes[ch])
        return out
    for n in nodes:
        cards = subtree(n)
        n["n_cards"] = len(cards)
        n["centroid"] = unit(np.mean([vec[c] for c in cards], axis=0)).tolist()
    stats.update({"nodes": len(nodes), "merged_cards": len(all_merges),
                  "merge_groups": len({m["canonical"] for m in all_merges}),
                  "merged_by_conditions": variants,
                  "rejected_pairs": len(rejected), "fuzzy_new_merges": len(fuzzy_new),
                  "rejected_by": {k: sum(1 for r in rejected if "".join(r["failed"]) == k) for k in ("b", "c", "bc")},
                  "per_depth": {str(k): sum(1 for n in nodes if n["depth"] == k) for k in range(max_depth + 1)},
                  "leaves": sum(1 for n in nodes if not n["children"]),
                  "max_leaf_cards": max(len(n["cards"]) for n in nodes if not n["children"]),
                  "to_name": sum(1 for n in nodes if n["name_source"] == "pending")})
    out = {"model": str(emb["model"]), "revision": str(emb["revision"]),
           "embeddings": os.path.join(args.dir, "embeddings.npz"), "config": {"placement": cfg}, "stats": stats,
           "test_routing": test_of, "test_conditions": why_test, "veto": veto, "short_words": short_words,
           "global_group_size": group_size, "rejected_pairs": rejected, "fuzzy_new_merges": fuzzy_new, "nodes": nodes}
    json.dump(out, open(args.out or os.path.join(args.dir, "tree_v2_unnamed.json"), "w"), ensure_ascii=False)
    print(json.dumps(stats, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
