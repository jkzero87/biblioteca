-- 0001 arbol (down): remove the tree tables; cards and the FTS indexes are untouched.
DROP TABLE IF EXISTS card_embedding;
DROP INDEX IF EXISTS card_node_node;
DROP TABLE IF EXISTS card_node;
DROP INDEX IF EXISTS nodes_parent;
DROP TABLE IF EXISTS nodes;
DELETE FROM schema_migrations WHERE id = '0001_arbol';
