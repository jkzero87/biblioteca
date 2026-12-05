-- 0003 arbol v5 (down): drop the summaries and the provenance columns (SQLite >= 3.35 DROP COLUMN).
DROP TABLE IF EXISTS session_summary;
ALTER TABLE card_node DROP COLUMN assign_source;
ALTER TABLE card_merge DROP COLUMN merge_source;
DELETE FROM schema_migrations WHERE id = '0003_arbol_v5';
