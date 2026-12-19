"""Reusable Excel agent and explicit command-line demonstration."""
from __future__ import annotations

from pathlib import Path

from langchain.agents import create_agent
from langchain_core.runnables import RunnableConfig
from langchain_core.tools import tool

from agents.utils.base import registry
from agents.utils.model_config import AgentModelConfigMiddleware, default_openrouter_model
from prompts.excel_prompts import SYSTEM_PROMPT
from toolset.excel.executor import ExcelExecutor



from dotenv import load_dotenv
from services.logger import AgentLogger

load_dotenv()

model = default_openrouter_model("excel")

# Ejecuta las operaciones de Excel con Python.
executor = ExcelExecutor(
    base_dir=Path(__file__).resolve().parents[1],
)


# Cargar las herramientas.
tools = executor.tools

agent = create_agent(
    model=model, tools=executor.tools,
    system_prompt=SYSTEM_PROMPT,
    name="ExcelAgent",
    middleware=[AgentModelConfigMiddleware("excel")],
)

agent_logger = AgentLogger(console=True, log_path=executor.base_dir / "logs" / "agent.log")

config = {
    "callbacks": [agent_logger],
    "run_name": "excel_agent",
    "tags": ["excel", "automation"],
}



@tool("ExcelAgent")
def excel_task(task:str, config: RunnableConfig):
    """Agente autónomo de Excel"""
    result = agent.invoke({"messages": [{"role": "user", "content": task}]},config=config)

    return result["messages"][-1].content

registry.register(
    agent_id="excel",
    agent=excel_task,
    description=excel_task.description,
    capabilities=(lambda tools: [
        f"{t.name}: {t.description}" for t in tools
    ])(executor.tools),
)



if __name__ == "__main__":
    try:
        prompt = """Crea un excel en Desktop LLamado Wallapop.xlsx y Añade las columnas de Marca, Modelo, Año, KM, Color, Ubicación"""
        result = agent.invoke(
            {"messages": [{"role": "user", "content": prompt}]},
            config=config,
        )

        print(result["messages"][-1].content)
    finally:
        print(agent_logger.format_summary())
        agent_logger.close()
