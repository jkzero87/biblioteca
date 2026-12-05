#!/usr/bin/env python3
"""Shared pieces of the v5 'summaries-first' tree (docs/design-arbol.md, section v5).

- ask_json: one chat request to the 27B on :8092 with thinking off and a strict JSON schema
  (response_format {"type": "json_schema", "json_schema": {"name", "strict", "schema"}}), validated again here.
- FICHA_SCHEMA / validate_ficha: the per-session summary and its checks (word limits, enum, confidence range).
- session_signals: mechanical signals computed before any model call (project paths touched, writes inside a
  project folder, git use, user texts).
- truncate_tokens: user texts cut to a token budget with the server's own tokenizer.
- taxonomy_problems: the slug and fan-out constraints on a taxonomy proposed by the model.
"""
import json
import os
import re
import subprocess
import sys
import time
import urllib.request

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import arbol_rules  # noqa: E402

URL = os.environ.get("ARBOL_LLM_URL", "http://127.0.0.1:8094")
SLUG = re.compile(r"^[a-z0-9]+(?:-[a-z0-9]+)*$")


def _auth():
    key = os.environ.get("LLAMA_API_KEY", "").strip()
    if not key:
        try:
            with open(os.path.expanduser("~/.config/llama/api_key")) as fh:
                key = next((l.strip() for l in fh if l.strip() and not l.startswith("#")), "")
        except OSError:  # no key file: a server without --api-key accepts no header
            key = ""
    return {"Authorization": "Bearer %s" % key} if key else {}


def _post(path, body, timeout=600):
    req = urllib.request.Request(URL + path, data=json.dumps(body).encode(),
                                 headers={"content-type": "application/json", **_auth()})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read())


def ask_json(messages, schema, name, max_tokens=600, validate=None, retries=2, log=None):
    """Ask the 27B for one JSON object matching schema; returns (obj, attempts) or (None, attempts).

    validate(obj) returns a list of problems; a non-empty list triggers a retry with the problems appended to the
    conversation, up to `retries` times. Token usage and attempts are added to `log` when given.
    """
    convo = list(messages)
    for attempt in range(1 + retries):
        body = {"messages": convo, "reasoning_effort": "none", "temperature": 0.2, "max_tokens": max_tokens,
                "response_format": {"type": "json_schema",
                                    "json_schema": {"name": name, "strict": True, "schema": schema}}}
        data = _post("/v1/chat/completions", body)
        text = data["choices"][0]["message"].get("content") or ""
        if log is not None:
            u = data.get("usage", {})
            log["requests"] = log.get("requests", 0) + 1
            log["prompt_tokens"] = log.get("prompt_tokens", 0) + u.get("prompt_tokens", 0)
            log["completion_tokens"] = log.get("completion_tokens", 0) + u.get("completion_tokens", 0)
        try:
            obj = json.loads(text)
        except json.JSONDecodeError:
            problems = ["la respuesta no es JSON válido"]
            obj = None
        else:
            problems = validate(obj) if validate else []
        if not problems:
            return obj, attempt + 1
        if log is not None:
            log["retries"] = log.get("retries", 0) + 1
        convo = convo + [{"role": "assistant", "content": text},
                         {"role": "user", "content": "Corrige y responde de nuevo el JSON completo. Problemas: " + "; ".join(problems)}]
    return None, 1 + retries


def tokenize(text):
    return _post("/tokenize", {"content": text}, timeout=120)["tokens"]


def truncate_tokens(texts, budget):
    """Join user texts and cut the result to `budget` tokens of the served model (keeps the beginning)."""
    joined = "\n---\n".join(texts)
    if not joined:
        return "", 0
    toks = tokenize(joined)
    if len(toks) <= budget:
        return joined, len(toks)
    return _post("/detokenize", {"tokens": toks[:budget]})["content"] + " […]", budget


def ficha_schema(projects):
    """JSON schema of a session summary; `projects` are the allowed project slugs (plus 'ninguno')."""
    return {
        "type": "object",
        "properties": {
            "tema": {"type": "string"},
            "proyecto": {"type": "string", "enum": sorted(projects) + ["ninguno"]},
            "que_se_hizo": {"type": "string"},
            "entidades": {"type": "array", "items": {"type": "string"}, "maxItems": 15},
            "tipo": {"type": "string", "enum": ["trabajo", "consulta", "prueba"]},
            "confianza": {"type": "number", "minimum": 0, "maximum": 1},
        },
        "required": ["tema", "proyecto", "que_se_hizo", "entidades", "tipo", "confianza"],
        "additionalProperties": False,
    }


def validate_ficha(obj, projects):
    """Problems with a summary object (empty list when valid)."""
    problems = []
    if not isinstance(obj, dict):
        return ["no es un objeto"]
    expected = {"tema", "proyecto", "que_se_hizo", "entidades", "tipo", "confianza"}
    if set(obj) != expected:
        problems.append("claves esperadas exactamente: %s" % ", ".join(sorted(expected)))
        return problems
    for key, limit in (("tema", 12), ("que_se_hizo", 40)):
        if not isinstance(obj[key], str) or not obj[key].strip():
            problems.append("%s debe ser un texto no vacío" % key)
        elif len(obj[key].split()) > limit:
            problems.append("%s tiene %d palabras; máximo %d" % (key, len(obj[key].split()), limit))
    if obj["proyecto"] not in set(projects) | {"ninguno"}:
        problems.append("proyecto debe ser uno de: %s o ninguno" % ", ".join(sorted(projects)))
    if not isinstance(obj["entidades"], list) or not all(isinstance(e, str) for e in obj["entidades"]):
        problems.append("entidades debe ser una lista de textos")
    if obj["tipo"] not in ("trabajo", "consulta", "prueba"):
        problems.append("tipo debe ser trabajo, consulta o prueba")
    c = obj["confianza"]
    if isinstance(c, bool) or not isinstance(c, (int, float)) or not 0 <= c <= 1:
        problems.append("confianza debe ser un número entre 0 y 1")
    return problems


def project_of_path(path, home, folders):
    """(project slug, folder) of the longest aliases entry containing an absolute path, or (None, None)."""
    if not path.startswith(home):
        return None, None
    rel = path[len(home):]
    best = None
    for key in folders:
        if key and (rel == key or rel.startswith(key + "/")) and (best is None or len(key) > len(best)):
            best = key
    return (folders[best], best) if best is not None else (None, None)


def session_signals(log_path, home, folders, harness_prefixes):
    """Mechanical signals of one session: user texts, project paths touched, writes inside a project, git."""
    texts, calls = arbol_rules.session_activity(log_path, harness_prefixes) if log_path and os.path.exists(log_path) else ([], [])
    touched, wrote_in = {}, set()
    used_git = False
    for name, args in calls:
        paths = [args.get(k) for k in ("file_path", "path", "filePath") if isinstance(args.get(k), str)]
        cmd = str(args.get("command") or "") if name == "bash" else ""
        paths += re.findall(r"(?:~|/home/[^/\s]+)/[^\s'\"|;&<>)]+", cmd)
        for p in paths:
            p = os.path.expanduser(p) if p.startswith("~") else p
            proj, folder = project_of_path(p, home, folders)
            if proj:
                touched.setdefault(proj, set()).add(folder)
                if name in arbol_rules.WRITE_TOOLS:
                    wrote_in.add(proj)
        if name == "bash" and arbol_rules.real_work_evidence([(name, args)]):
            if re.search(r"(?:^|[\s;&|(`])git\s", cmd):
                used_git = True
            for p in re.findall(r"(?:~|/home/[^/\s]+)/[^\s'\"|;&<>)]+", cmd):
                proj, _ = project_of_path(os.path.expanduser(p) if p.startswith("~") else p, home, folders)
                if proj:
                    wrote_in.add(proj)
    return {"texts": texts, "projects_touched": {p: sorted(f) for p, f in touched.items()},
            "wrote_in_project": sorted(wrote_in), "used_git": used_git}


def taxonomy_problems(nodes, fixed_paths):
    """Problems with a proposed taxonomy: a flat list of {path, titulo, descripcion} under fixed level-1 domains.

    Rules: every path segment is a lowercase Spanish-style slug (a-z, 0-9, hyphens); at most 4 levels; every
    parent path exists (level-1 domains and project nodes are fixed); no slug repeats an ancestor's slug;
    a model-created node with children has 2 to 8 children; descriptions are one line; fixed paths stay.
    """
    problems = []
    paths = [n.get("path", "") for n in nodes]
    present = set(paths) | set(fixed_paths)
    if len(set(paths)) != len(paths):
        problems.append("hay rutas repetidas")
    for n in nodes:
        p = n.get("path", "")
        segs = p.split("/")
        if not 2 <= len(segs) <= 4:
            problems.append("%s: debe tener entre 2 y 4 niveles (dominio/…)" % p)
            continue
        if any(not SLUG.match(s) for s in segs):
            problems.append("%s: cada parte debe ser un slug en minúsculas sin tildes, con guiones" % p)
        if len(set(segs)) != len(segs):
            problems.append("%s: un slug repite el de un ancestro" % p)
        if "/".join(segs[:-1]) not in present:
            problems.append("%s: su padre %s no existe" % (p, "/".join(segs[:-1])))
        if "\n" in str(n.get("descripcion", "")) or not str(n.get("descripcion", "")).strip():
            problems.append("%s: la descripción debe ser una línea no vacía" % p)
    for p in fixed_paths:
        if p.count("/") >= 1 and p not in paths:
            problems.append("%s: es un nodo fijo (proyecto) y no se puede quitar" % p)
    children = {}
    for p in present:
        if "/" in p:
            children.setdefault(p.rsplit("/", 1)[0], []).append(p)
    for parent, kids in children.items():
        if parent in fixed_paths or parent.count("/") == 0:
            continue  # domains and projects are exempt from the fan-out rule
        if not 2 <= len(kids) <= 8:
            problems.append("%s: tiene %d hijos; un nodo creado por el modelo debe tener entre 2 y 8" % (parent, len(kids)))
    return problems


class Timer:
    """Wall-clock step timer: t.mark('paso') records seconds since the previous mark."""

    def __init__(self):
        self.t0 = self.last = time.monotonic()
        self.steps = {}

    def mark(self, name):
        now = time.monotonic()
        self.steps[name] = round(now - self.last, 1)
        self.last = now
        return self.steps[name]


# ---- v6 path signals: only writes fix a project; reads are hints; listing commands do not count ----
import shlex  # noqa: E402

LISTING = {"du", "df", "ls", "find", "tree"}
READ_TOOLS = {"read", "grep", "glob", "read_image", "view"}
_SEGMENT = re.compile(r"\s*(?:&&|\|\||;|\||\n)\s*")


def _resolve(token, cur, home):
    tok = token.strip("'\"")
    if not tok or tok.startswith("-") or tok.startswith("$") or "://" in tok:
        return None
    if tok.startswith("~"):
        return os.path.normpath(home.rstrip("/") + tok[1:])
    if tok.startswith("/"):
        return os.path.normpath(tok)
    if cur and ("/" in tok or "." in tok):
        return os.path.normpath(os.path.join(cur, tok))
    return None


def bash_paths(command, cwd, home):
    """(written paths, read paths, used git) of one bash command.

    Segments are split on && || ; | and newlines; `cd X` changes the directory relative paths resolve against.
    Writes: targets of > and >> (not /dev/null or &N), arguments of tee, files of sed -i, and the destination (last
    argument) of mv and cp. Reads: path arguments of any other command, except listing commands (du, df, ls,
    find, tree), whose arguments count neither as reads nor as writes (their redirect targets still are writes).
    """
    writes, reads, git = [], [], False
    cur = cwd
    for seg in _SEGMENT.split(command or ""):
        seg = seg.strip()
        if not seg:
            continue
        for m in re.finditer(r"(?<![-=<>&0-9])(?:\d?)>{1,2}(?![=>&])\s*([^\s;&|<>]+)", seg):
            target = m.group(1)
            if target != "/dev/null":
                p = _resolve(target, cur, home)
                if p:
                    writes.append(p)
        bare = re.sub(r"\d?>{1,2}\s*[^\s;&|<>]+", " ", seg)
        try:
            toks = shlex.split(bare, posix=True)
        except ValueError:
            toks = bare.split()
        while toks and re.match(r"^[A-Za-z_][A-Za-z0-9_]*=", toks[0]):
            toks = toks[1:]
        if toks and toks[0] in ("sudo", "env", "nohup", "timeout"):
            toks = toks[1:] if toks[0] != "timeout" else toks[2:]
        if not toks:
            continue
        cmd, args = os.path.basename(toks[0]), toks[1:]
        if cmd == "git":
            git = True
        if cmd == "cd":
            p = _resolve(args[0], cur, home) if args else None
            cur = p or cur
            continue
        if cmd in LISTING:
            continue
        paths = [p for p in (_resolve(a, cur, home) for a in args) if p]
        if cmd == "tee":
            writes += paths
        elif cmd == "sed" and any(a == "-i" or a.startswith("-i") or a == "--in-place" for a in args):
            nonopt = [a for a in args if not a.startswith("-")]
            writes += [p for p in (_resolve(a, cur, home) for a in nonopt[1:]) if p]
        elif cmd in ("mv", "cp"):
            nonopt = [a for a in args if not a.startswith("-")]
            if nonopt:
                dest = _resolve(nonopt[-1], cur, home)
                if dest:
                    writes.append(dest)
                reads += [p for p in (_resolve(a, cur, home) for a in nonopt[:-1]) if p]
        else:
            reads += paths
    return writes, reads, git


def path_signals(calls, cwd, home, folders):
    """v6 project signals of one session from its tool calls.

    Returns {fixed: projects written into, hints: projects only read, used_git, writes, reads} where a write is a
    write-type tool's path or a bash write target (bash_paths) and a read is a read-type tool's path or a bash read.
    """
    writes, reads, git = [], [], False
    for name, args in calls:
        args = args or {}
        paths = [args.get(k) for k in ("file_path", "path", "filePath", "notebook_path") if isinstance(args.get(k), str)]
        paths = [_resolve(p, cwd, home) or p for p in paths]
        if name in arbol_rules.WRITE_TOOLS:
            writes += paths
        elif name in READ_TOOLS:
            reads += paths
        elif name == "bash":
            w, r, g = bash_paths(str(args.get("command") or ""), cwd, home)
            writes += w
            reads += r
            git = git or g
    fixed = sorted({project_of_path(p, home, folders)[0] for p in writes} - {None})
    hints = sorted({project_of_path(p, home, folders)[0] for p in reads} - {None} - set(fixed))
    return {"fixed": fixed, "hints": hints, "used_git": git,
            "writes": sorted(set(writes))[:20], "reads": sorted(set(reads))[:20]}
