#!/usr/bin/env python3
"""Tree phase 1, step 1: one unit vector per card with intfloat/multilingual-e5-small on CPU.

Reads cards from data/library.db over a read-only connection and writes data/arbol/embeddings.npz (ids, vectors,
texts, model, revision) plus data/arbol/embed_timing.json. The card text is
    "passage: " + first_message + " | proyecto: <basename> | archivos: <basenames> | commits: <hashes>"
because a card has no separate title or summary: first_message (the user's request, at most 300 chars) is both.
Vectors are L2-normalized, so a dot product is the cosine similarity.

Needs numpy and sentence-transformers (phase 1 used ~/jira-rag/.venv). The model is cached in ~/.cache/huggingface.
With --limit N only the N most recent cards by session end time (end DESC, id DESC as tiebreak) are embedded,
so downstream stages process the sample; the default embeds all cards.
Usage: arbol_embed.py [--db PATH] [--out DIR] [--limit N]
"""
import argparse
import json
import os
import sqlite3
import sys
import time

MODEL = "intfloat/multilingual-e5-small"
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
MAX_FILES = 12


def card_text(row):
    """Embedding input for one card (without the e5 prefix)."""
    first = " ".join((row["first_message"] or "").split())
    project = row["project"] or ""
    base = "" if project == "orphan" else os.path.basename(project.rstrip("/"))
    files = []
    for path in json.loads(row["files"] or "[]"):
        name = os.path.basename(path.rstrip("/"))
        if name and name not in files:
            files.append(name)
    commits = json.loads(row["commit_hashes"] or "[]")
    parts = [first]
    if base:
        parts.append("proyecto: " + base)
    if files:
        parts.append("archivos: " + ", ".join(files[:MAX_FILES]))
    if commits:
        parts.append("commits: " + ", ".join(commits[:6]))
    return " | ".join(parts)


def read_cards(db_path, limit=None):
    """Cards from a read-only connection.

    Without limit: all cards ordered by id. With limit: the `limit` most recent cards by session
    end time (end DESC, id DESC as tiebreak; NULL end sorts last).
    """
    con = sqlite3.connect("file:%s?mode=ro" % db_path, uri=True)
    con.row_factory = sqlite3.Row
    try:
        if limit is None:
            return con.execute(
                "SELECT id, first_message, files, commit_hashes, project FROM cards ORDER BY id").fetchall()
        return con.execute(
            "SELECT id, first_message, files, commit_hashes, project FROM cards"
            " ORDER BY end DESC, id DESC LIMIT ?", (limit,)).fetchall()
    finally:
        con.close()


def model_revision(name):
    """Hugging Face commit hash of the cached snapshot (refs/main), or 'unknown' when the cache has no ref."""
    home = os.environ.get("HF_HOME") or os.path.join(os.path.expanduser("~"), ".cache", "huggingface")
    ref = os.path.join(home, "hub", "models--" + name.replace("/", "--"), "refs", "main")
    try:
        with open(ref) as fh:
            return fh.read().strip() or "unknown"
    except OSError:  # no cached ref (offline snapshot or another cache layout)
        return "unknown"


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--db", default=os.path.join(ROOT, "data", "library.db"))
    ap.add_argument("--out", default=os.path.join(ROOT, "data", "arbol"))
    ap.add_argument("--limit", type=int, default=None,
                    help="embed only the N most recent cards by session end time (deterministic sample)")
    args = ap.parse_args()
    os.makedirs(args.out, exist_ok=True)
    t0 = time.monotonic()
    import numpy as np
    from sentence_transformers import SentenceTransformer
    rows = read_cards(args.db, args.limit)
    texts = [card_text(r) for r in rows]
    t_load0 = time.monotonic()
    model = SentenceTransformer(MODEL, device="cpu")
    t_load = time.monotonic() - t_load0
    t_enc0 = time.monotonic()
    vectors = model.encode(["passage: " + t for t in texts], batch_size=16, normalize_embeddings=True,
                           show_progress_bar=False, convert_to_numpy=True).astype("float32")
    t_enc = time.monotonic() - t_enc0
    revision = model_revision(MODEL)
    np.savez(os.path.join(args.out, "embeddings.npz"), ids=np.array([r["id"] for r in rows]), vectors=vectors,
             texts=np.array(texts), model=MODEL, revision=revision)
    total = time.monotonic() - t0
    timing = {"cards": len(rows), "dim": int(vectors.shape[1]), "model": MODEL, "revision": revision,
              "load_seconds": round(t_load, 2), "encode_seconds": round(t_enc, 2), "total_seconds": round(total, 2),
              "norms_min_max": [float(np.linalg.norm(vectors, axis=1).min()), float(np.linalg.norm(vectors, axis=1).max())]}
    json.dump(timing, open(os.path.join(args.out, "embed_timing.json"), "w"), indent=1)
    print(json.dumps(timing))


if __name__ == "__main__":
    sys.exit(main())
