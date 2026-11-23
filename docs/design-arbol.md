# Design: the topic tree (árbol)

Status: approved by the owner on 2026-11-23. Phase 1 is implemented on branch `feat/arbol`; phases 2-4 are not.

## Why

The library's cards are found only by exact words (two-level FTS5). The model does not search on its own, and word-level cues fire on common words that the index stores as parts of paths and commands (dry run of 2026-11-23: 0.73 cues per user message at the highest useful IDF threshold). A tree of topics, from general to specific, gives the model a small map it can read at session start and walk with ordinary file tools. It also gives cues a path ("you have notes under `proyectos/jira-rag/api`") instead of a single rare word.

## Data model

`data/library.db` stays the source of truth. Two tables are added by a reversible migration (`src/migrations/0001_arbol.up.sql` / `.down.sql`):

- `nodes(id, parent_id, slug, title, description, aliases, key_identifiers, depth, created_at, updated_at)`
  - The root has `parent_id NULL` and `depth 0`; level-1 domains have depth 1.
  - Added for the owner's 2026-11-23 instruction: `embedding_model` and `embedding_model_revision` name the model whose vectors placed the cards. A model change must trigger a recomputation.
  - Added for `docs/decisions.md` ("Mechanical first, model later": model output is always tagged `model`): `name_source` (`model` for titles and descriptions written by the 27B, `rule` for the root and for nodes named after a project directory), and `centroid`, the node's mean unit vector (float32 bytes), which insertion (phase 3) compares against.
- `card_node(card_id, node_id)`: each existing card is a leaf and belongs to exactly one node. Cards attach only to nodes without child nodes.
- `card_embedding(card_id, model, revision, vector)`: each card's unit vector, so a re-cluster or an insertion does not re-embed every card.

## Phase 1 — initial tree from the existing cards (implemented)

1. **Embeddings.** Model: `intfloat/multilingual-e5-small` on CPU, downloaded to `~/.cache/huggingface`. Input text: `"passage: " + first_message + identifiers`, where the identifiers are the project basename, file basenames and commit hashes. Vectors are L2-normalized; similarity is cosine. A card has no separate title or summary field: `first_message` (up to 300 characters, written by the user) stands for both. Queries in phase 4 use the `"query: "` prefix.
2. **Clustering.** Ward agglomerative clustering on the card vectors after removing their mean and renormalizing. e5 vectors share a large common direction; without centering, and with average linkage, one domain took 178 of 191 cards. The tried variants are in the phase 1 report.
   - Level 1: between 4 and 7 domains, clustered over all cards. k is chosen by the cosine silhouette score.
   - Projects whose name matches a first-level directory of `/home/jkzero` (taken from `ls`) become their own level-2 node. Each sits under the domain that holds most of its cards, and all of its cards move with it.
   - A domain's other cards are grouped into topic nodes, keeping the domain at 8 children or fewer.
   - A node with more than 8 cards is split into 2 to 8 child topics, again by silhouette. Nothing goes deeper than level 4. A level-4 node keeps all its cards.
   - Stored centroids are in the raw e5 space of `card_embedding`, so phase 3 compares like with like. Centering is only a clustering aid.
3. **Names.** The 27B on :8092, with thinking off (`reasoning_effort: none`), names one node per request, bottom-up. It gets the node's cards (leaves) or its children's titles (internal nodes) and returns a short Spanish slug, a title and a one-line description. Siblings never share a slug.
4. **Storage.** Back up `library.db` with a date, apply the migration, and write all nodes, `card_node` and `card_embedding` in one transaction.
5. **Report.** The full tree, plus the 15 cards with the lowest similarity to their node's centroid.

## Phase 2 — export as folders (not implemented)

`~/biblioteca/arbol/<slug>/<slug>/...`: `_tema.md` per node, one `.md` per card, and `INDICE.md` with levels 1 and 2. At session start `INDICE.md` goes into the context; the model navigates with `ls`, `cat` and `grep`.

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

## Open points for the owner

See the Phase 1 report (`~/dsh-compare/arbol-propuesta-20261123.md`). Among them:
- `src/build_index.py` rebuilds `library.db` from scratch and would drop the tree tables.
- The tree code needs numpy, scikit-learn and sentence-transformers. Phase 1 ran them from `~/jira-rag/.venv`.
