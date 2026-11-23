# NEXT — arbol v6 (rama feat/arbol-tnt)

## Estado

- Árbol v6 guardado en `library.db` (commit `3ef21f4`).
- Respaldo previo: `data/library.db.bak-pre-arbol-v6-20261123-1731`.
- Trabajo CERRADO: se valida en uso real.

## Decisiones de Juan

- "Sesión vacía" = solo sesiones sin ningún mensaje de usuario.
- `rule:short` (menos de 5 palabras de contenido) es una regla aparte y se queda.
- Las repeticiones de "presidente de Colombia" en pruebas están bien: eran pruebas de la búsqueda.

## Pendientes

- Contar `rm`, `rmdir`, `unlink` y `git rm` como escritura.
- Límite de 4 niveles (`escaneo-y-clasificacion` quedó con 11 tarjetas).
- Clasificador barato con 41,7 % en `pendiente_consolidacion` y 88,7–92,0 % por semilla.
- `~/dsh-compare/arbol-gold-20261123.csv` sin etiquetas gold.
