# Diagnóstico: por qué dejó de actualizarse el árbol — 2026-12-10

Investigación de solo lectura: no se cambió código, config ni `data/library.db`.
Las reproducciones corrieron contra copias en `scratch/arbol-diag/`.

## Causa

`arbol_update` exige que **toda** tarjeta de la base tenga vector antes de
enlazar ninguna (`src/arbol_update.py:345-348`). Como cada arranque del
servidor solo incrusta hasta 20 tarjetas pendientes (`--limit 20`,
`src/library_server.py:65,1103-1104`), en cuanto las pendientes superan 20
(el 2026-12-07) el chequeo siempre encuentra tarjetas sin vector y el
subproceso termina con `SystemExit` rc=1: el árbol nunca volvió a
actualizarse después del 2026-12-05.

## Evidencia (en orden de importancia)

### 1. Reproducción del fallo contra una copia (decisiva)

`cp data/library.db scratch/arbol-diag/library.db` + copia de `data/arbol/`,
y luego el mismo interprete y comando que usa el servidor
(`.venv/bin/python src/arbol_update.py --db <copia> --dir <copia/arbol>
--config config --limit 20`):

```
AVISO: 152 tarjetas pendientes; límite 20 - se enlazarán 20, se recomienda una reconstrucción completa
20 cards sin enlazar; se actualizarán una por una
132 cards sin vector: ['session-a3c2a106-…', 'session-e346b0b8-…', …]   (stderr)
rc=1, 12.7 s
```

(`scratch/arbol-diag/run1.out`, `run1.err`). 132 = 152 pendientes − 20
incrustadas. La copia quedó intacta (384 `card_node`, 460 `card_embedding`):
el fallo ocurre antes de escribir y antes de cualquier llamada al LLM.
Punto exacto: `src/arbol_update.py:348`
(`raise SystemExit("%d cards sin vector: %s")`).

### 2. El árbol no se tocó desde 2026-12-05

| Dato | Valor | Comando |
|---|---|---|
| `MAX(nodes.updated_at)` | 2026-12-05T02:16:48Z | sqlite3 solo lectura |
| mtime `data/arbol/tree_v6.json` | 2026-12-05 11:39:21 -05 | `stat` |
| mtime `data/arbol/embeddings.npz` | 2026-12-05 11:39:21 -05 | `stat` |
| `card_node` | 384 (sin cambio) | sqlite3 |
| `card_embedding` | 460 = 384 enlazadas + 76 fusionadas; 0 filas de las 152 sin enlazar | sqlite3 |

### 3. El servidor sí intentó actualizarse hoy

`data/server_status.json`: arranque escribible a 2026-12-10T17:37:16-05:00
(pid 398106, ya muerto; `git_head 166acf8`). Ese archivo solo se escribe
cuando `not READONLY` (`src/library_server.py:1260-1265`), y justo después
se llama `start_arbol_update()` (`:1269`). No existe hoy
`data/arbol_update.lock`, así que ese intento terminó (no está corriendo);
como no hay enlaces nuevos, terminó en fallo. El texto del error de ese
arranque **no es recuperable**: `log()` va a stderr (`src/library_server.py:207-208`)
y no se encontró copia en los logs de DSH (`~/.dsh/sessions/`,
`~/.config/@deepseek-ai/dsh-desktop/logs/`, sin líneas `[biblioteca]`).
La reproducción del punto 1 es la prueba del modo de fallo actual.

### 4. Condición que gatilla el bloqueo

- Pendientes = tarjetas sin `card_node` **ni** `card_merge`
  (`src/arbol_update.py:316-319`): **152**, no 228. Los 228 del documento
  `diagnostico-20261210b.md` incluyen las 76 tarjetas fusionadas
  (`card_merge`), que el script excluye a propósito (152 + 76 = 228).
- Todas las 152 tienen `start` ≥ 2026-12-05T16:39:38, o sea son **posteriores**
  a la última actualización del árbol (2026-12-05T02:16:48Z); no hay tarjetas
  viejas sin enlazar. Por día: 12-05: 23, 12-06: 1, 12-07: 47, 12-08: 5,
  12-09: 14, 12-10: 62. Por proyecto: local-llm-lab 91, es-audit 21,
  orphan 16, dsh-scratch 16, hdd-indice 3, deepseek-harness 3, jira-rag 1,
  biblioteca 1.
- El límite de 20 por arranque (`ARBOL_UPDATE_MAX_CARDS`,
  `src/library_server.py:65`) significa que con >20 pendientes solo se
  incrustan 20 y el chequeo de `:345-348` siempre falla. Con ≤20 pendientes
  el chequeo pasa (la corrida manual del 2026-12-04 en
  `scratch/arbol_update_run1.log` enlazó 5 tarjetas con éxito).
- Pendientes superaron 20 el 2026-12-07 (1+47=48 acumulado desde el 05).

### 5. ¿Llama al servidor de modelo (:8094)?

**Sí, por diseño**: `tnt_lib.py:23` (`URL = http://127.0.0.1:8094`,
override `ARBOL_LLM_URL`), usado por `summarize_card`/`classify_card`
(`src/arbol_update.py:127-168`); la corrida exitosa del 12-04 reporta
10 peticiones LLM. En la reproducción de hoy **no llegó a llamarlo**:
murió en el chequeo de vectores antes del ciclo por tarjeta (12.7 s,
sin líneas LLM). Basalt (:8094) está operativo ahora (`/health` ok).

### 6. pytest del sistema (`pytest src/test_arbol.py -v`)

Ojo: el archivo es `src/test_arbol.py` (no existe `tests/`), y con el pytest
del sistema (anaconda, 9.0.3) el resultado fue **9 failed, 42 passed**, no 2
(`scratch/arbol-diag/pytest_arbol.log`). Los 7 fallos extra (6 `EntityRuleTest`
+ `test_classifier_failure_falls_back_to_the_nearest_leaf_with_review`) son
`ModuleNotFoundError: No module named 'rapidfuzz'` (`src/arbol_rules.py:112`):
el interprete del sistema no tiene rapidfuzz; el `.venv` sí lo tiene.
Fallo de entorno, no causa del árbol.

Los 2 fallos nombrados en la tarea:

1. `ArbolUpdateTest::test_unlinked_cards_join_existing_leaves_and_second_run_is_a_no_op`
   — aserción en `src/test_arbol.py:601` (`assertEqual(self.run_update(...), 0)`);
   esperado 0, obtenido: `run()` aborta con `ModuleNotFoundError: rapidfuzz`
   vía `group_sizes` → `duplicate_verdict` → `fuzzy_jaccard`
   (`src/arbol_update.py:349` → `src/arbol_rules.py:112`). El test corre contra
   el db real (154 pendientes tras des-enlazar 2) con `embed_cards` stubbeado.
   **No es la misma causa** del bloqueo: falla antes de llegar a la aserción
   de no-op, por la dependencia faltante del pytest del sistema. La causa del
   bloqueo real (punto 1) es el `SystemExit` de `:348`, que este test no
   alcanza a evaluar.
2. `StoredTreeTest::test_built_tree_stores_cleanly_on_a_copy`
   — aserción en `src/test_arbol.py:649` (`assertEqual(arbol_store.integrity(con), [])`);
   esperado `[]`, obtenido 152 problemas, el primero
   `'card session-03ace565-ada3-4691-9dd6-f1de21c048fd is in 0 nodes'`.
   **Es la misma causa**: las 152 tarjetas sin enlazar (que el árbol nunca
   enlazó desde el 12-05) son exactamente los problemas de integridad.

## Preguntas abiertas

- En qué arranque exacto entre 2026-12-07 y 2026-12-10 empezó a fallar el
  auto-update, y cuántos arranques escribibles hubo en ese rango: el
  stderr de los servidores MCP no se persiste en ningún archivo localizado,
  así que no hay registro histórico de los intentos fallidos.
- El mtime de los artefactos (2026-12-05 11:39 -05) es posterior al máximo
  `nodes.updated_at` (2026-12-05T02:16:48Z = 2026-12-04 21:16 -05): qué
  escribió los artefactos a esa hora (¿reconstrucción manual, ¿sync parcial?)
  no quedó determinado.
- Si se quitara o ampliara el límite, ¿el chequeo de `:345-348` pasaría con
  pendientes ≤ 20 en la base actual? (La corrida del 12-04 sugiere que sí,
  pero con 152 pendientes harían falta ~8 arranques exitosos sucesivos para
  agotarlas, cada uno con cap de 20 — y cada arranque solo incrusta las 20
  más viejas, que es justo lo que el chequeo vuelve imposible.)
- Las 7 tarjetas de sesión con solo cabecera sin indexar (documento
  `diagnostico-20261210b.md`) siguen sin explicarse; no relacionada con este
  fallo.
