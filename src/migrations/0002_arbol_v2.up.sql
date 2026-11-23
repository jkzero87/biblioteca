-- 0002 arbol v2 (up): human and pending name sources, merged duplicate cards. docs/design-arbol.md.
-- SQLite cannot alter a CHECK, so nodes is rebuilt with the same columns and rows. Run with foreign_keys OFF.
CREATE TABLE nodes_v2 (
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
    embedding_model TEXT NOT NULL,
    embedding_model_revision TEXT NOT NULL,
    -- 'human': fixed by the owner (config/skeleton.yaml); 'rule': named by a rule (projects, general);
    -- 'model': named by the 27B and validated; 'pending': the 27B's names failed validation, waiting for the owner.
    name_source TEXT NOT NULL CHECK (name_source IN ('human', 'rule', 'model', 'pending')),
    centroid BLOB,
    CHECK ((parent_id IS NULL) = (depth = 0)),
    UNIQUE (parent_id, slug)
);
INSERT INTO nodes_v2 SELECT * FROM nodes;
DROP INDEX IF EXISTS nodes_parent;
DROP TABLE nodes;
ALTER TABLE nodes_v2 RENAME TO nodes;
CREATE INDEX nodes_parent ON nodes(parent_id);
-- A merged card is a duplicate (cosine above the configured threshold in the same node) of its canonical card.
-- Only the canonical card is in card_node; no session or card row is deleted.
CREATE TABLE card_merge (
    card_id TEXT PRIMARY KEY REFERENCES cards(id),
    canonical_id TEXT NOT NULL REFERENCES cards(id),
    node_id INTEGER NOT NULL REFERENCES nodes(id),
    cosine REAL NOT NULL,
    CHECK (card_id <> canonical_id)
);
CREATE INDEX card_merge_canonical ON card_merge(canonical_id);
-- One row per canonical card: its repetition count and the sessions it stands for (itself first).
CREATE VIEW card_group AS
SELECT cn.card_id AS canonical_id,
       cn.node_id AS node_id,
       1 + COUNT(m.card_id) AS repeats,
       json_group_array(m.card_id) FILTER (WHERE m.card_id IS NOT NULL) AS merged_sessions
FROM card_node cn LEFT JOIN card_merge m ON m.canonical_id = cn.card_id
GROUP BY cn.card_id, cn.node_id;
INSERT INTO schema_migrations VALUES ('0002_arbol_v2', strftime('%Y-%m-%dT%H:%M:%SZ', 'now'));
