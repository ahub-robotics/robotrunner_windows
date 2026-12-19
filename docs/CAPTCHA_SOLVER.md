# CaptchaSolverAgent

Especialista visual para captchas, **solo en dominios autorizados**: las demos de
2Captcha (pruebas) y los dominios de `configurable.captcha.allowed_domains`, donde el
captcha es parte legítima del proceso del usuario (p. ej. un portal propio). La
herramienta `browser_solve_captcha` comprueba la URL real de la pestaña antes de
actuar; en cualquier otro sitio devuelve `__rpa_failure__` con
`code: CAPTCHA_NOT_AUTHORIZED` y BrowserAgent informa del bloqueo para intervención
humana, sin intentar esquivarlo. `configurable.captcha.enabled=false` lo desactiva.
BrowserAgent lo invoca internamente mediante `browser_solve_captcha(task)` cuando
encuentra un reto. El planificador asigna la tarea a `browser`; `captcha_solver`
no se registra en su catálogo ni en `main.crear_agentes()`.
[2Captcha Demo](https://2captcha.com/demo) es el entorno usado para las pruebas. La herramienta independiente `CaptchaSolverAgent`,
con entrada `task`, y su CLI siguen disponibles.

## Ejecutar

Desde la raíz del proyecto, con el mismo entorno de BrowserAgent (`agent-browser`,
Chrome y `OPENROUTER_API_KEY` en el entorno o `.env`):

```bash
# Por defecto abre una pestaña nueva y resuelve Rotate Captcha.
.venv/bin/python -m agents.CaptchaSolverAgent

.venv/bin/python -m agents.CaptchaSolverAgent \
  "Abre una pestaña nueva en https://2captcha.com/demo/text y resuelve el captcha."

.venv/bin/python -m agents.CaptchaSolverAgent \
  "Evalúa todas las demos enlazadas en https://2captcha.com/demo. Intenta resolver cada una y devuelve un resultado por URL, incluidas las no disponibles." \
  --recursion-limit 1200
```

El recorrido completo puede requerir muchas llamadas al modelo. El límite de
recursión limita los pasos de LangGraph; no representa segundos ni garantiza
que todas las demos terminen. El CLI usa 160 pasos por defecto; las invocaciones
directas y el motor conservan sus propios límites. El prompt indica hasta 3
intentos por captcha, 8 rondas visuales por intento y esperas acotadas sin progreso.
Estos últimos son instrucciones al modelo, no contadores impuestos por código.

La resolución usa el modelo y herramientas de navegador. **No integra la API
de pago de 2Captcha**. Las llamadas al modelo usan la cuenta OpenRouter existente.
El modelo predeterminado de este especialista es `openai/gpt-6-sol`: en la prueba
de rotación resolvió el reto que `openai/gpt-6-luna` no logró superar. El modelo
seleccionado debe admitir imágenes y herramientas; puede configurarse
con `--model` o con las opciones compartidas del motor:

```python
from agents.CaptchaSolverAgent import captcha_task

result = captcha_task.invoke(
    {"task": "Resuelve el captcha de la web actual sin recargar la pestaña."},
    config={
        "recursion_limit": 160,
        "configurable": {
            "models": {
                "captcha_solver": {
                    "model": "openai/gpt-6-sol",
                    "temperature": 0.0,
                    "parallel_tool_calls": False,
                    "max_screenshots": 2,
                    "timeout_seconds": 120,
                    "max_retries": 2,
                }
            }
        },
    },
)
print(result)
```

`max_screenshots` debe ser al menos 1 para resolver retos gráficos. Los valores
predeterminados del modelo proceden de `agents/utils/model_config.py`, igual que
los de los demás agentes. Sus overrides son independientes de `models.browser`.
La delegación también admite `config["configurable"]["models"]["captcha_solver"]`;
no necesita un bloque propio en la configuración de ejemplo de `main.py`.

## Sesión e integración

BrowserAgent incorpora la herramienta creada por
`build_captcha_delegate(executor=executor, model=None)`. La delegación usa el
mismo objeto executor del navegador y crea el modelo del especialista solo
cuando se utiliza por primera vez. `model` permite inyectar un modelo ya
preparado. No consulta `CAPTCHA_BROWSER_SESSION` para cambiar la sesión del
navegador que delega.

El especialista trabaja sobre el reto de la pestaña actual, sin recargar ni
navegar a otra página. Puede interactuar con los iframes legítimos del proveedor
del captcha. Devuelve la aceptación observada del widget o la desaparición
verificada de la barrera, junto con su evidencia. BrowserAgent recibe ese
resultado, vuelve a observar la página y continúa su encargo; le corresponde
verificar el resultado de la tarea original. Un captcha fallido no acredita
que esa tarea se haya completado.

Cuando el captcha está rellenado pero solo se valida al enviar el formulario de
negocio, el especialista devuelve `pending_verification` con evidencia y
`remaining_work`. BrowserAgent realiza el envío autorizado y comprueba la
aceptación antes de completar su tarea. Ese estado no acredita que el captcha
ya haya sido aceptado; un rechazo persistente se comunica como fallo.

La llamada interna conserva callbacks, identificador de ejecución y contexto
de la tarea. Sus metadatos identifican al agente `captcha_solver` para atribuir
sus llamadas y costes por separado de BrowserAgent.

Para incorporar esa herramienta a un navegador propio:

```python
from agents.CaptchaSolverAgent import build_captcha_delegate

captcha_delegate = build_captcha_delegate(executor=executor)
tools = [*executor.tools, captcha_delegate]
# Pasa tools al construir el agente de navegador.
```

El CLI y `captcha_task` usan por defecto la sesión `browser` y
`AGENT_BROWSER_CDP` (9223 si no está configurado). `CAPTCHA_BROWSER_SESSION`
cambia el nombre de esa sesión independiente; **no crea por sí solo un
navegador aislado** si comparte CDP. Cada comando usa el lock de sesión del
executor; el llamador debe evitar tareas simultáneas de otros agentes, procesos
o acciones manuales sobre la misma pestaña.

Importar el módulo no construye modelos ni ejecutores ni abre el navegador.
También se puede construir directamente el grafo independiente con recursos
aportados por el llamador:

```python
from agents.CaptchaSolverAgent import build_captcha_agent

# model y executor los proporciona el llamador; no se crean conexiones aquí.
agent = build_captcha_agent(model=model, executor=executor)
result = agent.invoke({"messages": [{"role": "user", "content": task}]}, config=config)
```

La factoría usa un subconjunto de las herramientas existentes: lectura, capturas,
formularios, iframes, pestañas, teclado y ratón. No expone JS arbitrario ni gestión
de credenciales. Conserva callbacks y metadatos del motor, y extrae el texto
público de las respuestas, incluidos bloques de contenido multimodal.
`browser_screenshot(selector=...)` permite observar únicamente el objeto del
reto cuando aparece demasiado pequeño en la captura del viewport.

## Cobertura y verificación

El prompt incluye estrategias para Normal/Text Captcha, clics ordenados,
rotaciones, reCAPTCHA v2 y sus variantes, v3, Enterprise, Turnstile, GeeTest v3/v4,
MTCaptcha, Lemin, KeyCAPTCHA y Solve Media cuando esté disponible. Para evaluar
el catálogo lee los enlaces vivos del índice, incluidas variantes con query
string. Esta cobertura de estrategias no equivale a una tasa de éxito medida.

Los proveedores deciden si aceptan una solución. reCAPTCHA v3 calcula una
puntuación; no hay un puzle visual que permita garantizarla. La demo de
[Solve Media](https://2captcha.com/demo/solvemedia) informa del cierre del servicio
(revisión: 23 de noviembre de 2026). El navegador actual no entrega audio al modelo.
Los retos inaccesibles, servicios caídos o rechazos persistentes se reportan.

Sin otro contrato, devuelve JSON con `url`, `captcha_type`, `status`, `attempts`,
`evidence` y `remaining_work`. Los estados son `solved`, `pending_verification`,
`failed`, `blocked` y `unavailable`. Para evaluaciones de varias demos devuelve
una lista. Una operación obligatoria que no se completa usa `__rpa_failure__`,
conforme al motor existente.

Solo debe declarar éxito tras observar una aceptación del widget o la
desaparición de la barrera posterior al intento. En las demos, además comprueba
la respuesta visible del formulario de prueba. El HTML de esas demos contiene
mensajes de éxito en scripts de traducción antes de resolver el reto: encontrar
esas cadenas no prueba nada. La verificación la realiza el agente con
observaciones del navegador; no se ha añadido un verificador determinista
independiente. BrowserAgent verifica después el resultado del encargo original.

## Pruebas

```bash
.venv/bin/python -m pytest -q \
  tests/test_captcha_solver_agent.py \
  tests/test_captcha_workflow.py \
  tests/test_agent_model_settings.py \
  tests/test_browser_model_config.py \
  tests/test_agent_model_routing.py
```

Estas pruebas son offline y no gastan créditos ni resuelven captchas reales.
Incluyen la delegación desde BrowserAgent y el retorno al flujo de trabajo.

## Comprobación real del 23 de noviembre de 2026

| Demo | Modelo usado | Resultado observado |
| --- | --- | --- |
| Text Captcha | gpt-6-luna | Aceptado, 1 intento |
| Normal Captcha | gpt-6-luna | Aceptado, 1 intento |
| Click captcha | gpt-6-luna | Aceptado, 1 intento |
| reCAPTCHA v2 | gpt-6-luna | Aceptado, 1 intento; checkbox e iframe, sin reto de casillas |
| Rotate captcha | gpt-6-sol | Aceptado, 2 intentos |

Las confirmaciones visibles, resultados JSON y logs están en
[`tests/reports/captcha_solver_smoke`](../tests/reports/captcha_solver_smoke/).
También se conservan los dos ensayos fallidos de rotación con gpt-6-luna;
el resultado aceptado es `rotatecaptcha_sol_result.json` y su captura
`rotatecaptcha_sol.png`. No se ha ejecutado una evaluación exhaustiva de todas
las variantes del índice ni de retos aleatorios; estos ejemplos no garantizan
éxito universal. No se han añadido respuestas ni ángulos prefijados al agente.
