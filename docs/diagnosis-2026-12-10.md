# Diagnóstico biblioteca — 2026-12-10 (b)

Read-only diagnosis of how the biblioteca has worked in real sessions since the last
review (2026-12-05). Scope: every session created on/after 2026-12-05 00:00 -05:00
(desktop + manos headless), i.e. sessions whose log header `createdAt` >= cutoff.
Method: parsed session logs with `~/local-llm-lab/manos/sessions.py`; helpers in
`~/biblioteca/scratch/diag-20261210b/`. No code, config or data was changed; no
commit, no push. `data/library.db` mtime unchanged by this diagnosis (17:37:16 -05).

## STEP 1 — State of the library

| Item | Value | Proof |
|---|---|---|
| HEAD | `166acf8` "gitignore: ignore scratch/" | `git log --oneline -10` |
| Branch | `## main...origin/main`, 0 ahead / 0 behind | `git status -sb` |
| Working tree | one untracked file: `docs/diagnostico-20261210.md` (from a parallel session, not from this diagnosis) | `git status -sb` |
| library.db | `/home/jkzero/biblioteca/data/library.db`, 10,481,664 bytes, mtime 2026-12-10 17:37:16 -05 | `stat` |
| Cards | 612 | `SELECT COUNT(*) FROM cards` |
| indexed_logs rows | 603 | `SELECT COUNT(*) FROM indexed_logs` |
| Newest indexed session | log mtime 2026-12-10 17:35:54 -05 (last `indexed_at` 2026-12-10T22:37:16Z = 17:37:16 -05) | `SELECT MAX(mtime), MAX(indexed_at) FROM indexed_logs` |
| Newest session log on disk | created 2026-12-10 17:43:15 -05 (`session-f7c90379`, the diagnosis session itself); 627 log files on disk total | scan of `sessions/*/session-*` |
| Tree (arbol) | 100 nodes (`nodes` table and `data/arbol/tree_v6.json`); `nodes.updated_at` max 2026-12-05T02:16:48Z; `tree_v6.json` mtime 2026-12-05 11:39:21 -05; 384 of 612 cards linked (`card_node`) | sqlite + `stat` |

Sessions in scope NOT indexed: **8** (checked `session_id`/`path` against `indexed_logs`):

| Session | cwd | Created | Last event | Log size |
|---|---|---|---|---|
| session-7080443a | Downloads | 2026-12-07 10:11 | 10:11 | 329 B, 4 events (header only) |
| session-37966d61 | deepseek-harness | 2026-12-05 09:59 | 09:59 | 334 B, 4 events (header only) |
| session-a18ae709 | dsh-scratch | 2026-12-05 14:18 | 14:18 | 330 B, 4 events (header only) |
| session-852dda63 | hdd-indice | 2026-12-07 12:20 | 12:20 | 328 B, 4 events (header only) |
| session-f7c90379 | local-llm-lab | 2026-12-10 17:43 | 17:43 | 333 B, 4 events (header only; this diagnosis) |
| session-93912afc | local-llm-lab | 2026-12-10 17:30 | 17:42 | 46 KB, 71 events |
| session-70c1bd5c | local-llm-lab | 2026-12-10 17:37 | 17:38 | 72 KB, 117 events |
| session-2c472355 | biblioteca | 2026-12-10 17:41 | 17:44 | 140 KB, 148 events (parallel diagnosis run) |

The five 4-event logs contain no user messages. The last three started after the last
index run (17:37 -05).

## STEP 2 — Cues (`user/message` with `data.source.kind == "biblioteca-cue"`)

| Metric | Value |
|---|---|
| Sessions in scope | 166 |
| Sessions with ≥1 cue | 59 |
| Total cues | 93 |
| Cues pointing to a card of another project | 5 |
| Cue cards missing from `cards` table | 0 |
| Cues per session | 1 cue: 32 sessions; 2: 23; 3: 3; 6: 1 |

Cue terms are stored in `data.source.cues[]` (`term`, `score`, `cardId`, `cardStart`),
not in `data.cues`. The 5 cross-project cues:

| Session (cwd) | Term | Score | Card | Card project |
|---|---|---|---|---|
| session-48142d54 (local-llm-lab) | downloads | 5.26 | session-81555dd4 | orphan |
| session-56fbf17a (local-llm-lab) | downloads | 5.11 | session-81555dd4 | orphan |
| session-72f611e8 (local-llm-lab) | rust | 5.56 | session-f05fe96d | rust-lab |
| session-7893ec5c (local-llm-lab) | rust | 5.56 | session-f05fe96d | rust-lab |
| session-b95524cd (local-llm-lab) | rust | 5.56 | session-f05fe96d | rust-lab |

## STEP 3 — Did cues help?

Window per spec: the next 3 `assistant/message` / `tool/call` events after the cue.
"opened" = `library_open` called with the cue's `cardId` as id. "said-unrelated" = agent
text in the window containing "unrelated", "not applicable", "not directly", "no aplica".

| Classification | Count |
|---|---|
| opened + used | 32 |
| opened + unrelated | 0 |
| ignored | 61 |
| said-unrelated-without-opening | 0 |

- 39 cues had some `library_open` in the window; 32 of those were on the cue's own card
  (7 opened a different card).
- Median cue score: opened 5.66 (n=32) vs ignored 5.72 (n=61) — score does not separate
  opened from ignored.
- Of the 61 ignored cues, 59 were same-project, 2 cross-project.
- No agent text in any cue window contained the unrelated phrases; across the whole 59
  cued sessions there are 20 assistant messages containing those phrases (outside windows).

Examples (term → card → what the agent did):

1. **"node"** (score 5.72) → card session-41334c39 (biblioteca Phase 1 notes) in
   session-b54e6c08 → agent immediately called `library_open` on that card, then ran
   bash. Opened+used; no unrelated remark.
2. **"origin"** (6.12) → card session-5c175366 (two fixes in our plugins) in
   session-5688f54f → `library_open` on the cue card, then bash. Opened+used.
3. **"compare"** (5.03) → card session-abf97961 (install_desktop.sh investigation) in
   session-ae23bafe → `library_open` on the cue card, then web_search. Opened+used.
4. **"startup"** (6.12) → card session-7548128f (arbol_update at server startup) in
   session-5688f54f → not opened; agent said "STEP 1/2: Fix the test for Python 3.12.
   Let me look at the exact code first:" and ran bash. Ignored.
5. **"diagnostico"** (6.42) → card session-b54e6c08 (this same diagnosis task, earlier
   run) in session-2c472355 → not opened within the window; agent did todo_write + bash.
   Ignored.

## STEP 4 — Library tool calls in scope

46 of 166 sessions made ≥1 library tool call. Tool names appear as
`mcp__biblioteca__library_*`.

| Tool | Calls | Sessions | Errors (isError) | Median result size |
|---|---|---|---|---|
| library_search | 17 | 13 | 0 (0%) | 2,658 chars |
| library_open | 70 | 43 | 0 (0%) | 737 chars |
| library_browse | 0 | 0 | — | — |

Per-session isError rate: 0% in every session; all 87 calls returned a result.
No error strings to quote.

## STEP 5 — Open items from the last review

| Item | Result | Proof |
|---|---|---|
| test_server_stdio on port 8092? | No. `src/test_server_stdio.py:56`: `TOKENIZE_URL = "http://127.0.0.1:8094/tokenize"  # Basalt (was the retired 27B on :8092)` — 8092 appears only in that comment | `grep -n 8092` |
| Branch ahead of origin? | No: `git rev-list --count origin/main..main` = 0; no unpushed commits to list | git |

Test suite (run once; Python tests with `~/biblioteca/.venv/bin/python3`):

| Test | Summary line |
|---|---|
| test_search_and_or.py | venv run fails: `ModuleNotFoundError: No module named 'pytest'`; with system pytest (`/home/jkzero/anaconda3/bin/pytest`): passes (see combined run below) |
| test_server_stdio.py | `server exited cleanly on EOF (rc=0); stderr had 15 log lines` (exit 0) |
| test_arbol.py | `FAILED (failures=2)` — see below |
| test_arbol_embed_limit.py | `Ran 4 tests in 0.004s` / `OK` |
| test_arbol_startup.py | `Ran 5 tests in 1.104s` / `OK` |
| test_library_browse.py | `Ran 6 tests in 0.060s` / `OK` |
| test_rebuild_preserves_access.py | venv run fails: `ModuleNotFoundError: No module named 'pytest'`; with system pytest: passes |
| combined pytest run | `anaconda3/bin/pytest src/test_search_and_or.py src/test_rebuild_preserves_access.py -q` → `10 passed in 0.17s` |
| cue plugin JS tests | `node --test test/*.test.js` → `tests 35 / pass 35 / fail 0` |

test_arbol.py failures (verbatim, truncated):

1. `test_unlinked_cards_join_existing_leaves_and_second_run_is_a_no_op` —
   `AssertionError: {'nod…de': 536, 'card_merge': 76, 'card_embedding': … 612} != {'nod…de': 384, 'card_merge': 76, 'card_embedding': … 460}`
   (the second run changed counts instead of being a no-op).
2. `test_built_tree_stores_cleanly_on_a_copy` —
   `AssertionError: Lists differ: ['card session-03ace565-ada3-4691-9dd6-f1d…des'] != []`
   (integrity() returned a long non-empty list of problems on the copy).

## What fails

### (a) Our components

1. **Indexer gaps**: 8 in-scope sessions never indexed. Five are header-only logs
   (4 events, no user messages) scattered over 12-05..12-10; three (started 17:30–17:43
   on 12-10) postdate the last index run (17:37 -05). Newest indexed log mtime lags the
   newest log on disk by ~7 minutes at diagnosis time.
2. **Tree stale / incomplete**: tree last updated 2026-12-05 (nodes.updated_at max
   2026-12-05T02:16:48Z; tree_v6.json mtime 2026-12-05 11:39) while the library now has
   612 cards; only 384 cards are linked to nodes (`card_node`), leaving 228 unlinked.
3. **test_arbol.py fails (2 failures)**: arbol_update's second run is not a no-op
   (counts 384/460 → 536/612), and `arbol_store.integrity` returns problems on a stored
   tree copy (list starts at `card session-03ace565-…`).
4. **Test environment**: `.venv` lacks pytest, so test_search_and_or.py and
   test_rebuild_preserves_access.py cannot run with the project venv (they pass under the
   system anaconda pytest: 10 passed).
5. **Cue plugin**: fired in 59/166 sessions (93 cues); 5 cues pointed to another
   project's card (no project filter observed in the cue stream). Plugin tests pass
   35/35.
6. **library_browse**: 0 calls in scope — unused since 2026-12-05.

### (b) Model behavior

1. **Cues mostly ignored**: 61/93 cues (66%) produced no `library_open` on the cue card
   within the next 3 events; only 32/93 (34%) were opened+used.
2. **Score does not predict use**: median score of ignored cues (5.72) is equal to or
   higher than opened ones (5.66).
3. **No "unrelated" verdicts in cue windows**: 0/93 cues were followed within the window
   by text saying the notes were unrelated/not applicable; the agent either opened the
   card or proceeded without comment (20 such phrases appear elsewhere in cued sessions).
4. **Library tools work when called**: 0 errors in 87 calls (0% isError), so no evidence
   of server-side failures in this scope.

## Still unknown

- Whether the 228 unlinked cards would be placed correctly by a tree rebuild (the
  integrity failures in test_arbol.py suggest placement/store issues).
- Why five header-only sessions across four different days were never picked up by the
  indexer (skip rule not located in `src/build_index.py` / `src/extract.py`).
- Whether the 7 cues where the agent opened a *different* card than the cue's were
  deliberate (search-then-open) — not classified here.