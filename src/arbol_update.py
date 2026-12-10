#!/usr/bin/env python3
"""Incremental tree update: place the cards that arrived after the last build into the existing tree.

The full build (arbol_embed -> tnt_summarize -> tnt_v6 -> tnt_build) re-derives everything from scratch; when a
few new sessions arrive, this script reuses the same stages on only those cards and attaches them to existing
leaves. It never creates, renames or moves a node.

For every card in neither card_node nor card_merge (a second run finds none and does nothing):
1. Signals: the same mechanical signals as the pipeline -- tnt_v6's (session_activity + path_signals: fixed
   projects, git use, content words) and tnt_summarize's (session_signals) for the summary prompt.
2. Summary: tnt_summarize's SYSTEM prompt, tnt_lib.ficha_schema + validate_ficha through tnt_lib.ask_json; a
   session without user messages gets the rule ficha (tipo 'prueba') without a model call, as in tnt_summarize.
3. Test routing: tnt_v6.test_rule with the duplicate group size recomputed over ALL cards (complete linkage +
   duplicate_verdict, the thresholds of skeleton.yaml); test cards go to the leaves of the test domain.
4. Classification: tnt_v6's prompt with a JSON-schema enum over the existing leaves: fixed projects restrict the
   choice to the leaves under them, otherwise the model chooses among all leaves.
5. Fallback: when the 27B cannot pick a leaf (or the required set has none), the card goes to the leaf whose
   centroid has the highest cosine with the card vector and is recorded in card_update_review for review.
6. Each card is written in ONE transaction (session_summary + card_embedding + card_node [+ review row]), so a
   crash leaves the finished cards stored and the next run continues with the rest.
7. A leaf that grows past twice its size at build time raises a warning (nothing is changed).
8. Artifacts: the new vectors are appended to embeddings.npz and the new cards to tree_v6.json (cards, n_cards
   and centroids along each path, assign_source, summaries), so arbol_store.store and the coverage test see the
   same tree as the database.

Embedding reuses arbol_embed.card_text and the tree's model (intfloat/multilingual-e5-small); the cached
snapshot's revision must equal the tree's embedding_model_revision (HF_HOME points to scratch/hf-home when the
default cache has none), otherwise the script exits: a full rebuild is needed. The model server is never touched.

Usage: arbol_update.py [--db PATH] [--dir DIR] [--config DIR]
"""
import argparse
import datetime as dt
import json
import os
import sqlite3
import sys
import time

import numpy as np
import yaml

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import arbol_rules  # noqa: E402
import arbol_store  # noqa: E402
import tnt_lib  # noqa: E402
from arbol_embed import MODEL, card_text, model_revision  # noqa: E402
from arbol_place import complete_groups  # noqa: E402
from extract import HARNESS_PREFIXES  # noqa: E402
from tnt_build import unit  # noqa: E402
from tnt_classify import SYSTEM as CLASSIFY_SYSTEM  # noqa: E402
from tnt_dedup import FAILED  # noqa: E402
from tnt_summarize import SYSTEM as SUMMARY_SYSTEM  # noqa: E402
from tnt_v6 import test_rule  # noqa: E402

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
TOKEN_BUDGET = 1500
LLM_MODEL = "qwen4-35b-a3b-nvfp4 (Basalt :8094)"  # the model string tnt_summarize records
REVIEW_TABLE = "card_update_review"
# Every log line also goes here with an ISO timestamp: failures used to reach
# stderr only and nobody saw them (docs/arbol-diag-20261210.md).
ARBOL_LOG = os.path.join(ROOT, "data", "arbol_update.log")


def log(msg):
    """stderr plus the same line, prefixed with an ISO timestamp, appended to data/arbol_update.log.

    A log-file error never breaks the update: the stderr line is the contract.
    """
    print(msg, file=sys.stderr, flush=True)
    try:
        with open(ARBOL_LOG, "a") as fh:
            fh.write("%s %s\n" % (dt.datetime.now().astimezone().isoformat(timespec="seconds"), msg))
    except OSError:
        pass

# The e5 snapshot of the tree lives in scratch/hf-home; point HF_HOME there when the default cache has none.
if not os.environ.get("HF_HOME") and os.path.isdir(os.path.join(ROOT, "scratch", "hf-home")):
    os.environ["HF_HOME"] = os.path.join(ROOT, "scratch", "hf-home")


def load_tree(con):
    """The tree as stored in the database: nodes with children/merges, leaves and their classifier paths.

    A classifier path is the full slug path without the root ('ia-local/biblioteca/servidor-mcp'), the same
    paths tnt_classify and config/taxonomy use.
    """
    nodes = {}
    for r in con.execute("SELECT id, parent_id, slug, depth, description, centroid FROM nodes"):
        nodes[r["id"]] = {"id": r["id"], "parent": r["parent_id"], "slug": r["slug"], "depth": r["depth"],
                          "description": r["description"], "children": [], "cards": [], "merges": [],
                          "centroid": None if r["centroid"] is None else np.frombuffer(r["centroid"], dtype="<f4")}
    for r in con.execute("SELECT card_id, node_id FROM card_node"):
        nodes[r["node_id"]]["cards"].append(r["card_id"])
    for r in con.execute("SELECT card_id, node_id FROM card_merge"):
        nodes[r["node_id"]]["merges"].append({"card": r["card_id"]})
    for n in nodes.values():
        if n["parent"] is not None:
            nodes[n["parent"]]["children"].append(n["id"])
    root = [n for n in nodes.values() if n["parent"] is None][0]

    def rel_path(n):
        parts = [n["slug"]]
        p = n["parent"]
        while p is not None:
            parts.append(nodes[p]["slug"])
            p = nodes[p]["parent"]
        path = "/".join(reversed(parts))
        return path[len(root["slug"]) + 1:] if path.startswith(root["slug"] + "/") else path

    paths = {i: rel_path(n) for i, n in nodes.items()}
    leaves = sorted((paths[i], i) for i, n in nodes.items() if not n["children"])
    return {"nodes": nodes, "paths": paths, "leaves": leaves, "leaf_of_path": {p: i for p, i in leaves},
            "leaf_paths": [p for p, _ in leaves], "desc": {paths[i]: n["description"] for i, n in nodes.items()}}


def card_signals(row, home, folders):
    """Mechanical signals of one card with the same functions tnt_v6 and tnt_summarize use.

    Returns (v6 signals with empty/content_words, ficha signals with texts, user texts).
    """
    src = row["source"]
    texts, calls = arbol_rules.session_activity(src, HARNESS_PREFIXES) if src and os.path.exists(src) else ([], [])
    v6 = tnt_lib.path_signals(calls, row["cwd"], home, folders)
    v6["empty"] = not texts
    v6["content_words"] = sum(len(arbol_rules.content_words(t)) for t in texts) if texts else None
    return v6, tnt_lib.session_signals(src, home, folders, HARNESS_PREFIXES), texts


def embed_cards(rows):
    """One unit vector per card: arbol_embed.card_text + the tree's model, as arbol_embed.main does.

    Lazy import and module-level function so tests can stub this out without sentence-transformers.
    """
    from sentence_transformers import SentenceTransformer
    model = SentenceTransformer(MODEL, device="cpu")
    texts = ["passage: " + card_text(r) for r in rows]
    vectors = model.encode(texts, batch_size=16, normalize_embeddings=True, show_progress_bar=False,
                           convert_to_numpy=True).astype("float32")
    return {r["id"]: vectors[i] for i, r in enumerate(rows)}


def summarize_card(ficha_signals, group_size, projects, log):
    """One summary with tnt_summarize's prompt, schema and validation; rule ficha when there are no user messages."""
    sig = {"rutas_de_proyecto_tocadas": ficha_signals["projects_touched"],
           "escribio_en_carpeta_de_proyecto": ficha_signals["wrote_in_project"],
           "uso_git": ficha_signals["used_git"], "tamano_grupo_de_duplicados": group_size}
    base = {"signals": sig, "model": None, "created_at": dt.datetime.now(dt.timezone.utc).isoformat()}
    if not ficha_signals["texts"]:
        return {**base, "ficha": {"tema": "sesión vacía", "proyecto": "ninguno", "que_se_hizo": "",
                                  "entidades": [], "tipo": "prueba", "confianza": 1.0}, "source": "rule"}
    text, ntok = tnt_lib.truncate_tokens(ficha_signals["texts"], TOKEN_BUDGET)
    prompt = ("Proyectos válidos: %s.\nSeñales mecánicas de la sesión (calculadas, no las inventes): %s\n"
              "Mensajes del usuario (%d tokens):\n%s"
              % (", ".join(projects), json.dumps(sig, ensure_ascii=False), ntok, text))
    obj, attempts = tnt_lib.ask_json([{"role": "system", "content": SUMMARY_SYSTEM}, {"role": "user", "content": prompt}],
                                     tnt_lib.ficha_schema(projects), "ficha", max_tokens=500,
                                     validate=lambda o: tnt_lib.validate_ficha(o, projects), log=log)
    if obj is None:
        return {**base, "ficha": None, "source": "failed", "attempts": attempts}
    return {**base, "ficha": obj, "source": "llm", "attempts": attempts, "model": LLM_MODEL, "input_tokens": ntok}


def classify_card(ficha, hints, allowed, desc, log):
    """One classification with tnt_v6's prompt: a JSON-schema enum over the allowed leaves.

    Returns (path, 'paths'|'llm'), or (None, reason) when the 27B cannot pick a leaf of the list.
    """
    if len(allowed) == 1:
        return allowed[0], "paths"
    hint = ("\nPista (archivos leídos de estos proyectos; no es obligatorio): %s" % ", ".join(hints)) if hints else ""
    prompt = ("Ficha:\n- tema: %s\n- proyecto: %s\n- qué se hizo: %s\n- entidades: %s%s\n\nHojas posibles:\n%s"
              % (ficha["tema"], ficha["proyecto"], ficha["que_se_hizo"], ", ".join(ficha["entidades"]), hint,
                 "\n".join("- %s: %s" % (l, desc.get(l, "dominio")) for l in allowed)))
    schema = {"type": "object", "properties": {"ruta": {"type": "string", "enum": allowed}},
              "required": ["ruta"], "additionalProperties": False}
    obj, _ = tnt_lib.ask_json([{"role": "system", "content": CLASSIFY_SYSTEM}, {"role": "user", "content": prompt}],
                              schema, "clasificacion", max_tokens=80,
                              validate=lambda o: [] if o.get("ruta") in allowed else ["ruta fuera de la lista"],
                              log=log)
    if obj is None:
        return None, "la 27B no eligió una hoja válida de la lista"
    return obj["ruta"], "llm"


def nearest_leaf_path(vec, ctx, candidates=None):
    """The leaf whose centroid has the highest cosine with the card vector (both unit vectors)."""
    best, best_cos = None, -2.0
    for path, node_id in ctx["leaves"]:
        if candidates is not None and path not in candidates:
            continue
        centroid = ctx["nodes"][node_id]["centroid"]
        if centroid is None:
            continue
        cos = float(vec @ centroid)
        if cos > best_cos:
            best, best_cos = path, cos
    if best is None:
        raise SystemExit("ninguna hoja tiene centroide: el árbol no se puede actualizar de forma incremental")
    return best


def group_sizes(vec_all, first, cos_min, jac_min):
    """Duplicate group size per card over ALL cards: complete linkage over first messages, the tnt_summarize rule.

    The cosine matrix is precomputed so duplicate_verdict (entities + jaccard) only runs on pairs that pass the
    cosine threshold, which is the first condition it checks anyway.
    """
    ids = sorted(vec_all)
    cos = np.vstack([vec_all[c] for c in ids])
    cos = cos @ cos.T
    pos = {c: i for i, c in enumerate(ids)}

    def ok(a, b):
        c = float(cos[pos[a], pos[b]])
        if c < cos_min:
            return False
        return arbol_rules.duplicate_verdict(c, first[a], first[b], cos_min, jac_min) is None

    return {c: len(g) for g in complete_groups(ids, ok) for c in g}


def build_time_sizes(con, tree_path):
    """Cards each node held at build time: len(n["cards"]) of tree_v6.json when the file agrees with the
    database, else the card_node counts at the start of the run (the first incremental run is the build)."""
    if os.path.exists(tree_path):
        tree = json.load(open(tree_path))
        file_cards = {c for n in tree["nodes"] for c in n["cards"]}
        db_cards = {r[0] for r in con.execute("SELECT card_id FROM card_node")}
        if file_cards == db_cards:
            return {n["id"]: len(n["cards"]) for n in tree["nodes"]}, "tree_v6.json"
    return ({r[0]: r[1] for r in con.execute("SELECT node_id, COUNT(*) FROM card_node GROUP BY node_id")},
            "card_node counts at start")


def write_card(con, cid, node_id, assign_source, rec, vec, revision, review):
    """One transaction per card: summary, vector, placement (and the review row when the fallback was used)."""
    f = rec["ficha"]
    con.execute("BEGIN")
    try:
        con.execute("INSERT INTO session_summary (card_id, tema, proyecto, que_se_hizo, entidades, tipo, confianza,"
                    " signals, source, model, created_at) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                    (cid, f["tema"], f["proyecto"], f["que_se_hizo"], json.dumps(f["entidades"], ensure_ascii=False),
                     f["tipo"], f["confianza"], json.dumps(rec["signals"], ensure_ascii=False),
                     "rule" if rec["source"] != "llm" else "llm", rec.get("model"), rec["created_at"]))
        con.execute("INSERT INTO card_embedding (card_id, model, revision, vector) VALUES (?,?,?,?)",
                    (cid, MODEL, revision, vec.astype("<f4").tobytes()))
        con.execute("INSERT INTO card_node (card_id, node_id, assign_source) VALUES (?,?,?)",
                    (cid, node_id, assign_source))
        if review:
            con.execute("CREATE TABLE IF NOT EXISTS %s (card_id TEXT PRIMARY KEY, node_id INTEGER NOT NULL,"
                        " reason TEXT NOT NULL, created_at TEXT NOT NULL)" % REVIEW_TABLE)
            con.execute("INSERT INTO %s (card_id, node_id, reason, created_at) VALUES (?,?,?,?)" % REVIEW_TABLE,
                        (cid, node_id, review, dt.datetime.now(dt.timezone.utc).isoformat()))
        con.execute("COMMIT")
    except Exception:
        con.execute("ROLLBACK")
        raise


def sync_artifacts(tree_path, updates, vec_all, texts_by_id):
    """Keep the tree artifacts in sync with the database: append the new vectors to embeddings.npz and the new
    cards to tree_v6.json (cards, n_cards and centroids along each path, assign_source, summaries).

    updates: list of (card_id, node_id, assign_source, summary, vector); texts_by_id: card_text per new card.
    Only called when at least one card was updated and tree_v6.json exists; the database stays the source of
    truth for a later full rebuild.
    """
    npz_path = os.path.join(os.path.dirname(tree_path), "embeddings.npz")
    if os.path.exists(npz_path):
        emb = np.load(npz_path)
        ids = [str(x) for x in emb["ids"]]
        vectors = [np.asarray(v, dtype="float32") for v in emb["vectors"]]
        texts = list(emb["texts"])
        pos = {c: i for i, c in enumerate(ids)}
        for cid, _, _, _, vec in updates:
            if cid in pos:  # the card was already embedded (a card unlinked from the db): replace
                vectors[pos[cid]] = np.asarray(vec, dtype="float32")
                if cid in texts_by_id:
                    texts[pos[cid]] = texts_by_id[cid]
            else:
                pos[cid] = len(ids)
                ids.append(cid)
                vectors.append(np.asarray(vec, dtype="float32"))
                texts.append(texts_by_id[cid])
        np.savez(npz_path, ids=np.array(ids), vectors=np.vstack(vectors), texts=np.array(texts),
                 model=str(emb["model"]), revision=str(emb["revision"]))
    tree = json.load(open(tree_path))
    by_id = {n["id"]: n for n in tree["nodes"]}
    touched = set()
    for cid, node_id, source, summary, _ in updates:
        for n in tree["nodes"]:  # the card may still be listed on another leaf from a previous build
            if cid in n["cards"]:
                n["cards"].remove(cid)
                touched.add(n["id"])
        n = by_id[node_id]
        if cid not in n["cards"]:
            n["cards"].append(cid)
            n["cards"].sort()
        tree["assign_source"][cid] = source
        tree["summaries"][cid] = summary
        touched.add(node_id)

    def subtree(n):
        out = list(n["cards"]) + [m["card"] for m in n["merges"]]
        for ch in n["children"]:
            out += subtree(by_id[ch])
        return out

    for leaf_id in touched:
        cur = leaf_id
        while cur is not None:
            n = by_id[cur]
            cards = subtree(n)
            n["n_cards"] = len(cards)
            if cards:
                n["centroid"] = unit(np.mean([vec_all[c] for c in cards], axis=0)).tolist()
            cur = n["parent"]
    json.dump(tree, open(tree_path, "w"), ensure_ascii=False)


def run(con, args):
    aliases = yaml.safe_load(open(os.path.join(args.config, "aliases.yaml")))
    tests = yaml.safe_load(open(os.path.join(args.config, "test_sessions.yaml")))
    cfg = yaml.safe_load(open(os.path.join(args.config, "skeleton.yaml")))["placement"]
    home = aliases["home"].rstrip("/") + "/"
    folders = aliases["folders"]
    projects = sorted(aliases["projects"])
    proj_path = {slug: "%s/%s" % (p["domain"], slug) for slug, p in aliases["projects"].items()}
    tree_path = os.path.join(args.dir, "tree_v6.json")

    ctx = load_tree(con)
    new_cards = con.execute(
        "SELECT c.* FROM cards c LEFT JOIN card_node cn ON cn.card_id = c.id"
        " LEFT JOIN card_merge cm ON cm.card_id = c.id"
        " WHERE cn.card_id IS NULL AND cm.card_id IS NULL ORDER BY c.start, c.id").fetchall()
    if not new_cards:
        print(json.dumps({"new_cards": 0, "status": "nada que hacer"}))
        return 0
    pending = len(new_cards)
    if args.limit > 0 and pending > args.limit:
        print("AVISO: %d tarjetas pendientes; límite %d - se enlazarán %d, "
              "se recomienda una reconstrucción completa"
              % (pending, args.limit, args.limit))
        new_cards = new_cards[:args.limit]
    print("%d cards sin enlazar; se actualizarán una por una" % len(new_cards))

    tree_model, tree_rev = con.execute(
        "SELECT embedding_model, embedding_model_revision FROM nodes WHERE parent_id IS NULL").fetchone()
    if tree_model != MODEL:
        raise SystemExit("el árbol usa %s y este script %s: reconstruye el árbol completo" % (tree_model, MODEL))
    cache_rev = model_revision(MODEL)
    if cache_rev != tree_rev:
        raise SystemExit("la revisión del modelo en caché (%s) no es la del árbol (%s): ajusta HF_HOME o"
                         " reconstruye el árbol" % (cache_rev, tree_rev))

    vectors = embed_cards(new_cards)
    first = {r[0]: r[1] or "" for r in con.execute("SELECT id, first_message FROM cards")}
    vec_all = dict(vectors)
    for r in con.execute("SELECT card_id, vector FROM card_embedding"):
        vec_all.setdefault(r["card_id"], np.frombuffer(r["vector"], dtype="<f4"))
    missing = [c for c in first if c not in vec_all]
    if missing:
        # Cards without a vector sit this run out and stay pending for the next
        # one (the server embeds at most ARBOL_UPDATE_MAX_CARDS per start); the
        # cards that do have vectors are linked as usual and the exit stays 0.
        log("skipped %d cards without vector (pending for next run)" % len(missing))
    group_size = group_sizes(vec_all, first, float(cfg["duplicate_cosine"]), float(cfg["duplicate_jaccard"]))

    baseline, baseline_src = build_time_sizes(con, tree_path)
    counts = dict(baseline)
    matchers = arbol_rules.probe_matchers(tests.get("probe_prompts") or [])
    tok = {}  # LLM token counters (named tok, not log: log() is the logging function)
    updates, reviews, warnings, warned = [], [], [], set()
    for row in new_cards:
        cid = row["id"]
        t0 = time.monotonic()
        p_before, c_before = tok.get("prompt_tokens", 0), tok.get("completion_tokens", 0)
        v6, ficha_sig, _ = card_signals(row, home, folders)
        veto = bool(v6["fixed"]) or v6["used_git"]
        rec = summarize_card(ficha_sig, group_size[cid], projects, tok)
        if rec["ficha"] is None:
            rec["ficha"] = dict(FAILED)
        is_test, tag = test_rule(veto, group_size[cid], arbol_rules.is_probe(row["first_message"], matchers),
                                 v6["content_words"], rec["ficha"]["tipo"], int(tests["min_content_words"]))
        if is_test:
            allowed = [p for p in ctx["leaf_paths"] if p == tests["domain"] or p.startswith(tests["domain"] + "/")]
            base_source = tag
        else:
            allowed = ctx["leaf_paths"]
            base_source = "llm"
            roots = [proj_path[p] for p in v6["fixed"] if p in proj_path]
            if roots:
                sub = [l for l in ctx["leaf_paths"] if any(l == r or l.startswith(r + "/") for r in roots)]
                if sub:
                    allowed, base_source = sub, "paths+llm"
            if veto:
                base_source += "+veto"
        review = None
        if len(allowed) == 1:
            path, source = allowed[0], base_source if is_test else "paths"
        elif not allowed:
            path = nearest_leaf_path(vectors[cid], ctx)
            source, review = base_source + ":nearest", "no hay hojas en el conjunto permitido"
        else:
            path, csource = classify_card(rec["ficha"], v6["hints"], allowed, ctx["desc"], tok)
            if path is None:
                path = nearest_leaf_path(vectors[cid], ctx, allowed)
                source, review = base_source + ":nearest", csource
            else:
                source = "paths" if csource == "paths" else base_source
        node_id = ctx["leaf_of_path"][path]
        counts[node_id] = counts.get(node_id, 0) + 1
        base = baseline.get(node_id)
        if base is not None and counts[node_id] > 2 * base and node_id not in warned:
            warned.add(node_id)
            w = "la hoja %s pasó de %d tarjetas en la construcción a %d (más del doble)" % (path, base, counts[node_id])
            warnings.append(w)
            print("AVISO: " + w)
        f = rec["ficha"]
        summary = {**f, "signals": rec["signals"], "source": "rule" if rec["source"] != "llm" else "llm",
                   "model": rec.get("model"), "created_at": rec["created_at"]}
        write_card(con, cid, node_id, source, rec, vectors[cid], tree_rev, review)
        updates.append((cid, node_id, source, summary, vectors[cid]))
        if review:
            reviews.append({"card": cid, "path": path, "reason": review})
        ptok = tok.get("prompt_tokens", 0) - p_before
        ctok = tok.get("completion_tokens", 0) - c_before
        print("%s | %s | %.1fs | %d+%d tokens%s"
              % (cid, path, time.monotonic() - t0, ptok, ctok, " | REVISAR: %s" % review if review else ""))

    if updates and os.path.exists(tree_path):
        vec_all = {r["card_id"]: np.frombuffer(r["vector"], dtype="<f4")
                   for r in con.execute("SELECT card_id, vector FROM card_embedding")}
        sync_artifacts(tree_path, updates, vec_all, {row["id"]: card_text(row) for row in new_cards})
    # Cards skipped for lack of a vector are pending by design: exclude them from
    # the integrity check so the exit code stays 0 when the only issue is skips.
    expected = None if not missing else set(first) - set(missing)
    problems = arbol_store.integrity(con, expected_cards=expected)
    stats = {"new_cards": len(new_cards), "linked": len(updates), "pending": pending,
             "skipped": len(missing),
             "needs_review": reviews, "warnings": warnings,
             "baseline": baseline_src, "integrity_problems": problems,
             "llm": {k: tok.get(k, 0) for k in ("requests", "prompt_tokens", "completion_tokens", "retries")}}
    print(json.dumps(stats, ensure_ascii=False))
    return 0 if not problems else 1


def main(argv=None):
    ap = argparse.ArgumentParser(description="Enlaza las tarjetas nuevas del árbol en hojas existentes.")
    ap.add_argument("--db", default=os.path.join(ROOT, "data", "library.db"))
    ap.add_argument("--dir", default=os.path.join(ROOT, "data", "arbol"))
    ap.add_argument("--config", default=os.path.join(ROOT, "config"))
    ap.add_argument("--limit", type=int, default=0,
                    help="enlaza a lo más N tarjetas nuevas por ejecución (0 = todas); "
                         "el servidor de la biblioteca usa 20 en cada arranque")
    args = ap.parse_args(argv)
    con = sqlite3.connect(args.db, isolation_level=None)
    con.row_factory = sqlite3.Row
    # The MCP server reads and writes the same db while this runs (its own
    # transactions are one card each and short); wait instead of failing
    # with "database is locked".
    con.execute("PRAGMA busy_timeout=30000")
    try:
        return run(con, args)
    finally:
        con.close()


if __name__ == "__main__":
    sys.exit(main())