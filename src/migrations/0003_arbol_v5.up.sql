-- 0003 arbol v5 (up): per-session summaries and the provenance of assignments and merges. docs/design-arbol.md (v5).
CREATE TABLE session_summary (
    card_id TEXT PRIMARY KEY REFERENCES cards(id),
    tema TEXT NOT NULL,
    proyecto TEXT NOT NULL,
    que_se_hizo TEXT NOT NULL,
    entidades TEXT NOT NULL,            -- JSON list
    tipo TEXT NOT NULL CHECK (tipo IN ('trabajo', 'consulta', 'prueba')),
    confianza REAL NOT NULL CHECK (confianza BETWEEN 0 AND 1),
    signals TEXT NOT NULL,              -- JSON: project paths touched, writes in a project, git, duplicate group size
    source TEXT NOT NULL CHECK (source IN ('llm', 'rule')),  -- 'rule': session without user messages
    model TEXT,                         -- model that wrote the summary (NULL for 'rule')
    created_at TEXT NOT NULL
);
-- How a card got its node: 'rule' (test/empty), 'llm' (27B over all leaves), 'paths+llm' (27B inside the project
-- its touched paths fixed), 'paths' (the touched project had a single leaf). NULL for rows written before v5.
ALTER TABLE card_node ADD COLUMN assign_source TEXT;
-- How a duplicate was decided: 'rule' (all three conditions) or 'llm' (near miss decided by the 27B).
ALTER TABLE card_merge ADD COLUMN merge_source TEXT;
INSERT INTO schema_migrations VALUES ('0003_arbol_v5', strftime('%Y-%m-%dT%H:%M:%SZ', 'now'));
