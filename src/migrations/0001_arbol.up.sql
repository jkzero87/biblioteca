-- 0001 arbol (up): topic tree over the existing cards. docs/design-arbol.md.
-- Cards are the leaves: card_node attaches each card to exactly one node without children.
CREATE TABLE nodes (
    id INTEGER PRIMARY KEY,
    parent_id INTEGER REFERENCES nodes(id),
    slug TEXT NOT NULL,
    title TEXT NOT NULL,
    description TEXT NOT NULL,
    aliases TEXT NOT NULL DEFAULT '[]',
    key_identifiers TEXT NOT NULL DEFAULT '[]',
    depth INTEGER NOT NULL,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    -- Model whose vectors placed the cards; a different model means the tree must be recomputed.
    embedding_model TEXT NOT NULL,
    embedding_model_revision TEXT NOT NULL,
    -- 'model' when the 27B wrote title/description, 'rule' when a rule did (docs/decisions.md: model output is tagged).
    name_source TEXT NOT NULL CHECK (name_source IN ('model', 'rule')),
    -- Mean unit vector of the node's cards, float32 little-endian bytes.
    centroid BLOB,
    CHECK ((parent_id IS NULL) = (depth = 0)),
    UNIQUE (parent_id, slug)
);
CREATE INDEX nodes_parent ON nodes(parent_id);
CREATE TABLE card_node (
    card_id TEXT PRIMARY KEY REFERENCES cards(id),
    node_id INTEGER NOT NULL REFERENCES nodes(id)
);
CREATE INDEX card_node_node ON card_node(node_id);
CREATE TABLE card_embedding (
    card_id TEXT PRIMARY KEY REFERENCES cards(id),
    model TEXT NOT NULL,
    revision TEXT NOT NULL,
    vector BLOB NOT NULL
);
CREATE TABLE IF NOT EXISTS schema_migrations (id TEXT PRIMARY KEY, applied_at TEXT NOT NULL);
INSERT INTO schema_migrations VALUES ('0001_arbol', strftime('%Y-%m-%dT%H:%M:%SZ', 'now'));
