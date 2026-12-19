# Tablas, SQL y documentos en el paso `transform`

El agente `transform` (sin modelo) admite, además de las herramientas `system_*` y `op: collect`,
estas operaciones. Todas se validan al planificar (claves, valores enumerados, SQL de solo lectura,
URLs sin credenciales) y se ejecutan siempre igual.

| op | Qué hace | Código |
|---|---|---|
| `read_table` / `write_table` | CSV, XLSX, JSON, JSONL (escritura atómica, sin sobrescribir salvo `overwrite`) | `toolset/data/tables.py` |
| `select`, `rename`, `filter`, `sort`, `limit` | Columnas y filas | idem |
| `join` (`inner/left/right/outer/anti/semi/cross`) | Une tablas; `7` y `"7"` son la misma clave (`match_text`); `cross` combina todas las filas sin claves | idem |
| `date_series` | Periodos `[start, end)` cada `step_days` (semanas desde el próximo lunes durante un año, noches de cada semana de una tabla) | idem |
| `group`, `pivot`, `unpivot`, `dedupe`, `concat` | Agregados y forma | idem |
| `normalize_columns`, `cast`, `compute`, `fill_nulls`, `summary` | Encabezados, tipos con formatos explícitos, columnas derivadas (también `add_days`, `date_format` y `url_params`) | idem |
| `sql_query`, `sql_execute` | SQL con parámetros; escritura solo con `allow_write: true` | `toolset/database/client.py` |
| `render_document` | Word/PDF/HTML desde plantilla (.docx/.html Jinja) o bloques | `toolset/reports/render.py` |

Una tabla entre operaciones es `{"columns", "records", "rows", "count"}`; cualquier op de tabla
acepta en `from` una lista de registros, un objeto con `records` o `{"$op": "anterior"}`.
`"output": ["a", "b"]` (a nivel de `operations`) limita la salida del paso a esas operaciones.

## Bases de datos

- Conexión por referencia: `secret:env/DB_VENTAS_URL` (la URL en `.env`; solo variables `DB_*`,
  `*_DB_URL` o `*_DATABASE_URL`), un nombre de `configurable.database.connections`, o
  `sqlite:///ruta.db`. Una URL con usuario/contraseña escrita en el plan se rechaza.
- Drivers: SQLite incluido; PostgreSQL `pip install 'psycopg[binary]'` (URL `postgresql+psycopg://`);
  MySQL/MariaDB `pip install pymysql` (`mysql+pymysql://`); SQL Server `pip install pyodbc` + ODBC
  Driver 18 (`mssql+pyodbc://...?driver=ODBC+Driver+18+for+SQL+Server`).
- `sql_query`: una sola SELECT/WITH, en transacción de solo lectura (SQLite abierto en modo `ro`).
- `sql_execute`: INSERT/UPDATE/DELETE/MERGE en transacción; `expect_rows` deshace si no coincide.
  Si el paso falla después de una escritura confirmada, el fallo lleva `external_effect=true` y el
  motor no lo repite.
- Agente `database` (con modelo): explora el esquema (`db_list_tables`, `db_describe_table`) y
  redacta la consulta; `db_query` con `save_to` guarda el resultado completo en un archivo.

## Documentos

- Plantilla `.docx` con marcas Jinja (`{{ cliente }}`, filas de tabla con `{%tr for f in filas %}`)
  → `.docx`; a `.pdf` con LibreOffice si está instalado, o con Word (`configurable.reports.docx_pdf_converter = "word"`).
- Plantilla `.html` → `.html` o `.pdf` (xhtml2pdf, sin programas externos).
- Sin plantilla: `content` = bloques `heading`, `paragraph`, `table` (`table`, `columns`, `headers`,
  `number_format`), `list`, `key_values`, `page_break` → `.docx`, `.pdf` o `.html`.
- Variables estrictas: una marca sin dato falla con su nombre. Filtros: `num(2)` → `1.234,50`,
  `fecha('%d/%m/%Y')`. Plantillas de ejemplo en `tests/fixtures/data/`.

Pruebas: `tests/test_transform_tables.py`; casos del plan `P1` (conciliación pandas+SQL), `Q1`
(agente database), `W1` (Word y PDF desde plantilla) en `tests/run_plan_case.py`.
