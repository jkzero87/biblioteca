#!/usr/bin/env python3
"""Tests for library_search's path argument (src/library_server.py).

Every fixture path is INVENTED (this repo is public): sessions live under
/home/fake/... and the disk catalog under fake-disk/.... The real catalog
and the real data/library.db are never touched.

Cases:
  1. path inside a card's cwd -> session listed (date, tema, wrote/committed,
     card id), most recent first, capped at 8
  2. path inside a touched file (not the cwd) -> session listed
  3. component-wise matching: /fake/demo-proj does NOT match /fake/demo-proj-x
  4. catalog folder -> file count, total size, newest date
  5. catalog file -> size and date
  6. path not in the catalog -> up to 3 same-name entries (it may have moved)
  7. BIBLIOTECA_INDEX_CSV missing -> sessions only + one "not available" line
  8. CSV unreadable (a directory) -> sessions only + one "not available" line
  9. lazy load: the CSV is read on the first path query only, and re-read
     when its mtime changes
 10. query without path unchanged (same output, same validation errors)
 11. "~/..." is expanded against HOME for the sessions query (the answer
     still shows the path as the user gave it)
 12. a trailing slash on a "~/..." path matches too
 13. "./" relative paths are NOT expanded against the cwd (documented
     behavior: "./demo" matches only cards whose cwd/files are relative
     "demo", never the cwd-absolute equivalent)
 14. wrote/committed precision: a READ-ONLY session (file_classes "read",
     a commit hash it did not make, cwd outside) shows "no"
 15. an edit session (a write-class file inside the path) shows "yes"
 16. a commit session (commit hashes, cwd inside) shows "yes"; writes
     accounted for and all outside the path show "no"
 17. dates render in the local zone: a 01:00 UTC card shows the previous
     local day, and the zone is named once per answer (trailer), never
     per line

Run: .venv/bin/python3 -m pytest -q src/test_library_path.py
"""
import json
import os
import re
import sqlite3
import sys

import pytest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import library_server as L  # noqa: E402

DEMO = "/home/fake/demo-proj"          # invented session path
DEMO_X = "/home/fake/demo-proj-x"      # must NOT match DEMO (component-wise)

CSV_HEADER = ("disco,ruta,carpeta,tamano_bytes,tamano,fecha,tipo,extension\n")
CSV_ROWS = [
    "FAKE,fake-disk/proj-a/notes.md,proj-a,1000,1.0 KB,2026-01-02,documento,md",
    "FAKE,fake-disk/proj-a/sub/deep.txt,proj-a,2500,2.5 KB,2026-03-04,documento,txt",
    "FAKE,fake-disk/loose/standalone.md,loose,42,42 B,2026-02-02,documento,md",
    "FAKE,fake-disk/z1/notes.md,z1,10,10 B,2026-04-01,documento,md",
    "FAKE,fake-disk/z2/notes.md,z2,20,20 B,2026-04-02,documento,md",
    "FAKE,fake-disk/z3/notes.md,z3,30,30 B,2026-04-03,documento,md",
    "FAKE,fake-disk/z4/notes.md,z4,40,40 B,2026-04-04,documento,md",
]


def build_db(path):
    """Fixture DB with only the columns path mode and query mode read."""
    con = sqlite3.connect(path)
    con.executescript("""
    CREATE TABLE cards (
        id TEXT PRIMARY KEY, source TEXT, start TEXT, end TEXT, cwd TEXT,
        first_message TEXT, files TEXT, bash_commands TEXT, command_classes TEXT,
        file_classes TEXT, familiar_terms TEXT, familiar_classes TEXT,
        error_count INTEGER, n_commits INTEGER, n_writes INTEGER,
        access_count INTEGER, last_accessed TEXT, project TEXT, source_map TEXT);
    CREATE VIRTUAL TABLE cards_fts USING fts5(
        id, first_message, files_text, commands_text, cwd_text,
        tokenize='unicode61');
    CREATE VIRTUAL TABLE familiar_fts USING fts5(
        id, terms_text, tokenize='unicode61');
    CREATE TABLE session_summary (
        card_id TEXT PRIMARY KEY, tema TEXT NOT NULL);
    """)
    con.close()


def add_card(con, sid, start, end, cwd, files=None, file_classes=None,
             n_writes=0, n_commits=0, tema=None, first="fixture session"):
    con.execute(
        "INSERT INTO cards (id, source, start, end, cwd, first_message,"
        " files, file_classes, n_writes, n_commits, access_count,"
        " last_accessed, project)"
        " VALUES (:id, 'test', :start, :end, :cwd, :first, :files,"
        " :file_classes, :n_writes, :n_commits, 0, NULL, NULL)",
        {"id": sid, "start": start, "end": end, "cwd": cwd, "first": first,
         "files": json.dumps(files or []),
         "file_classes": json.dumps(file_classes) if file_classes else None,
         "n_writes": n_writes, "n_commits": n_commits})
    if tema is not None:
        con.execute("INSERT INTO session_summary VALUES (?, ?)", (sid, tema))
    con.execute(
        "INSERT INTO cards_fts VALUES (?, ?, ?, ?, ?)",
        (sid, first, " ".join(files or []), "", cwd or ""))


@pytest.fixture()
def env(tmp_path, monkeypatch):
    """Read-only fixture server on an invented DB; cache cleared per test."""
    monkeypatch.setattr(L, "READONLY", True)   # no refresh, no counters
    monkeypatch.delenv(L.INDEX_CSV_ENV, raising=False)
    L._INDEX_CSV_CACHE.clear()
    db_path = str(tmp_path / "library.db")
    build_db(db_path)
    db = L.Db(db_path)
    yield db
    db.close()
    L._INDEX_CSV_CACHE.clear()


def call(db, args):
    return L.dispatch("tools/call", {"name": "library_search",
                                     "arguments": args}, db, {})


def text_of(res):
    assert res.get("isError") is False, res
    return res["content"][0]["text"]


def write_csv(tmp_path, rows=None, name="fake_catalogo.csv"):
    p = tmp_path / name
    p.write_text(CSV_HEADER + "".join(r + "\n" for r in
                                      (rows if rows is not None else CSV_ROWS)),
                 encoding="utf-8")
    return str(p)


# --- 1. path inside a card's cwd ---------------------------------------
def test_path_inside_cwd(env):
    con = sqlite3.connect(env.path)
    add_card(con, "session-old", "2026-11-01T10:00:00", "2026-11-01T11:00:00",
             DEMO, tema="Old refactor", n_writes=2)
    add_card(con, "session-new", "2026-12-01T10:00:00", "2026-12-01T11:00:00",
             DEMO + "/src", tema="New fix", n_commits=1)
    add_card(con, "session-quiet", "2026-11-15T10:00:00", "2026-11-15T11:00:00",
             DEMO)  # no tema, no writes
    add_card(con, "session-other", "2026-12-05T10:00:00", "2026-12-05T11:00:00",
             "/home/fake/elsewhere", tema="Unrelated")
    con.commit()
    con.close()
    text = text_of(call(env, {"path": DEMO}))
    lines = text.splitlines()
    assert lines[0] == "Sessions in %s (3):" % DEMO
    assert lines[1].startswith("- 2026-12-01  New fix  wrote/committed: yes"
                               "  session-new"), lines[1]
    assert lines[2].startswith("- 2026-11-15  (no title)  wrote/committed: no"
                               "  session-quiet"), lines[2]
    assert lines[3].startswith("- 2026-11-01  Old refactor  wrote/committed:"
                               " yes  session-old"), lines[3]
    assert "session-other" not in text
    assert text.splitlines()[-1].startswith("[path: %s, 3 sessions," % DEMO)
    assert "Disk index not available: BIBLIOTECA_INDEX_CSV is not set." in text


# --- 2. path inside a touched file (not the cwd) ------------------------
def test_path_inside_touched_files(env):
    # No file_classes on this card: it cannot tell writes from reads, so
    # the best available signal (n_writes > 0) grants the "yes".
    con = sqlite3.connect(env.path)
    add_card(con, "session-files", "2026-12-02T10:00:00", "2026-12-02T11:00:00",
             "/home/fake/other-place",
             files=[DEMO + "/src/app.py", "/tmp/read-me.txt"],
             tema="Touched the demo", n_writes=1)
    con.commit()
    con.close()
    text = text_of(call(env, {"path": DEMO}))
    assert "session-files" in text
    assert "wrote/committed: yes" in text


# --- 14. read-only session is "no" --------------------------------------
def test_readonly_session_is_no(env):
    """Regression for the false "wrote/committed: yes": a session that only
    READ a file inside the path. Its card mixes the read path into files,
    carries a commit hash it did not make (the regex captured "[mapa-historia
    555aa64]" from quoted tool output) and its cwd is outside the path:
    file_classes says "read", n_writes is 0, and the hash does not count
    because the cwd is not inside p."""
    con = sqlite3.connect(env.path)
    add_card(con, "session-reader", "2026-12-10T18:00:00", "2026-12-10T18:30:00",
             "/home/fake/other-place",
             files=[DEMO + "/descripciones.txt"], file_classes=["read"],
             n_writes=0, n_commits=1, tema="Read-only question")
    con.commit()
    con.close()
    text = text_of(call(env, {"path": DEMO}))
    line = next(l for l in text.splitlines() if "session-reader" in l)
    assert "wrote/committed: no" in line, line


# --- 15. edit session is "yes" ------------------------------------------
def test_write_inside_path_is_yes(env):
    con = sqlite3.connect(env.path)
    add_card(con, "session-editor", "2026-12-02T10:00:00", "2026-12-02T11:00:00",
             "/home/fake/other-place",
             files=[DEMO + "/src/app.py", "/tmp/read-me.txt"],
             file_classes=["write", "read"], n_writes=1,
             tema="Edited the demo")
    con.commit()
    con.close()
    text = text_of(call(env, {"path": DEMO}))
    assert "- 2026-12-02  Edited the demo  wrote/committed: yes" in text


# --- 16. commit session is "yes"; writes outside are "no" ---------------
def test_commit_cwd_inside_is_yes(env):
    con = sqlite3.connect(env.path)
    add_card(con, "session-committer", "2026-12-02T10:00:00",
             "2026-12-02T11:00:00", DEMO + "/src",
             tema="Committed inside", n_commits=1)
    con.commit()
    con.close()
    text = text_of(call(env, {"path": DEMO}))
    assert "wrote/committed: yes" in text


def test_writes_outside_path_are_no(env):
    """file_classes accounts for every write (1 == n_writes) and the write
    is outside the path: "no" even though the cwd is inside."""
    con = sqlite3.connect(env.path)
    add_card(con, "session-elsewhere", "2026-12-02T10:00:00",
             "2026-12-02T11:00:00", DEMO,
             files=["/tmp/app.py"], file_classes=["write"], n_writes=1,
             tema="Wrote elsewhere")
    con.commit()
    con.close()
    text = text_of(call(env, {"path": DEMO}))
    assert ("wrote/committed: no  session-elsewhere") in text


# --- 17. local dates, zone once per answer -------------------------------
def test_utc_card_shows_previous_local_day(env, monkeypatch):
    """A 01:00 UTC card is 20:00 the PREVIOUS day in America/Bogota: the
    line shows the previous local day, and the zone is named once (the
    trailer), never per line."""
    try:
        from zoneinfo import ZoneInfo
        tz = ZoneInfo("America/Bogota")
    except Exception:
        pytest.skip("zoneinfo/tzdata for America/Bogota unavailable")
    import search as S
    monkeypatch.setattr(S, "_LOCAL_TZ", tz)
    con = sqlite3.connect(env.path)
    add_card(con, "session-night", "2026-12-11T01:00:00",
             "2026-12-11T02:00:00", DEMO, tema="Night session")
    con.commit()
    con.close()
    text = text_of(call(env, {"path": DEMO}))
    lines = text.splitlines()
    assert lines[1] == ("- 2026-12-10  Night session  wrote/committed: no"
                        "  session-night"), lines[1]
    assert text.count("America/Bogota") == 1
    assert text.splitlines()[-1].endswith("times: America/Bogota]")


# --- 3. component-wise matching -----------------------------------------
def test_prefix_folder_does_not_match(env):
    con = sqlite3.connect(env.path)
    add_card(con, "session-x", "2026-12-02T10:00:00", "2026-12-02T11:00:00",
             DEMO_X, tema="Neighbour folder")
    con.commit()
    con.close()
    text = text_of(call(env, {"path": DEMO}))
    assert "Sessions in %s: none" % DEMO in text
    assert "session-x" not in text


# --- max 8, most recent first -------------------------------------------
def test_max_eight_sessions(env):
    con = sqlite3.connect(env.path)
    for i in range(10):
        add_card(con, "session-%02d" % i,
                 "2026-11-%02dT10:00:00" % (i + 1),
                 "2026-11-%02dT11:00:00" % (i + 1),
                 DEMO, tema="Session %d" % i)
    con.commit()
    con.close()
    text = text_of(call(env, {"path": DEMO}))
    assert lines_head(text) == "Sessions in %s (10, showing 8):" % DEMO
    body = [l for l in text.splitlines() if l.startswith("- ")]
    assert len(body) == 8
    assert "session-09" in text          # most recent kept
    assert "session-02" in text          # 8 newest: 09..02
    assert "session-01" not in text and "session-00" not in text


def lines_head(text):
    return text.splitlines()[0]


# --- 4. catalog folder stats ---------------------------------------------
def test_catalog_folder_stats(env, tmp_path, monkeypatch):
    csv = write_csv(tmp_path)
    monkeypatch.setenv(L.INDEX_CSV_ENV, csv)
    text = text_of(call(env, {"path": "/fake-disk/proj-a"}))
    # absolute path matched the catalog-relative folder via component suffix
    assert "is a folder" in text
    assert "2 files" in text
    assert "3.4 KB" in text              # 1000 + 2500 bytes
    assert "2026-03-04" in text          # newest fecha
    assert "(as 'fake-disk/proj-a' in the catalog)" in text


def test_catalog_folder_relative(env, tmp_path, monkeypatch):
    csv = write_csv(tmp_path)
    monkeypatch.setenv(L.INDEX_CSV_ENV, csv)
    text = text_of(call(env, {"path": "fake-disk/proj-a/"}))
    assert "is a folder: 2 files, 3.4 KB, newest 2026-03-04." in text


# --- 5. catalog file ------------------------------------------------------
def test_catalog_file(env, tmp_path, monkeypatch):
    csv = write_csv(tmp_path)
    monkeypatch.setenv(L.INDEX_CSV_ENV, csv)
    text = text_of(call(env, {"path": "fake-disk/loose/standalone.md"}))
    assert "is a file in the catalog: 42 B, 2026-02-02." in text


# --- 6. moved file found by name ------------------------------------------
def test_moved_file_same_name(env, tmp_path, monkeypatch):
    csv = write_csv(tmp_path)
    monkeypatch.setenv(L.INDEX_CSV_ENV, csv)
    text = text_of(call(env, {"path": "/fake-disk/gone/notes.md"}))
    assert "is not in the catalog; 5 same-name entries" in text
    shown = [l for l in text.splitlines() if l.startswith("- fake-disk/")]
    assert len(shown) == L.PATH_MAX_SAME_NAME   # capped at 3
    assert any("fake-disk/proj-a/notes.md" in l for l in shown)


def test_path_not_in_catalog_at_all(env, tmp_path, monkeypatch):
    csv = write_csv(tmp_path)
    monkeypatch.setenv(L.INDEX_CSV_ENV, csv)
    text = text_of(call(env, {"path": "fake-disk/nothing-here.bin"}))
    assert "Disk index: fake-disk/nothing-here.bin is not in the catalog." \
        in text


# --- 7. env var missing ----------------------------------------------------
def test_env_missing_sessions_only(env):
    con = sqlite3.connect(env.path)
    add_card(con, "session-e", "2026-12-02T10:00:00", "2026-12-02T11:00:00",
             DEMO, tema="Env missing case")
    con.commit()
    con.close()
    text = text_of(call(env, {"path": DEMO}))
    assert "session-e" in text
    disk_lines = [l for l in text.splitlines() if l.startswith("Disk index")]
    assert disk_lines == ["Disk index not available: BIBLIOTECA_INDEX_CSV"
                          " is not set."]


# --- 8. CSV unreadable ------------------------------------------------------
def test_csv_unreadable(env, tmp_path, monkeypatch):
    monkeypatch.setenv(L.INDEX_CSV_ENV, str(tmp_path))  # a directory
    text = text_of(call(env, {"path": DEMO}))
    assert "Disk index not available:" in text
    assert "cannot be read." in text


def test_csv_missing_file(env, tmp_path, monkeypatch):
    monkeypatch.setenv(L.INDEX_CSV_ENV, str(tmp_path / "nope.csv"))
    text = text_of(call(env, {"path": DEMO}))
    assert "Disk index not available:" in text
    assert "cannot be read." in text


# --- 9. lazy load + mtime invalidation --------------------------------------
def test_lazy_load_and_mtime_invalidation(env, tmp_path, monkeypatch):
    csv = write_csv(tmp_path, rows=[
        "FAKE,fake-disk/proj-a/notes.md,proj-a,1000,1.0 KB,2026-01-02,documento,md"])
    monkeypatch.setenv(L.INDEX_CSV_ENV, csv)
    assert csv not in L._INDEX_CSV_CACHE          # never read at start
    text1 = text_of(call(env, {"path": "fake-disk/proj-a"}))
    assert "1 files, 1000 B" in text1
    assert csv in L._INDEX_CSV_CACHE              # cached after first query
    rows, _key = L._INDEX_CSV_CACHE[csv]
    # rewrite the catalog with more rows and a newer mtime
    with open(csv, "a", encoding="utf-8") as fh:
        fh.write("FAKE,fake-disk/proj-a/extra.md,proj-a,500,500 B,"
                 "2026-05-05,documento,md\n")
    st = os.stat(csv)
    os.utime(csv, ns=(st.st_atime_ns, st.st_mtime_ns + 10**9))
    text2 = text_of(call(env, {"path": "fake-disk/proj-a"}))
    assert "2 files, 1.5 KB, newest 2026-05-05." in text2


# --- 10. query without path unchanged ---------------------------------------
def test_query_without_path_unchanged(env):
    con = sqlite3.connect(env.path)
    add_card(con, "session-q", "2026-12-02T10:00:00", "2026-12-02T11:00:00",
             DEMO, first="zebra fixture", tema="Query case")
    con.commit()
    con.close()
    r1 = call(env, {"query": "zebra"})
    r2 = call(env, {"query": "zebra", "path": None})
    # identical except the timing field in the trailer
    assert text_of(r1).splitlines()[:-1] == text_of(r2).splitlines()[:-1]
    text = text_of(r1)
    trailer = text.splitlines()[-1]
    assert trailer.startswith("[") and "results" in trailer \
        and "mode:" in trailer
    assert "session-q" in text


def test_query_still_required_without_path(env):
    res = call(env, {})
    assert res.get("isError") is True
    assert "needs a non-empty string 'query'" in res["content"][0]["text"]
    res = call(env, {"path": DEMO})   # path alone is enough
    assert res.get("isError") is False, res


def test_path_validation(env):
    res = call(env, {"query": "zebra", "path": 42})
    assert res.get("isError") is True
    assert "'path' must be a non-empty string" in res["content"][0]["text"]
    res = call(env, {"path": "   "})
    assert res.get("isError") is True


def test_path_query_no_match_keeps_path_answer(env):
    # path+query: a query matching none of the path's sessions returns
    # exactly the path-only answer plus one line "query matched none of
    # these sessions" (before: the query was ignored silently).
    con = sqlite3.connect(env.path)
    add_card(con, "session-i", "2026-12-02T10:00:00", "2026-12-02T11:00:00",
             DEMO, tema="Ignores query")
    con.commit()
    con.close()
    r1 = call(env, {"path": DEMO})
    r2 = call(env, {"query": "totally unrelated words", "path": DEMO})
    p_lines = text_of(r1).splitlines()
    c_lines = text_of(r2).splitlines()
    assert c_lines[:-1] == p_lines[:-1] + [
        "query matched none of these sessions"], c_lines
    # same path-mode trailer (timing field masked: it varies per call)
    assert re.sub(r"\d+\.\d+ ms", "T ms", c_lines[-1]) == \
        re.sub(r"\d+\.\d+ ms", "T ms", p_lines[-1]), (c_lines[-1], p_lines[-1])


# --- 11. "~" is expanded for the sessions query -------------------------
def test_tilde_expanded_for_matching(env, monkeypatch):
    # Cards store absolute cwd; "~/..." must be expanded to match them.
    # HOME is monkeypatched so the expansion is deterministic and invented.
    monkeypatch.setenv("HOME", "/home/fake")
    con = sqlite3.connect(env.path)
    add_card(con, "session-tilde", "2026-12-02T10:00:00", "2026-12-02T11:00:00",
             DEMO, tema="Tilde match")   # cwd == /home/fake/demo-proj
    con.commit()
    con.close()
    text = text_of(call(env, {"path": "~/demo-proj"}))
    assert "session-tilde" in text
    assert lines_head(text) == "Sessions in ~/demo-proj (1):"
    # The answer keeps the path the user gave it ("~" is NOT expanded here).
    assert text.splitlines()[-1].startswith("[path: ~/demo-proj, 1 sessions,")


# --- 12. trailing slash on a "~" path ------------------------------------
def test_tilde_trailing_slash_matches(env, monkeypatch):
    monkeypatch.setenv("HOME", "/home/fake")
    con = sqlite3.connect(env.path)
    add_card(con, "session-slash", "2026-12-02T10:00:00", "2026-12-02T11:00:00",
             DEMO, tema="Trailing slash")
    con.commit()
    con.close()
    text = text_of(call(env, {"path": "~/demo-proj/"}))
    assert "session-slash" in text
    # trailing slash is stripped from the displayed path too
    assert lines_head(text) == "Sessions in ~/demo-proj (1):"


# --- 13. "./" relative paths are NOT expanded against cwd ---------------
def test_relative_path_not_expanded_against_cwd(env, monkeypatch):
    # Documented behavior: "./demo-proj" is normalized to "demo-proj" but is
    # never resolved against the process cwd, so it does NOT match a card
    # whose cwd is the absolute /home/fake/demo-proj.
    monkeypatch.setenv("HOME", "/home/fake")
    con = sqlite3.connect(env.path)
    add_card(con, "session-abs", "2026-12-02T10:00:00", "2026-12-02T11:00:00",
             DEMO, tema="Absolute cwd")
    con.commit()
    con.close()
    text = text_of(call(env, {"path": "./demo-proj"}))
    assert "session-abs" not in text
    assert "Sessions in ./demo-proj: none" in text


# --- schema ----------------------------------------------------------------
def test_schema_has_path_and_stays_small():
    tool = next(t for t in L.TOOLS if t["name"] == "library_search")
    props = tool["inputSchema"]["properties"]
    assert "path" in props and props["path"]["type"] == "string"
    assert len(tool["description"]) <= 200