from langchain.agents import create_agent
from langchain_core.runnables import RunnableConfig
from langchain_core.tools import tool

from agents.utils.base import registry
from agents.CaptchaSolverAgent import build_captcha_delegate
from agents.utils.browser_config import BrowserModelConfigMiddleware
from agents.utils.model_config import default_openrouter_model
from prompts.browser_prompts import SYSTEM_PROMPT
from toolset.browser.executor import BrowserExecutor
from toolset.browser.collections import resolve_browser_result
import os

from dotenv import load_dotenv

from services.logger import AgentLogger

load_dotenv()
# Respetar el puerto configurado y usar uno propio para RPA por defecto.
os.environ.setdefault("AGENT_BROWSER_CDP", "9223")
# Abre Chrome con CDP automáticamente si no está ya escuchando en ese puerto.
os.environ.setdefault("RPA_CHROME_AUTOLAUNCH", "1")

chat = default_openrouter_model("browser")

# Ejecuta los comandos de Agent Browser
executor = BrowserExecutor(
    session="browser",
    timeout=90
)
# 2. Cargar las herramientas
tools = [*executor.tools, build_captcha_delegate(executor=executor)]

# Example usage
agent= create_agent(
    model=chat,
    tools=tools,
    system_prompt= SYSTEM_PROMPT,
    middleware=[BrowserModelConfigMiddleware()],

)

agent_logger = AgentLogger()

config = {
      "callbacks": [agent_logger],
      "run_name": "BrowserAgent",
      "tags": ["browser", "automation"]
        }




@tool("BrowserAgent")
def browser_task(task:str,  config: RunnableConfig):
    """
    Agente especializado en automatización de tareas en
    sitios web y aplicaciones accesibles desde el navegador.

    Puede navegar entre páginas, realizar búsquedas, aplicar filtros,
    completar formularios e interactuar con botones, enlaces, menús y otros
    elementos de la interfaz. Extrae información de páginas, listados y
    fichas de detalle, incluyendo textos, enlaces y atributos.

    Gestiona pestañas, ventanas, iframes y diálogos; carga y descarga archivos;
    y genera capturas de pantalla o archivos PDF de páginas. Comprueba el
    estado de los elementos y espera condiciones de carga para coordinar
    las acciones.

    Asígnale tareas que requieran consultar, recopilar información o realizar
    operaciones mediante una interfaz web. Debe entregar los datos obtenidos,
    las rutas de los archivos generados o descargados cuando corresponda y
    el resultado observado de la tarea, indicando cualquier bloqueo o
    información que no haya podido obtener.

    Si aparece un captcha en un dominio autorizado por el usuario (demos de
    prueba o configurable.captcha.allowed_domains), delega su resolución a un
    especialista visual en la misma sesión y continúa la tarea original. En
    cualquier otro sitio un captcha o una comprobación anti-bot es un bloqueo
    que se informa para intervención humana: nunca se intenta esquivar.
    """
    result = agent.invoke({"messages": [{"role": "user", "content": task}]},config=config)

    return resolve_browser_result(result)


registry.register(
    agent_id="browser",
    agent=browser_task,
    description=browser_task.description,
    capabilities=(lambda tools: [
        f"{t.name}: {t.description}" for t in tools
    ])(tools),
)




if __name__ == "__main__":

    prompt=("Go to wallapop.es, accept coockies if exists and search for a Audi Q7 in madrid"
            " Between 25.000€ and 30.000€ and under 200.000. "
            "Go to all the results and extract price, year, Kilometers, color and description")


    try:
        result = agent.invoke({"messages": [{"role": "user", "content": prompt}]},config=config )

        print(result["messages"][-1].content)
    finally:
        print(agent_logger.format_summary())
