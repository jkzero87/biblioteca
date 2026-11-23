-- 0002 arbol v2 (down): drop card_merge and card_group; restore the 0001 nodes CHECK.
-- Lossy by necessity: the 0001 CHECK has no 'human' or 'pending', so they become 'rule' and 'model'.
-- Merged cards lose their node: re-run the tree build after a down.
DROP VIEW IF EXISTS card_group;
DROP INDEX IF EXISTS card_merge_canonical;
DROP TABLE IF EXISTS card_merge;
CREATE TABLE nodes_v1 (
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
    name_source TEXT NOT NULL CHECK (name_source IN ('model', 'rule')),
    centroid BLOB,
    CHECK ((parent_id IS NULL) = (depth = 0)),
    UNIQUE (parent_id, slug)
);
INSERT INTO nodes_v1 SELECT id, parent_id, slug, title, description, aliases, key_identifiers, depth, created_at,
    updated_at, embedding_model, embedding_model_revision,
    CASE name_source WHEN 'human' THEN 'rule' WHEN 'pending' THEN 'model' ELSE name_source END, centroid
FROM nodes;
DROP INDEX IF EXISTS nodes_parent;
DROP TABLE nodes;
ALTER TABLE nodes_v1 RENAME TO nodes;
CREATE INDEX nodes_parent ON nodes(parent_id);
DELETE FROM schema_migrations WHERE id = '0002_arbol_v2';
