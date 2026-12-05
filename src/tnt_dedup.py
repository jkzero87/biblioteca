#!/usr/bin/env python3
"""v5 step 5: duplicate groups over the summaries, with the 27B deciding near misses.

Per leaf (data/arbol/assignments.json), every pair of summaries is checked with the v4 rule, now on the summary:
(a) cosine >= 0.92 between summary embeddings, (b) identical normalized entity sets (the summary's entidades plus
src/arbol_rules.entities of tema + que_se_hizo), (c) typo-tolerant content-word Jaccard >= 0.60 on tema + que_se_hizo.
- All three pass: duplicates (merge_source 'rule').
- (a) passes and the failures are near misses: (b) differs by a single entity on each side at most, and/or (c) is in
  [0.45, 0.60). The 27B answers whether both are the same topic (merge_source 'llm' when yes).
- Anything else is not a duplicate.
Groups use complete linkage over the allowed pairs; the canonical card is the earliest session. Also writes the
summary embeddings ("passage: " + tema + que_se_hizo + entidades) to data/arbol/ficha_embeddings.npz.
Usage: tnt_dedup.py [--db PATH] [--dir DIR] [--config DIR]
"""
import argparse
import json
import os
import sqlite3
import sys

import numpy as np
import yaml

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import arbol_rules  # noqa: E402
import tnt_lib  # noqa: E402
from arbol_place import complete_groups  # noqa: E402

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
MODEL = "intfloat/multilingual-e5-small"
NEAR_JACCARD = 0.45
FAILED = {"tema": "(ficha fallida)", "proyecto": "ninguno", "que_se_hizo": "", "entidades": [], "tipo": "prueba",
          "confianza": 0.0}
SCHEMA = {"type": "object", "properties": {"mismo_tema": {"type": "boolean"}, "motivo": {"type": "string"}},
          "required": ["mismo_tema", "motivo"], "additionalProperties": False}
SYSTEM = ("Decides si dos sesiones de trabajo son repeticiones del mismo tema (la misma pregunta o la misma tarea, aunque"
          " cambie la redacción) o temas distintos. Distintas fases, números, archivos, países o ventanas son temas"
          " distintos. Responde SOLO el JSON pedido.")


def ficha_text(f):
    return "%s. %s. %s" % (f["tema"], f["que_se_hizo"], ", ".join(f["entidades"]))


def ficha_entities(f):
    return {arbol_rules.fold(e).strip() for e in f["entidades"] if e.strip()} | arbol_rules.entities(f["tema"] + ". " + f["que_se_hizo"])


def pair_status(cos, fa, fb, cos_min, jac_min):
    """'rule' (duplicate), 'near' (ask the model) or None (not a duplicate), plus diagnostics."""
    if cos < cos_min:
        return None, {}
    ea, eb = ficha_entities(fa), ficha_entities(fb)
    j = arbol_rules.fuzzy_jaccard(arbol_rules.content_words(fa["tema"] + " " + fa["que_se_hizo"]),
                                  arbol_rules.content_words(fb["tema"] + " " + fb["que_se_hizo"]))
    b_ok = ea == eb
    b_near = not b_ok and len(ea - eb) <= 1 and len(eb - ea) <= 1
    c_ok = j >= jac_min
    c_near = not c_ok and j >= NEAR_JACCARD
    diag = {"jaccard": round(j, 3), "entities_diff": sorted(ea ^ eb)[:6]}
    if b_ok and c_ok:
        return "rule", diag
    if (b_ok or b_near) and (c_ok or c_near):
        return "near", diag
    return None, diag


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--db", default=os.path.join(ROOT, "data", "library.db"))
    ap.add_argument("--dir", default=os.path.join(ROOT, "data", "arbol"))
    ap.add_argument("--config", default=os.path.join(ROOT, "config"))
    args = ap.parse_args()
    cfg = yaml.safe_load(open(os.path.join(args.config, "skeleton.yaml")))["placement"]
    cos_min, jac_min = float(cfg["duplicate_cosine"]), float(cfg["duplicate_jaccard"])
    fichas = json.load(open(os.path.join(args.dir, "fichas.json")))["fichas"]
    for rec in fichas.values():  # a summary that failed validation gets the same placeholder tnt_build stores
        if rec["ficha"] is None:
            rec["ficha"] = dict(FAILED)
    assign = json.load(open(os.path.join(args.dir, "assignments.json")))["assignments"]
    con = sqlite3.connect("file:%s?mode=ro" % args.db, uri=True)
    start = dict(con.execute("SELECT id, start FROM cards").fetchall())
    con.close()
    timer = tnt_lib.Timer()
    ids = sorted(fichas)
    from sentence_transformers import SentenceTransformer
    model = SentenceTransformer(MODEL, device="cpu")
    texts = [ficha_text(fichas[c]["ficha"]) for c in ids]
    vecs = model.encode(["passage: " + t for t in texts], normalize_embeddings=True, convert_to_numpy=True).astype("float32")
    revision = tnt_lib_revision()
    np.savez(os.path.join(args.dir, "ficha_embeddings.npz"), ids=np.array(ids), vectors=vecs, texts=np.array(texts),
             model=MODEL, revision=revision)
    vec = dict(zip(ids, vecs))
    t_embed = timer.mark("embed")
    log, decisions = {}, []
    by_leaf = {}
    for c in ids:
        by_leaf.setdefault(assign[c]["path"], []).append(c)
    merges = []
    for leaf, members in sorted(by_leaf.items()):
        status = {}
        for i, a in enumerate(members):
            for b in members[i + 1:]:
                st, diag = pair_status(float(vec[a] @ vec[b]), fichas[a]["ficha"], fichas[b]["ficha"], cos_min, jac_min)
                if st == "near":
                    fa, fb = fichas[a]["ficha"], fichas[b]["ficha"]
                    prompt = "Sesión A: %s\nSesión B: %s" % (ficha_text(fa), ficha_text(fb))
                    obj, _ = tnt_lib.ask_json([{"role": "system", "content": SYSTEM}, {"role": "user", "content": prompt}],
                                              SCHEMA, "duplicado", max_tokens=120, log=log)
                    same = bool(obj and obj["mismo_tema"])
                    decisions.append({"a": a, "b": b, "leaf": leaf, "cos": round(float(vec[a] @ vec[b]), 4), **diag,
                                      "mismo_tema": same, "motivo": (obj or {}).get("motivo", "")})
                    st = "llm" if same else None
                if st:
                    status[(a, b)] = status[(b, a)] = st
        for group in complete_groups(members, lambda x, y: (x, y) in status):
            group.sort(key=lambda c: ((start.get(c) or "9999"), c))
            canon = group[0]
            for m in group[1:]:
                src = "llm" if any(status.get((m, o)) == "llm" for o in group if o != m) else "rule"
                merges.append({"card": m, "canonical": canon, "leaf": leaf, "cosine": round(float(vec[m] @ vec[canon]), 4),
                               "source": src})
    t_dedup = timer.mark("dedup")
    out = {"merges": merges, "decisions": decisions, "llm": log, "timing": {"embed_s": t_embed, "dedup_s": t_dedup},
           "model": MODEL, "revision": revision}
    json.dump(out, open(os.path.join(args.dir, "dedup.json"), "w"), ensure_ascii=False, indent=1)
    print(json.dumps({"merged": len(merges), "groups": len({m["canonical"] for m in merges}),
                      "by_source": {s: sum(1 for m in merges if m["source"] == s) for s in ("rule", "llm")},
                      "llm_pairs": len(decisions), "llm_same": sum(1 for d in decisions if d["mismo_tema"]),
                      "timing": out["timing"]}))
    return 0


def tnt_lib_revision():
    home = os.environ.get("HF_HOME") or os.path.join(os.path.expanduser("~"), ".cache", "huggingface")
    try:
        with open(os.path.join(home, "hub", "models--" + MODEL.replace("/", "--"), "refs", "main")) as fh:
            return fh.read().strip()
    except OSError:  # no cached ref: the revision is unknown
        return "unknown"


if __name__ == "__main__":
    sys.exit(main())
