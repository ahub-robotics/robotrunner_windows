# ExcelAgent

Agente LangChain y catálogo de **57 herramientas** para editar Excel desde Python,
sin instalar Microsoft Excel. Los libros permanecen en memoria hasta llamar a
`excel_save_workbook`.

## Instalación y ejecución

Desde la raíz del proyecto, con Python 3.12 o posterior:

```bash
python -m pip install -e '.[dev]'
python -m agents.ExcelAgent
```

La ejecución del agente requiere `OPENROUTER_API_KEY` en el entorno o en `.env`.
Utiliza por defecto el mismo modelo que BrowserAgent, `openai/gpt-6-luna`, con
temperatura 0.8.

El script sigue la estructura de `BrowserAgent.py`: modelo `chat`, `executor`,
`tools`, `agent`, `agent_logger`, `config` y ejecución con `try/finally`.
Edita en `agents/ExcelAgent.py` la variable `prompt` para cambiar la tarea y
`systemPrompt` para cambiar las instrucciones del agente. El modelo y sus
opciones se configuran en `ChatOpenRouter`; la carpeta de trabajo y las
categorías se configuran en `ExcelExecutor`.

El script fija `base_dir` en la raíz del proyecto (`RPA_AGENT`), calculada desde
su ubicación, aunque se lance desde `agents` u otra carpeta. La carpeta de
destino debe existir. Las rutas relativas se resuelven desde `base_dir`; también
se admiten rutas absolutas y `~/` para el directorio personal del usuario que ejecuta
el proceso. `excel_resolve_path` permite consultar la ruta absoluta, su existencia,
el tipo de archivo/directorio y si el directorio padre existe, sin crear nada.
También devuelve `base_dir`, `home_dir` y `platform` para evitar rutas inventadas.
Por ejemplo, en macOS se puede verificar `~/Desktop/informe.xlsx` antes de guardar
en el Escritorio; `Desktop/informe.xlsx` sería relativo al proyecto. El resultado
no garantiza permisos de escritura: hay que comprobar también el guardado.
Los nombres de grupos distinguen
mayúsculas y minúsculas. El orden de las tools sigue el catálogo. Omitir grupos
expone todo el catálogo; `groups=[]` produce una lista vacía.

Importar el módulo no crea libros, inicializa logs ni ejecuta el modelo.

## Uso desde Python

Las tools no necesitan credenciales ni un modelo para ejecutarse directamente:

```python
import json
from toolset.excel import ExcelExecutor

executor = ExcelExecutor(base_dir=".")

def call(name, **arguments):
    result = json.loads(executor.run(name, **arguments))
    if not result["ok"]:
        raise RuntimeError(result["error"])
    return result["data"]

book_id = call("excel_create_workbook", sheet_name="Ventas")["workbook_id"]
context = {"workbook_id": book_id, "sheet": "Ventas"}
call("excel_write_range", **context, start_cell="A1",
     values=[["Cantidad", "Precio", "Total"], [2, 12.5, None]])
call("excel_write_formula", **context, cell="C2", formula="=A2*B2")
call("excel_format_range", **context, range="A1:C1", font={"bold": True})
call("excel_save_workbook", workbook_id=book_id, path="ventas.xlsx")
executor.close()
```

Para LangChain, cada tool también tiene `.invoke({...})` y `.ainvoke({...})`:

```python
tools = {tool.name: tool for tool in executor.tools}
print(tools["excel_list_workbooks"].invoke({}))
print(tools["excel_write_range"].args_schema.model_json_schema())
```

Para integrar las tools en otro agente y conservar la sesión entre tareas:

```python
from dotenv import load_dotenv
from langchain.agents import create_agent
from langchain_openrouter import ChatOpenRouter

from agents.ExcelAgent import systemPrompt
from toolset.excel import ExcelExecutor

load_dotenv()
chat = ChatOpenRouter(model="openai/gpt-6-luna", temperature=0.8)
executor = ExcelExecutor(base_dir=".")
agent = create_agent(model=chat, tools=executor.tools, system_prompt=systemPrompt)
result = agent.invoke({"messages": [{"role": "user", "content":
    "Abre ventas.xlsx, lee la hoja Ventas y dime qué fórmulas tiene."}]})
print(result["messages"][-1].content)
executor.close()  # rechaza el cierre si quedan cambios sin guardar
```

El script reutiliza `AgentLogger` y el seguimiento de costes del proyecto,
e imprime el resumen de ejecución en el bloque `finally`.
Cada guardado correcto registra `FILE SAVED` con la ruta absoluta devuelta por
la herramienta. Al terminar, el script imprime también esas rutas verificadas
en líneas `Archivo guardado (ruta real)`, independientes de la respuesta del modelo.

## Catálogo

Todas las operaciones sobre un libro abierto utilizan `workbook_id`; las de hoja
incluyen su nombre exacto en `sheet`. Los índices de filas y columnas empiezan en
1; las posiciones de hojas, índices de objetos y offsets de paginación empiezan en 0.
Las referencias usan A1 y rangos finitos como `A1:D20`.

| Grupo | Tools (prefijo `excel_`) |
| --- | --- |
| Workbooks | `resolve_path`, `create_workbook`, `open_workbook`, `list_workbooks`, `workbook_info`, `save_workbook`, `close_workbook` |
| Worksheets | `list_sheets`, `sheet_info`, `create_sheet`, `copy_sheet`, `rename_sheet`, `reorder_sheet`, `delete_sheet`, `activate_sheet`, `set_sheet_visibility` |
| Cells | `read_cell`, `read_range`, `write_cell`, `write_range`, `append_rows`, `clear_range`, `copy_range`, `find`, `replace` |
| Structure | `insert_rows`, `delete_rows`, `insert_columns`, `delete_columns`, `set_row_dimensions`, `set_column_dimensions`, `merge_cells`, `unmerge_cells`, `freeze_panes` |
| Formulas | `read_formulas`, `write_formula`, `fill_formula` |
| Formatting | `format_range`, `add_conditional_format`, `list_conditional_formats`, `clear_conditional_formats` |
| Tables | `create_table`, `list_tables`, `delete_table`, `create_named_range`, `list_named_ranges`, `delete_named_range`, `set_autofilter`, `clear_autofilter`, `add_validation`, `list_validations`, `delete_validation` |
| Charts | `create_chart`, `list_charts`, `delete_chart` |
| CSV | `import_csv`, `export_csv` |

Las descripciones y esquemas Pydantic de cada tool son la referencia exacta de
parámetros, valores permitidos y defaults. Puedes consultarlos como en el ejemplo
anterior. `get_toolsets(executor, groups)` agrupa las tools y
`get_toolset(executor, groups)` devuelve la lista plana sin duplicados.

## Datos, paginación y persistencia

- Valores: texto, números finitos, booleanos, `null` y fechas explícitas como
  `{"type":"date","value":"2026-11-12"}` o
  `{"type":"datetime","value":"2026-11-12T10:30:00"}`. No se admiten zonas
  horarias. Las fechas leídas se serializan en ISO 8601.
- Los strings permanecen como texto, incluso si empiezan por `=`. Para fórmulas,
  utiliza las tools de Formulas. Los CSV se importan como texto para conservar
  identificadores y ceros iniciales.
- `write_range` recibe `start_cell` y una matriz rectangular `values`.
  `read_range` devuelve registros `cell`, `value`, `data_type`, `total_cells` y
  `next_offset`. En `find` y `read_formulas`, el offset cuenta celdas examinadas,
  no coincidencias. Continúa hasta `next_offset=null`, aunque una página esté vacía.
- `ExcelExecutor(max_cells=10000)` limita las páginas y operaciones que recorren
  celdas. Divide rangos grandes o configura el límite explícitamente. Las
  operaciones estructurales también limitan la región que openpyxl debe mover.
- Los resultados son strings JSON con `ok` y `data`, o `ok=false` y
  `error: {type, message}`. Una operación fallida puede dejar el libro marcado
  como modificado: inspecciónalo antes de reintentar o descartarlo.
- Guardar con otra ruta implementa Guardar como. Cualquier archivo existente
  requiere `overwrite=True`, incluso al guardar sobre el original. El archivo
  anterior se sustituye únicamente después de escribir por completo el temporal.
- Cerrar requiere guardar o `discard_changes=True`. Las llamadas sobre un
  executor se serializan mediante un lock; cada executor mantiene su propio estado.
  No hay coordinación de escrituras entre procesos ni persistencia de sesiones
  entre reinicios.

## Capacidades y límites

- Soporte de `.xlsx` y edición de `.xlsm` preservando su archivo VBA. Un libro
  nuevo se guarda como `.xlsx`; uno abierto como `.xlsm` mantiene esa extensión.
  No se ejecutan ni editan macros, ni se controla la aplicación Excel.
- `open_workbook(mode="read_only", data_only=True)` consulta valores cacheados.
  Pueden estar ausentes o desactualizados y ese libro no admite edición ni guardado.
  El modo de solo lectura no carga toda la información de gráficos y formatos.
- Las fórmulas usan funciones en inglés y comas. Se escriben y pueden trasladar
  referencias relativas, pero **no se calculan en Python**. [Fórmulas en openpyxl](https://openpyxl.readthedocs.io/en/stable/simple_formulae.html).
  Tras una modificación se solicita cálculo automático completo al abrir el libro;
  el resultado depende de la aplicación que lo abra.
- Inserciones, eliminaciones y renombrados no reparan automáticamente referencias
  dependientes. Las tools describen estas limitaciones en sus resultados. Deben
  separarse previamente las celdas combinadas afectadas por cambios estructurales.
  [Edición de hojas](https://openpyxl.readthedocs.io/en/stable/editing_worksheets.html).
- Se pueden configurar autofiltros, pero openpyxl no ejecuta el filtrado ni ordena
  los datos. La validación de datos se aplica al editar en Excel, no a las escrituras
  directas de Python.
- Los gráficos admitidos son barras, líneas y sectores, con series por columnas.
  Se listan por índice; vuelve a listarlos después de eliminar uno.
- Las copias de hojas son dentro del mismo libro y no copian todos sus objetos.
  Algunos elementos avanzados de libros existentes, como ciertas formas, pueden
  perderse al guardar con openpyxl. No se garantiza conservación completa de
  firmas, slicers u objetos no soportados. [Lectura y conservación de archivos](https://openpyxl.readthedocs.io/en/stable/tutorial.html).
- Quedan fuera `.xls`, `.xlsb`, creación de tablas dinámicas y análisis con pandas.

## Organización y extensión

El registro Excel vive en `catalog.py`. Cada módulo de `tools/` declara sus
argumentos e implementa funciones Python con el decorador
`@register(grupo, nombre, Args, mutates=True)`. Las funciones reciben el executor
y argumentos validados; el executor envuelve el resultado en JSON y controla
lectura, bloqueo y cambios pendientes. La categoría se importa en `tools/__init__.py`.

`toolset/toolUtils.py` reúne el análisis de argumentos, creación de esquemas,
construcción por grupos, deduplicación y renderizado CLI reutilizados por browser
y Excel. Los catálogos y la ejecución de cada dominio siguen separados.

Pruebas: `python -m pytest -q`. No requieren credenciales ni conexiones externas.
