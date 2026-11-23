#!/usr/bin/env python3
"""Tree phase 1, step 3: name every node with the 27B on :8092, one node per request, thinking off.

Bottom-up, so a parent sees its children's titles. A leaf's prompt lists its cards' first messages (and project);
an internal node's prompt lists its children's titles and descriptions. The model answers JSON
{"slug", "titulo", "descripcion"}: a short Spanish kebab-case slug, a title and a one-line description.
- Forced project nodes keep the project directory name as slug; the model writes their title and description.
- The slug is normalized mechanically (slugify); siblings never share one (a numeric suffix is added); the
  root is named by rule ("biblioteca").
- An invalid answer is retried once; a second failure stops the run with an error.
Reads data/arbol/tree.json and cards from library.db (read-only); writes data/arbol/names.json and a timing line.
Usage: arbol_name.py [--db PATH] [--dir DIR] [--url http://127.0.0.1:8092]
"""
import argparse
import json
import os
import re
import sqlite3
import sys
import time
import urllib.request

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SLUG = re.compile(r"^[a-z0-9]+(?:-[a-z0-9]+)*$")
MAX_CARDS_IN_PROMPT = 12

SYSTEM = (
    "Nombras temas de una biblioteca de sesiones de trabajo de un agente de programación. "
    "Responde SOLO con un objeto JSON en una línea: "
    '{"slug": "...", "titulo": "...", "descripcion": "..."}. '
    "slug: 1 a 3 palabras en español, minúsculas, sin tildes, separadas por guiones, máximo 30 caracteres. "
    "titulo: máximo 6 palabras en español. "
    "descripcion: UNA línea en español, máximo 150 caracteres, que diga de qué tratan las sesiones. "
    "Usa solo lo que dicen los textos dados; no inventes nombres ni cifras."
)


def auth():
    key = os.environ.get("LLAMA_API_KEY", "").strip()
    if not key:
        try:
            with open(os.path.expanduser("~/.config/llama/api_key")) as fh:
                key = next((l.strip() for l in fh if l.strip() and not l.startswith("#")), "")
        except OSError:  # no key file: a server without --api-key accepts no header
            key = ""
    return {"Authorization": "Bearer %s" % key} if key else {}


def ask(url, prompt):
    body = {"messages": [{"role": "system", "content": SYSTEM}, {"role": "user", "content": prompt}],
            "reasoning_effort": "none", "temperature": 0.2, "max_tokens": 220}
    req = urllib.request.Request(url + "/v1/chat/completions", data=json.dumps(body).encode(),
                                 headers={"content-type": "application/json", **auth()})
    with urllib.request.urlopen(req, timeout=300) as resp:
        data = json.loads(resp.read())
    return data["choices"][0]["message"].get("content") or "", data.get("usage", {})


def slugify(text):
    """Mechanical slug: accents removed, lowercase, runs of other characters to one hyphen, cut to 30 at a hyphen."""
    import unicodedata
    s = unicodedata.normalize("NFKD", text)
    s = "".join(c for c in s if not unicodedata.combining(c)).lower()
    s = re.sub(r"[^a-z0-9]+", "-", s).strip("-")
    while len(s) > 30 and "-" in s:
        s = s.rsplit("-", 1)[0]
    return s[:30]


def parse(text):
    """The answer's JSON object, validated, with the slug normalized by slugify; None when it does not follow
    the format."""
    m = re.search(r"\{.*\}", text, re.S)
    if not m:
        return None
    try:
        obj = json.loads(m.group(0))
    except json.JSONDecodeError:
        return None
    slug = slugify(str(obj.get("slug", "")))
    title = " ".join(str(obj.get("titulo", "")).split())
    desc = " ".join(str(obj.get("descripcion", "")).split())
    if not SLUG.match(slug) or len(slug) > 30 or not title or not desc:
        return None
    return {"slug": slug, "title": title, "description": desc[:200]}


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--db", default=os.path.join(ROOT, "data", "library.db"))
    ap.add_argument("--dir", default=os.path.join(ROOT, "data", "arbol"))
    ap.add_argument("--url", default="http://127.0.0.1:8092")
    args = ap.parse_args()
    tree = json.load(open(os.path.join(args.dir, "tree.json")))
    nodes = tree["nodes"]
    con = sqlite3.connect("file:%s?mode=ro" % args.db, uri=True)
    first = {cid: " ".join((fm or "").split()) for cid, fm in con.execute("SELECT id, first_message FROM cards")}
    con.close()
    names = {}
    order = sorted((n for n in nodes if n["parent"] is not None), key=lambda n: -n["depth"])
    t0 = time.monotonic()
    requests = retries = 0
    tokens_in = tokens_out = 0
    for n in order:
        if n["children"]:
            lines = ["- %s: %s" % (names[c]["title"], names[c]["description"]) for c in n["children"]]
            prompt = "Este tema agrupa estos subtemas:\n" + "\n".join(lines)
        else:
            cards = n["cards"][:MAX_CARDS_IN_PROMPT]
            lines = ["- %s" % first.get(c, "")[:180] for c in cards]
            prompt = "Este tema agrupa %d sesiones. Primer mensaje del usuario en cada una%s:\n%s" % (
                len(n["cards"]), " (se muestran %d)" % len(cards) if len(n["cards"]) > len(cards) else "", "\n".join(lines))
        if n["project"]:
            prompt = "Todas son del proyecto «%s».\n" % n["project"] + prompt
        got = None
        for attempt in range(2):
            text, usage = ask(args.url, prompt)
            requests += 1
            tokens_in += usage.get("prompt_tokens", 0)
            tokens_out += usage.get("completion_tokens", 0)
            got = parse(text)
            if got:
                break
            retries += 1
        if got is None:
            print("node %d: invalid answer twice: %r" % (n["id"], text[:300]), file=sys.stderr)
            return 1
        if n["project"]:
            got["slug"] = n["project"]
        names[n["id"]] = got
        print("named #%d depth %d %s" % (n["id"], n["depth"], got["slug"]), flush=True)
    names[0] = {"slug": "biblioteca", "title": "Biblioteca", "description": "Raíz: todos los temas."}
    for n in nodes:  # sibling slugs are unique
        seen = {}
        for c in n["children"]:
            s = names[c]["slug"]
            if s in seen:
                seen[s] += 1
                names[c]["slug"] = "%s-%d" % (s, seen[s])
            else:
                seen[s] = 1
    elapsed = time.monotonic() - t0
    out = {"names": {str(k): v for k, v in names.items()},
           "timing": {"requests": requests, "retries": retries, "seconds": round(elapsed, 1),
                      "prompt_tokens": tokens_in, "completion_tokens": tokens_out}}
    json.dump(out, open(os.path.join(args.dir, "names.json"), "w"), ensure_ascii=False, indent=1)
    print(json.dumps(out["timing"]))
    return 0


if __name__ == "__main__":
    sys.exit(main())
