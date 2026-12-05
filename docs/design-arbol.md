# Design: the topic tree (árbol)

Status: approved by the owner on 2026-11-23. Phase 1 (initial tree) is implemented on branch `feat/arbol`, as revised by the owner's decisions of the same day (v2, v3 and v4, below). Phases 2-4 are not implemented.

## Why

The library's cards are found only by exact words (two-level FTS5). The model does not search on its own, and word-level cues fire on common words that the index stores as parts of paths and commands: the 2026-11-23 dry run gave 0.73 cues per user message at the highest useful IDF threshold. A tree of topics, from general to specific, gives the model a small map it can read at session start and walk with ordinary file tools. It also gives cues a path ("you have notes under `ia-local/biblioteca/...`") instead of a single rare word.

## Data model

`data/library.db` stays the source of truth.

- **Migration `0001_arbol`** adds:
  - `nodes(id, parent_id, slug, title, description, aliases, key_identifiers, depth, created_at, updated_at, embedding_model, embedding_model_revision, name_source, centroid)`;
  - `card_node(card_id, node_id)`;
  - `card_embedding(card_id, model, revision, vector)`;
  - `schema_migrations`.
- **Migration `0002_arbol_v2`** adds:
  - the `name_source` values `human` and `pending`;
  - `card_merge(card_id, canonical_id, node_id, cosine)`;
  - the view `card_group`: per canonical card, its repetition count and the sessions merged into it.
- **Reversibility.** Each migration has a down. The 0002 down cannot keep `human` or `pending` under the 0001 CHECK, so it maps them to `rule` and `model`.
- **`name_source`:**
  - `human`: fixed by the owner (level 1, `config/skeleton.yaml`);
  - `rule`: named by a rule (root, projects from `config/aliases.yaml`, the `general` nodes);
  - `model`: written by the 27B and validated;
  - `pending`: the 27B's names failed validation, waiting for the owner.
- **Cards are the leaves.** A card is in exactly one node, either in `card_node` or merged through `card_merge` into a canonical card of the same node. Cards attach only to nodes without children.
- **Embedding model.** Every `nodes` row and every `card_embedding` row records the model name and revision. `src/arbol_store.py check` compares them with the model currently in the Hugging Face cache and reports any difference: changing the model means recomputing the tree.
- **Full rebuilds.** `src/build_index.py` copies the tree tables (`TREE_TABLES`) from the previous database into the rebuilt one. Card ids are session ids, so the tree's references survive a rebuild. `src/test_arbol.py` checks that a rebuild leaves the tree identical.

## Phase 1 — initial tree (implemented, v2)

1. **Embeddings.** `intfloat/multilingual-e5-small` on CPU, cached in `~/.cache/huggingface`.
   - Card text: `"passage: " + first_message + project + file names + commit hashes`. Node texts use the same `"passage: "` prefix: title, description and keywords.
   - Vectors are L2-normalized; similarity is cosine. Queries (phase 4) use `"query: "`.
   - `first_message` is the first non-empty user message. A session with no user message has an empty one.
   - The tooling runs from its own `.venv` (`requirements.txt`, exact versions, torch CPU build).
2. **Test sessions first, by behaviour** (v4, `config/test_sessions.yaml`). Before any cosine descent:
   - **Veto, first:** a session that wrote or edited a file (write, edit, str_replace-style tools, or bash with `>`, `>>`, `sed -i`, `tee`, `mv`, `cp`, `rm`; redirects into `/dev/null` and `>&` excluded) or ran git is real work and never goes to `pruebas-y-evaluaciones`.
   - **Otherwise it is a test when** its global duplicate group (the duplicate rule of step 4, over all cards) holds 3 or more sessions, or its user messages hold fewer than 5 content words, or its first message matches a probe prompt. Probe prompts are compared normalized; they are the chimi eval prompts of `tasks.py` and "Describe brevemente esta foto.".
   - There is no folder rule. `dsh-scratch`, `default-workspace`, `q-desktop-T2` and `q-desktop-T4` are "no project" in `config/aliases.yaml` and descend by content.
3. **Top-down placement** (`src/arbol_place.py`):
   - Level 1 is the owner's skeleton: seven domains with descriptions and keywords.
   - Level 2 holds the projects of `config/aliases.yaml` (working folder → project → domain), plus one `general` node per domain for cards that match none of its projects.
   - At each level a card takes the child whose description embedding has the highest cosine with it.
   - `config/aliases.yaml` maps paths relative to the home directory; the longest matching path wins, so a sub-folder can override its parent.
   - The folder prior (`folder_prior`, +0.02) breaks ties only. It is added to the folder's project and domain only when the card's content cosine with that project is already at or above `folder_prior_min_cosine`. With `auto`, that threshold is calibrated on every run: positives are cards with a folder project that touched files inside the project's folders, negatives are the rest, and the threshold maximizes Youden's J.
   - Nodes without cards are not created. `human` nodes are exempt from the 2-to-8-children rule.
4. **Duplicates** (v3). Two cards of the same node merge only when all three conditions hold, compared on their first user messages:
   - (a) the e5 cosine is ≥ `duplicate_cosine` (0.92);
   - (b) the entity sets are identical: proper names (a capitalized word that is not all capitals and does not start a sentence, plus acronyms in text not written all in capitals), numbers, paths, file names and identifiers (tokens with `_ - . /` or a digit, or camelCase), all lowercased and without accents;
   - (c) the Jaccard index of content words (Spanish and English stop words removed) is ≥ `duplicate_jaccard` (0.60). Typos are tolerated (v4): two content words of at least 5 letters count as equal when `rapidfuzz.fuzz.ratio` is ≥ 85, paired one to one with exact matches first. The entities of (b) still need exact equality after normalization.
   Groups use complete linkage: every pair of a group meets the three conditions. The group's earliest card is the canonical one, and the others go to `card_merge`; no session or card row is deleted.
5. **Leaf splits.** Ward clustering is used only to split a leaf holding more than `placement.max_leaf_cards` (8) canonical cards into 2 to 8 topics. k is chosen by cosine silhouette, on vectors centered on the leaf's mean. Nothing goes deeper than level 4.
6. **Names** (`src/arbol_name.py`). The 27B (:8092, `reasoning_effort: none`) names only levels 3 and 4, one node per request, top-down.
   - The prompt carries the parent's path and the node's titles with their weight, heaviest first, at most 8. A title's weight is its canonical card plus the duplicates merged behind it. The name must describe the heaviest group (v4).
   - The slug must differ from every ancestor's slug (v3) and must share a term with the heaviest title (v4).
   - An invalid answer is retried up to twice; after that the node stays `pending` (`pendiente-<id>`) and is listed for the owner.
7. **Report** (`src/arbol_report.py`):
   - The tree, the merged groups and the rejected pairs with the condition that rejected them, the content of `pruebas-y-evaluaciones`, the prior calibration and the worst-fitting cards.
   - Assignment quality is measured with leave-one-out centroids: each card's own leaf centroid is recomputed without it, and in the strict variant without its whole duplicate group.

## Phase 2 — export as folders (not implemented)

`~/biblioteca/arbol/<slug>/<slug>/...` holds a `_tema.md` per node, one `.md` per card, and an `INDICE.md` with levels 1 and 2. At session start `INDICE.md` goes into the context; the model navigates with `ls`, `cat` and `grep`.

## Phase 3 — insertion and consolidation (not implemented)

MemTree-style insertion:
- A new card descends from the root to the most similar child while the similarity exceeds a depth-dependent threshold. Otherwise a new node is created at that level.
- The descriptions of the parents on the path are updated.
- A node with more than 8 children is subdivided.
- Consolidation merges nodes that hold a single card.

## Phase 4 — path cues (not implemented)

A hook finds the best node for the user's message with a flattened search over all nodes (`"query: "` prefix) and cues the path, not a word.

## Success rule (fixed before measuring)

- Navigation reaches the correct leaf in at least 70 % of the checks.
- Cue precision is at least 60 %.
- `INDICE.md` is under 600 tokens.

## v5: summaries-first (branch `feat/arbol-tnt`)

The owner recalibrated the design on 2026-11-23 after reviewing how other systems organize agent memory. Instead of placing raw first messages by cosine, every session is first summarized by the model; the taxonomy is grown from the summaries, the summaries are classified into it, and a cheap classifier learns to reproduce that classification for insertion.

1. **Summary per session** (`src/tnt_summarize.py`).
   - The 27B (thinking off, strict JSON through `response_format` `{"type": "json_schema", "json_schema": {"name", "strict", "schema"}}`) writes `{tema (≤ 12 words), proyecto (an aliases project or "ninguno"), que_se_hizo (≤ 40 words), entidades [...], tipo: trabajo | consulta | prueba, confianza 0-1}`.
   - Input: the session's user messages, cut to 1500 tokens in total with the served model's tokenizer. Mechanical signals computed first go with them: project paths touched, files written inside a project folder, git use, and the size of the session's duplicate group (the v4 rule).
   - `tnt_lib.validate_ficha` checks every answer, and a failed check is retried up to twice.
   - A session with no user messages gets `tipo = prueba`, `tema = "sesión vacía"` without a model call.
   - Stored in `session_summary` (migration `0003_arbol_v5`) with the model and the date.
2. **Taxonomy, TnT-LLM style** (`src/tnt_taxonomy.py`).
   - Level 1 is the owner's skeleton. The starting taxonomy holds the aliases projects as fixed level-2 nodes.
   - The non-test summaries, shuffled with a fixed seed, go to the 27B in batches of 25 together with the current taxonomy. The model returns the whole updated taxonomy: it can add, merge, rename or move nodes, each with a one-line description.
   - `tnt_lib.taxonomy_problems` enforces the constraints: Spanish-style slugs; no slug equal to an ancestor's; 2-8 children for model-created parents; fixed nodes kept; at most 4 levels. An invalid proposal is retried twice and otherwise discarded for that batch.
   - The loop stops when a whole round leaves the set of paths unchanged, or after 4 rounds. Every round is in `docs/taxonomy-rounds/`.
3. **Classification** (`src/tnt_classify.py`). The 27B assigns every summary to a leaf; an `enum` restricts the answer to the allowed paths.
   - When the session touched project paths, the project is fixed and the model only chooses inside it (`assign_source = paths+llm`, or `paths` when a single leaf remains).
   - Test summaries go to `pruebas-y-evaluaciones` (`rule`). The rest choose among all leaves (`llm`).
4. **Cheap classifier** (`src/tnt_cheap.py`). e5-small embeddings of `"passage: " + tema + que_se_hizo + entidades`, with one logistic regression per level and one for the leaf, trained on the 27B labels. Accuracy is measured with 5-fold cross-validation. Saved to `data/arbol/cheap_classifier.joblib` with the embedding model name and revision; phase 3 insertion uses it.
5. **Duplicates** (`src/tnt_dedup.py`). The v4 rule becomes the candidate filter, now on the summaries.
   - Pairs that pass the cosine but miss (b) by a single entity per side, or (c) with a Jaccard in [0.45, 0.60), are decided by the 27B: same topic or not.
   - `card_merge.merge_source` records `rule` or `llm`.
6. **Gold set**: `~/dsh-compare/arbol-gold-20261123.csv` (the v4 canonical cards, with gold columns left for the owner) and `tools/score_gold.py` to compare v4 with v5.

References (as gathered by the owner):
- TnT-LLM: Wan et al., "TnT-LLM: Text Mining at Scale with Large Language Models" (Microsoft, KDD 2024): an LLM generates a taxonomy by iterating over minibatches of summaries, then labels data that trains a lightweight classifier.
- Codex rollout summaries: OpenAI Codex keeps each session's rollout and a compact summary of it, so memory is built from summaries rather than raw transcripts.
- Claude Code's per-project memory: memory scoped to a project (CLAUDE.md files), which motivates fixing the project from touched paths before choosing a topic.
- LLM consolidation: periodic model-driven merging and rewriting of stored memories, the role the taxonomy rounds and the near-duplicate decisions play here.

## v6: rules before the summary, write-based paths, split leaves (branch `feat/arbol-tnt`)

v6 keeps the v5 summaries and taxonomy and changes how cards reach them (`src/tnt_v6.py`; outputs in `data/arbol/v6/`).

1. **Test routing by rule, before the summary's `tipo`.** The first rule that applies decides, and `card_node.assign_source` records it:
   - (a) `rule:veto`: the session wrote inside a project folder or ran git. It is never a test.
   - (b) `rule:duplicate-group`: the card's duplicate group over first messages (the v4 rule) has at least `min_group_sessions` sessions; or `rule:probe`: the normalized first message equals a `probe_prompts` entry of `config/test_sessions.yaml`.
   - (c) `rule:empty`: the session has no user messages; or `rule:short`: its user messages hold fewer than `min_content_words` content words (the v4 threshold).
   - Only when no rule applies does the summary decide (`ficha:prueba` when its `tipo` is `prueba`).
2. **Project signals from writes** (`tnt_lib.path_signals`, `tnt_lib.bash_paths`).
   - A write fixes the project: a write-type tool's path, or a bash target of `>`, `>>`, `tee`, `sed -i`, or the destination of `mv`/`cp`, resolved against the session's working directory and its `cd` steps.
   - A read only gives the 27B a hint in the classification prompt; it fixes nothing.
   - Arguments of `du`, `df`, `ls`, `find` and `tree` count as neither.
   - Only cards whose fixed projects differ from v5, and cards leaving the test domain, are classified again; the rest keep their v5 leaf.
3. **Duplicates** are recomputed per leaf with the v5 rule; the 27B decisions of v5 are reused for the same pairs and only new near pairs are asked.
4. **Big leaves are split locally.** Every leaf with more than 8 canonical cards gets one TnT round from its own summaries: the 27B proposes 2 to 4 subtopics (Spanish-style slugs, none equal to a slug already in the path or the taxonomy), then classifies each canonical card of the leaf into one of them; merged cards follow their canonical card. New leaves are checked again, down to 4 levels. A split where every card lands in one subtopic is undone.
5. **The cheap classifier only routes levels 1 and 2** (`src/tnt_cheap.py`, `CheapClassifier.predict(card) -> (ruta_nivel2, confianza)`).
   - One logistic regression over the summary embeddings predicts the level-2 route; level 1 is its first segment.
   - The threshold is the lowest confidence at which level-2 accuracy over the accepted predictions reaches 90 % in 5-fold cross-validation, pooled over 5 fold seeds.
   - Below the threshold a card enters the `pendiente_consolidacion` state.
   - **The leaf is never chosen by the cheap classifier.** Below level 2, the leaf is decided by the consolidation with the 27B (phase 3), which also handles the pending cards.
