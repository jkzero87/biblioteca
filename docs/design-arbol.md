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
