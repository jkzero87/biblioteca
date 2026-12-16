# dsh-biblioteca-cue

A DeepSeek Harness plugin that reminds the model that the biblioteca holds notes on what the user just wrote.

On the first step of every turn, an `agent/pre-step` hook (the mechanism dsh-recall uses for its arrival cap) crosses the user's message with the biblioteca familiarity index and appends up to `maxCuesPerTurn` lines to that step's messages, in this wording:

> Biblioteca: tienes notas sobre "<term>" (sesión <id>, <date>). Ábrelas con library_open("<id>") si aplican.

- **Index.** The cue vocabulary comes from file paths only: a familiar entry is kept only if it is an absolute path ("/...") or a "~/..." path with no whitespace, and the row's index terms (for df/IDF and card weights) are rebuilt as the space-joined kept entries. Command prose and paths with spaces never contribute tokens. The index is `familiar_fts_content` joined with `cards` from `library.db`, read once at load over a read-only SQLite connection (`node:sqlite`) and again when the file's size, mtime or inode changes. A failed reload keeps the previous index.
- **Score.** IDF = ln(cards / df) over the path-only index, with tokens split like FTS5 `unicode61`. Tokens shorter than 4 characters, digits and a short stop list never cue. A token cues only at `minIdf` or above. Its card is the one whose path entries containing it carry the highest weight (commit 3, write 2, any other class 1), ties to the newest card holding it, excluding the current session, and a turn names each card at most once.
- **Habituation.** A term cued once in a session is not cued again in it. The cued terms are read back from the session log, so a restart keeps them.
- **In the turn, logged.** The cue is a `user/message` with `source.kind: "biblioteca-cue"`, `form: "notice"` and `cues: [{ term, score, cardId, cardStart }]`. The system prompt is never touched, so the prompt cache stays valid. The model is never called.

## Config

```yaml
- id: biblioteca-cue
  name: dsh-biblioteca-cue
  config:
    dbPath: /home/jkzero/biblioteca/data/library.db   # absolute
    minIdf: 5.0                                       # positive
    maxCuesPerTurn: 2                                 # positive integer, default 2
```

A relative `dbPath`, a non-positive `minIdf`, a bad `maxCuesPerTurn` or an unreadable database fails at load.

## Place map (optional)

When `mapaNow` is set, the first step of a session also runs `ses mapa-now --cwd <workspace> --budget <budget>` and appends its stdout, once per session, as one more logged `user/message` (`source.kind: "biblioteca-mapa"`), before the cue message. The map does not depend on the user text. Absent, the feature is off. A run that fails or times out only logs `biblioteca-cue: mapa-now failed (...)`; the turn continues without the map.

```yaml
- id: biblioteca-cue
  name: dsh-biblioteca-cue
  config:
    dbPath: /home/jkzero/biblioteca/data/library.db
    minIdf: 5.0
    mapaNow:
      bin: /home/jkzero/rust-lab/target/release/ses   # absolute, required when mapaNow is present
      budget: 150                                     # positive integer, default 150
      timeoutMs: 1000                                 # positive integer, default 1000
```

A `mapaNow` without an absolute `bin`, or with a non-positive `budget` or `timeoutMs`, fails at load.

## Session profile (optional)

When `perfil` is set, the same once-per-session injection also carries the `ses perfil` output (~0.9 s; the binary defaults `--days 60 --budget 150`): three lines — header, projects by session count, file types. The lines ride first, in the same message as the place map (`source.kind: "biblioteca-mapa"`, summary `perfil + place map`), or alone as `source.kind: "biblioteca-perfil"` when `mapaNow` is off. The output is cached in `~/.cache/biblioteca/perfil.txt` under a `# YYYY-MM-DD` date line: a same-day (local date) cache is reused without running the binary; a stale cache is replaced by a fresh run, which rewrites the cache. Absent, the feature is off. A run that fails or times out only logs `biblioteca-cue: perfil failed (...)`; the turn continues and the place map still injects.

```yaml
- id: biblioteca-cue
  name: dsh-biblioteca-cue
  config:
    dbPath: /home/jkzero/biblioteca/data/library.db
    minIdf: 5.0
    perfil:
      bin: /home/jkzero/rust-lab/target/release/ses   # absolute, required when perfil is present
      args: [perfil]                                  # array of strings, default [perfil]
      timeoutMs: 2000                                 # positive integer, default 2000
```

A `perfil` without an absolute `bin`, with a non-string `args` entry, or with a non-positive `timeoutMs`, fails at load.

## Dry run

`node tools/dry_run.mjs --min-idf 4.0,5.0 --until 2026-11-23T13:31:00` runs the same selection over the Desktop session logs since 2026-11-08, read-only, and prints cue counts and examples.

## Tests

`npm install` once (it links the `@deepseek-ai/dsh-llm` test stub in `test/stub-dsh-llm`), then `npm test`.

## Install

`./install_desktop.sh` with the app closed. Adapted from `~/dsh-cite-sources/install_desktop.sh`: it packs the tgz into `$DSH_HOME/.local-packages`, adds the dependency and the bundle, installs with the app's pnpm, and restores in-place-patched plugin copies if pnpm rewrote them. No `compatibility.json` entry is needed: `engines.dsh` (`>=0.2.2-rc.5 <0.3.0`) decides alone.
