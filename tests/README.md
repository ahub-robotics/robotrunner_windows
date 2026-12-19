# RPA Agent: herramientas y escenarios de prueba

El proyecto combina agentes Browser, Excel, System y Document con herramientas
reutilizables y `WorkflowExecutor`. Los agentes con LLM se registran en `main.py`;
los escenarios deterministas pueden llamar directamente a las mismas herramientas.

- [Sistema](../toolset/system/README.md): catálogo de 256 herramientas en 38 grupos,
  sujeto a los backends disponibles en el equipo.
- [DocumentAgent y OCR local](../toolset/document/README.md): siete herramientas
  para inspección, OCR, evidencia, extracción y validación documental.
- [Navegador](../toolset/browser/README.md): automatización y extracción estructurada.
- [Excel](../toolset/excel/README.md): lectura y escritura de libros.
- [Ejecución de planes](../orchestration/executor/README.md): progreso y persistencia.

## Reto OCR

Instala las dependencias Python con `pip install -e '.[document]'` y prepara
Chrome, `agent-browser` y Tesseract con inglés. Poppler añade soporte PDF.
La [guía del escenario](../docs/rpa-challenge-ocr.md) explica instalación, flags,
contrato CSV, evidencias y limitaciones.

Desde la raíz del proyecto:

```bash
.venv/bin/python tests/rpa_challenge_ocr.py --output-dir runs/ocr-mi-ejecucion --timezone UTC
```

El comando abre una sesión aislada, procesa las facturas y sube el CSV al sitio
tras validarlo. Exige un directorio nuevo o vacío y genera `report.json`, registros
del workflow, archivos descargados, CSV y captura final si está disponible.
Este escenario usa herramientas reales con un plan explícito y no requiere LLM.

## Pruebas locales

```bash
.venv/bin/python -m pip install -e '.[document,dev]'
.venv/bin/python -m pytest
```

El escenario remoto anterior no se ejecuta como parte de la recogida normal
de pytest. Las pruebas que dependan de programas externos pueden omitirse si
no están instalados; revisa el resumen de `skip` para conocer la cobertura real.
