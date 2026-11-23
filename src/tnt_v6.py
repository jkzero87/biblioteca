#!/usr/bin/env python3
"""v6: rule-first test routing, write-based project signals, and local TnT splits of big leaves.

1. Tests by rule, before the summary's tipo (in this order):
   (a) veto: the session wrote inside a project folder or ran git -> never a test (tnt_lib.path_signals);
   (b) duplicate group >= 3 sessions (the v4 rule over first messages), or a first message equal to a probe prompt
       of config/test_sessions.yaml after normalization -> test;
   (c) an empty session -> test: no user messages ('rule:empty'), or fewer than min_content_words content words
       in its user messages ('rule:short', the same threshold v4 used).
   Only when no rule applies does the summary's tipo decide. card_node.assign_source records the deciding rule.
2. Paths: a write inside a project folder fixes the project; reads are passed to the 27B as hints; arguments of
   du, df, ls, find and tree do not count. Only cards whose fixed projects changed against v5, or that leave the
   test domain, are classified again with the 27B (enum over the allowed leaves).
3. Duplicates are recomputed per leaf with the v5 summary rule (tnt_dedup.pair_status); the 27B decisions taken in
   v5 for the same pairs are reused, only new near pairs are asked.
4. Every leaf with more than 8 canonical cards gets a local TnT round: the 27B proposes 2 to 4 subtopics from that
   leaf's summaries alone (Spanish-style slugs, none equal to an ancestor's), then each canonical card of the leaf is
   classified into one of them; merged cards follow their canonical card. Repeated while depth < 4. A split that
   leaves fewer than 2 non-empty subtopics is undone.
Writes data/arbol/v6/{assignments,taxonomy,dedup,rules,splits}.json.
Usage: tnt_v6.py [--db PATH] [--dir DIR] [--config DIR]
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
from extract import HARNESS_PREFIXES  # noqa: E402
from tnt_classify import SYSTEM as CLASSIFY_SYSTEM, leaves_of  # noqa: E402
from tnt_dedup import FAILED, SCHEMA as DUP_SCHEMA, SYSTEM as DUP_SYSTEM, ficha_text, pair_status  # noqa: E402

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
MAX_LEAF = 8
MAX_DEPTH = 4
SPLIT_SYSTEM = (
    "Subdivides un tema de una biblioteca de sesiones de trabajo. Con las fichas de ese tema propones de 2 a 4 subtemas"
    " que repartan las sesiones de forma clara. Reglas: slugs en español, minúsculas, sin tildes, con guiones, cortos;"
    " ningún slug igual a uno de la ruta del tema; título corto; descripción de UNA línea. Responde SOLO el JSON pedido.")
SPLIT_SCHEMA = {"type": "object", "properties": {"subtemas": {"type": "array", "minItems": 2, "maxItems": 4, "items": {
    "type": "object", "properties": {"slug": {"type": "string"}, "titulo": {"type": "string"}, "descripcion": {"type": "string"}},
    "required": ["slug", "titulo", "descripcion"], "additionalProperties": False}}},
    "required": ["subtemas"], "additionalProperties": False}


def split_problems(obj, ancestors):
    """Problems with a proposed list of subtopics (2-4, valid slugs, unique, none in the forbidden set).

    The caller forbids the leaf's ancestors and every slug already in the taxonomy, so a subtopic never reads as a
    domain or another node (for example 'consultas-generales' under the test domain).
    """
    subs = obj.get("subtemas", [])
    problems = []
    if not 2 <= len(subs) <= 4:
        problems.append("deben ser de 2 a 4 subtemas")
    slugs = [s.get("slug", "") for s in subs]
    for s in slugs:
        if not tnt_lib.SLUG.match(s):
            problems.append("slug inválido: %s" % s)
        if s in ancestors:
            problems.append("el slug %s ya existe en la ruta o en la taxonomía" % s)
    if len(set(slugs)) != len(slugs):
        problems.append("hay slugs repetidos")
    for s in subs:
        if "\n" in s.get("descripcion", "") or not s.get("descripcion", "").strip():
            problems.append("%s: la descripción debe ser una línea" % s.get("slug"))
    return problems


def test_rule(veto, group_size, is_probe, words, tipo, min_words=5):
    """The rule that decides whether a card is a test: returns (is_test, tag). words is None for no user messages."""
    if veto:
        return False, "rule:veto"
    if group_size >= 3:
        return True, "rule:duplicate-group"
    if is_probe:
        return True, "rule:probe"
    if words is None:
        return True, "rule:empty"
    if words < min_words:
        return True, "rule:short"
    if tipo == "prueba":
        return True, "ficha:prueba"
    return False, None


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--db", default=os.path.join(ROOT, "data", "library.db"))
    ap.add_argument("--dir", default=os.path.join(ROOT, "data", "arbol"))
    ap.add_argument("--config", default=os.path.join(ROOT, "config"))
    args = ap.parse_args()
    out_dir = os.path.join(args.dir, "v6")
    os.makedirs(out_dir, exist_ok=True)
    aliases = yaml.safe_load(open(os.path.join(args.config, "aliases.yaml")))
    tests = yaml.safe_load(open(os.path.join(args.config, "test_sessions.yaml")))
    cfg = yaml.safe_load(open(os.path.join(args.config, "skeleton.yaml")))["placement"]
    fich = json.load(open(os.path.join(args.dir, "fichas.json")))
    fichas, group_size = fich["fichas"], fich["group_size"]
    for rec in fichas.values():
        if rec["ficha"] is None:
            rec["ficha"] = dict(FAILED)
    v5 = json.load(open(os.path.join(args.dir, "assignments.json")))["assignments"]
    tax = json.load(open(os.path.join(args.dir, "taxonomy.json")))
    dedup5 = json.load(open(os.path.join(args.dir, "dedup.json")))
    emb = np.load(os.path.join(args.dir, "ficha_embeddings.npz"))
    fvec = {str(c): emb["vectors"][i] for i, c in enumerate(emb["ids"])}
    con = sqlite3.connect("file:%s?mode=ro" % args.db, uri=True)
    rows = {r[0]: r[1:] for r in con.execute("SELECT id, cwd, source, first_message, start FROM cards")}
    con.close()
    home = aliases["home"].rstrip("/") + "/"
    folders = aliases["folders"]
    proj_path = {slug: "%s/%s" % (p["domain"], slug) for slug, p in aliases["projects"].items()}
    matchers = arbol_rules.probe_matchers(tests.get("probe_prompts") or [])
    ids = sorted(fichas)
    timer = tnt_lib.Timer()
    log = {}

    # 1-2. signals and rules
    sig, rule = {}, {}
    for c in ids:
        cwd, src, first, _ = rows[c]
        texts, calls = arbol_rules.session_activity(src, HARNESS_PREFIXES) if src and os.path.exists(src) else ([], [])
        s = tnt_lib.path_signals(calls, cwd, home, folders)
        s["empty"] = not texts
        s["content_words"] = sum(len(arbol_rules.content_words(t)) for t in texts) if texts else None
        sig[c] = s
        veto = bool(s["fixed"]) or s["used_git"]
        rule[c] = test_rule(veto, group_size[c], arbol_rules.is_probe(first, matchers), s["content_words"],
                            fichas[c]["ficha"]["tipo"], int(tests["min_content_words"]))
    t_rules = timer.mark("signals+rules")

    taxonomy = list(tax["nodes"])
    leaves = [l for l in leaves_of(taxonomy, tax["domains"])]
    desc = {n["path"]: n["descripcion"] for n in taxonomy}
    assign, reclassified = {}, []
    for c in ids:
        is_test, tag = rule[c]
        if is_test:
            assign[c] = {"path": tests["domain"], "source": tag}
            continue
        v5_fixed = sorted(fichas[c]["signals"]["rutas_de_proyecto_tocadas"])
        need = v5[c]["source"] == "rule" or v5_fixed != sig[c]["fixed"]
        if not need:
            assign[c] = {"path": v5[c]["path"], "source": v5[c]["source"] + ("+veto" if tag == "rule:veto" else "")}
            continue
        allowed, source = leaves, "llm"
        roots = [proj_path[p] for p in sig[c]["fixed"] if p in proj_path]
        if roots:
            sub = [l for l in leaves if any(l == r or l.startswith(r + "/") for r in roots)]
            if sub:
                allowed, source = sub, "paths+llm"
        if len(allowed) == 1:
            assign[c] = {"path": allowed[0], "source": "paths"}
        else:
            f = fichas[c]["ficha"]
            hint = ("\nPista (archivos leídos de estos proyectos; no es obligatorio): %s" % ", ".join(sig[c]["hints"])) if sig[c]["hints"] else ""
            prompt = ("Ficha:\n- tema: %s\n- proyecto: %s\n- qué se hizo: %s\n- entidades: %s%s\n\nHojas posibles:\n%s"
                      % (f["tema"], f["proyecto"], f["que_se_hizo"], ", ".join(f["entidades"]), hint,
                         "\n".join("- %s: %s" % (l, desc.get(l, "dominio")) for l in allowed)))
            schema = {"type": "object", "properties": {"ruta": {"type": "string", "enum": allowed}},
                      "required": ["ruta"], "additionalProperties": False}
            obj, _ = tnt_lib.ask_json([{"role": "system", "content": CLASSIFY_SYSTEM}, {"role": "user", "content": prompt}],
                                      schema, "clasificacion", max_tokens=80,
                                      validate=lambda o: [] if o.get("ruta") in allowed else ["ruta fuera de la lista"], log=log)
            assign[c] = {"path": obj["ruta"] if obj else allowed[0], "source": source if obj else source + ":fallback"}
        reclassified.append({"card": c, "v5": v5[c]["path"], "v6": assign[c]["path"], "v5_fixed": v5_fixed,
                             "v6_fixed": sig[c]["fixed"], "hints": sig[c]["hints"], "why": "salió de pruebas" if v5[c]["source"] == "rule" else "señal de proyecto cambió"})
        if tag == "rule:veto":
            assign[c]["source"] += "+veto"
    t_classify = timer.mark("reclassify")

    # 3. duplicates per leaf, reusing v5 27B decisions
    cos_min, jac_min = float(cfg["duplicate_cosine"]), float(cfg["duplicate_jaccard"])
    cache = {tuple(sorted((d["a"], d["b"]))): d for d in dedup5["decisions"]}
    decisions, new_asked = [], 0
    by_leaf = {}
    for c in ids:
        by_leaf.setdefault(assign[c]["path"], []).append(c)
    start = {c: rows[c][3] for c in ids}

    def dedup_leaf(members):
        nonlocal new_asked
        status = {}
        for i, a in enumerate(members):
            for b in members[i + 1:]:
                cos = float(fvec[a] @ fvec[b])
                st, diag = pair_status(cos, fichas[a]["ficha"], fichas[b]["ficha"], cos_min, jac_min)
                if st == "near":
                    key = tuple(sorted((a, b)))
                    if key in cache:
                        same = cache[key]["mismo_tema"]
                        motivo, reused = cache[key]["motivo"], True
                    else:
                        prompt = "Sesión A: %s\nSesión B: %s" % (ficha_text(fichas[a]["ficha"]), ficha_text(fichas[b]["ficha"]))
                        obj, _ = tnt_lib.ask_json([{"role": "system", "content": DUP_SYSTEM}, {"role": "user", "content": prompt}],
                                                  DUP_SCHEMA, "duplicado", max_tokens=120, log=log)
                        same, motivo, reused = bool(obj and obj["mismo_tema"]), (obj or {}).get("motivo", ""), False
                        new_asked += 1
                    decisions.append({"a": a, "b": b, "cos": round(cos, 4), **diag, "mismo_tema": same, "motivo": motivo,
                                      "reused_from_v5": reused})
                    st = "llm" if same else None
                if st:
                    status[(a, b)] = status[(b, a)] = st
        merges = []
        for group in complete_groups(members, lambda x, y: (x, y) in status):
            group.sort(key=lambda c: ((start.get(c) or "9999"), c))
            for m in group[1:]:
                src = "llm" if any(status.get((m, o)) == "llm" for o in group if o != m) else "rule"
                merges.append({"card": m, "canonical": group[0], "cosine": round(float(fvec[m] @ fvec[group[0]]), 4), "source": src})
        return merges

    merges = []
    for leaf, members in sorted(by_leaf.items()):
        merges += dedup_leaf(sorted(members))
    t_dedup = timer.mark("dedup")

    # 4. local TnT splits of big leaves
    merged_of = {m["card"]: m["canonical"] for m in merges}
    splits = []
    queue = sorted(by_leaf)
    while queue:
        leaf = queue.pop(0)
        canon = [c for c, a in assign.items() if a["path"] == leaf and c not in merged_of]
        depth = leaf.count("/") + 1
        if len(canon) <= MAX_LEAF or depth >= MAX_DEPTH:
            continue
        weight = {c: 1 + sum(1 for m, k in merged_of.items() if k == c) for c in canon}
        ancestors = set(leaf.split("/")) | {n["path"].rsplit("/", 1)[-1] for n in taxonomy} | set(tax["domains"]) | {tests["domain"]}
        listing = "\n".join("- (peso %d) %s | %s" % (weight[c], fichas[c]["ficha"]["tema"], fichas[c]["ficha"]["que_se_hizo"][:160])
                            for c in sorted(canon, key=lambda c: -weight[c]))
        prompt = "Tema a subdividir: %s (%s)\nFichas (%d canónicas):\n%s" % (leaf, desc.get(leaf, ""), len(canon), listing)
        obj, attempts = tnt_lib.ask_json([{"role": "system", "content": SPLIT_SYSTEM}, {"role": "user", "content": prompt}],
                                         SPLIT_SCHEMA, "subtemas", max_tokens=800,
                                         validate=lambda o: split_problems(o, ancestors), log=log)
        if obj is None:
            splits.append({"leaf": leaf, "status": "propuesta inválida tras reintentos", "cards": len(canon)})
            continue
        children = ["%s/%s" % (leaf, s["slug"]) for s in obj["subtemas"]]
        cdesc = {"%s/%s" % (leaf, s["slug"]): s for s in obj["subtemas"]}
        chosen = {}
        for c in canon:
            f = fichas[c]["ficha"]
            p2 = ("Ficha:\n- tema: %s\n- qué se hizo: %s\n- entidades: %s\n\nSubtemas posibles:\n%s"
                  % (f["tema"], f["que_se_hizo"], ", ".join(f["entidades"]),
                     "\n".join("- %s: %s" % (ch, cdesc[ch]["descripcion"]) for ch in children)))
            schema = {"type": "object", "properties": {"ruta": {"type": "string", "enum": children}},
                      "required": ["ruta"], "additionalProperties": False}
            o2, _ = tnt_lib.ask_json([{"role": "system", "content": CLASSIFY_SYSTEM}, {"role": "user", "content": p2}],
                                     schema, "subtema", max_tokens=80, log=log)
            chosen[c] = o2["ruta"] if o2 else children[0]
        used = sorted({v for v in chosen.values()})
        if len(used) < 2:
            splits.append({"leaf": leaf, "status": "deshecha: todas las tarjetas cayeron en un solo subtema", "cards": len(canon),
                           "proposed": [s["slug"] for s in obj["subtemas"]]})
            continue
        for ch in used:
            s = cdesc[ch]
            taxonomy.append({"path": ch, "titulo": s["titulo"], "descripcion": s["descripcion"], "source": "split"})
            desc[ch] = s["descripcion"]
        for c, ch in chosen.items():
            assign[c] = {"path": ch, "source": assign[c]["source"] + "+split"}
        for m, k in merged_of.items():
            if k in chosen:
                assign[m] = {"path": chosen[k], "source": assign[m]["source"] + "+split"}
        splits.append({"leaf": leaf, "status": "dividida", "cards": len(canon), "attempts": attempts,
                       "children": {ch: sum(1 for v in chosen.values() if v == ch) for ch in used},
                       "dropped_empty": sorted(set(children) - set(used))})
        queue += used
    t_split = timer.mark("splits")
    for m in merges:  # merged cards always share their canonical card's final leaf
        assign[m["card"]]["path"] = assign[m["canonical"]]["path"]
    domains = sorted(set(tax["domains"]) | {tests["domain"]})
    json.dump({"assignments": assign, "reclassified": reclassified}, open(os.path.join(out_dir, "assignments.json"), "w"), ensure_ascii=False, indent=1)
    json.dump({"nodes": taxonomy, "fixed": tax["fixed"], "domains": domains}, open(os.path.join(out_dir, "taxonomy.json"), "w"), ensure_ascii=False, indent=1)
    json.dump({"merges": merges, "decisions": decisions, "new_asked": new_asked}, open(os.path.join(out_dir, "dedup.json"), "w"), ensure_ascii=False, indent=1)
    json.dump({"rules": {c: rule[c][1] for c in ids}, "signals": sig}, open(os.path.join(out_dir, "rules.json"), "w"), ensure_ascii=False, indent=1)
    json.dump({"splits": splits}, open(os.path.join(out_dir, "splits.json"), "w"), ensure_ascii=False, indent=1)
    stats = {"rules": {}, "reclassified": len(reclassified), "merged": len(merges), "new_near_pairs_asked": new_asked,
             "splits": [(s["leaf"], s["status"]) for s in splits], "llm": log,
             "timing": {"signals_rules_s": t_rules, "reclassify_s": t_classify, "dedup_s": t_dedup, "splits_s": t_split}}
    for c in ids:
        stats["rules"][rule[c][1] or "ficha"] = stats["rules"].get(rule[c][1] or "ficha", 0) + 1
    json.dump(stats, open(os.path.join(out_dir, "stats.json"), "w"), ensure_ascii=False, indent=1)
    print(json.dumps(stats, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
