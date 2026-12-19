# DocumentAgent y herramientas documentales

El agente se registra como `document`. Se crea de forma perezosa y utiliza el
mismo modelo configurable y protocolo `__rpa_failure__` que los otros agentes.
Importarlo o construir `DocumentExecutor` no inicia un modelo, no crea archivos
y no ejecuta programas externos.

Instalación Python: `pip install -e '.[document]'`. El OCR requiere Tesseract y
los idiomas solicitados instalados en el equipo; PDF requiere además `pdfinfo`
y `pdftoppm` de Poppler. `document_capabilities` informa de disponibilidad. No
se necesita un servicio OCR externo; el agente puede revisar imágenes mediante
el modelo visual configurado cuando la lectura local sea ambigua.

Herramientas:

| Nombre | Función |
|---|---|
| `document_capabilities` | Comprueba backends, directorio y límites. |
| `document_inspect` | Lee formato real, páginas, dimensiones, tamaño y SHA-256. |
| `document_ocr` | Reconoce páginas de imágenes/PDF y devuelve texto, palabras, cajas y puntuaciones OCR. |
| `document_read_ocr` | Pagina las palabras de una lectura ya realizada sin repetir el OCR. |
| `document_view` | Entrega una imagen real completa o recortada al modelo. |
| `document_extract_fields` | Aplica reglas regex declarativas a OCR observado, con evidencia por campo. |
| `document_validate_fields` | Valida campos obligatorios, cadenas, fechas e importes con reglas explícitas. |

Ejemplo directo, sin llamar a un LLM:

```python
import json
from toolset.document import DocumentExecutor

with DocumentExecutor() as executor:
    result = json.loads(executor.run("document_ocr", path="receipt.jpg"))
    if not result["ok"]:
        raise RuntimeError(result["error"])
    evidence = result["data"]
    extracted = json.loads(executor.run(
        "document_extract_fields", document_id=evidence["document_id"],
        fields=[{"name": "invoice_number", "pattern": r"Invoice\s*#(\d+)"}],
    ))
```

`document_id` referencia evidencia inmutable en este ejecutor: no acepta texto
OCR suministrado por el modelo. La evidencia incluye SHA-256 del archivo leído,
página, índices de palabras, región y puntuación. El cache tiene un límite y
los identificadores dejan de existir al cerrar el ejecutor. Para auditoría
durable, el workflow debe guardar el resultado y su hash con SystemAgent.

Las expresiones se evalúan con un límite de tiempo. Valores diferentes que
coincidan con una regla producen `valid=false`; coincidencias idénticas pueden
aportar varias evidencias del mismo dato. `occurrence` es un índice desde cero
y debe justificarse mediante el contexto observado. `region` usa píxeles de la
página renderizada y mantiene las líneas y los índices originales de palabras.
No hay nombres de empresa, facturas ni plantillas del reto codificados en estas
herramientas genéricas.

`document_validate_fields` no demuestra que se eligió el campo de negocio
correcto: su validación es sintáctica y de restricciones. Las fechas exigen año
de cuatro dígitos, mes y día; varios formatos con resultados diferentes son
ambiguos. Los números utilizan separadores explícitos y `Decimal`; no se redondea
silenciosamente para ajustar una escala. Los identificadores conservan ceros.

Los límites cubren bytes de entrada, píxeles, páginas, palabras, cache, salida,
patrones y ejecución de backends. Se rechazan fuentes no regulares, páginas o
regiones inexistentes y archivos cifrados. Las imágenes se decodifican desde una
copia de bytes, y los procesos nativos trabajan sobre archivos temporales privados.
Las palabras adicionales a la vista previa se obtienen con `document_read_ocr`.
El resultado de `.run("document_view", ...)` contiene solo metadatos; invocar
su herramienta LangChain entrega también los bloques de imagen reales.

Pruebas offline: `python -m pytest tests/test_document_tools.py tests/test_document_agent.py`.
