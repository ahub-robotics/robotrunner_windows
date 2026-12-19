# orchestration/planner.py

from dotenv import load_dotenv
from langchain_core.messages import HumanMessage

from agents.utils.base import registry
from agents.utils.loader import load_agents
from agents.utils.model_config import default_openrouter_model
from models.Plan import build_plan_model
from orchestration.planner_runtime import ValidatedPlanner
from prompts.planner_prompts import build_planner_prompts
from services.logger import AgentLogger
from services.workflow_visualizer import visualize_workflow

# Cargar la configuración antes de importar dinámicamente los agentes.
load_dotenv()
load_agents()


# Crear Plan y sus cinco tipos de tarea con los agent_id ya registrados.
# SimpleTask tendrá un único agent; las responsabilidades agrupan varios.
Plan = build_plan_model(registry, require_output_schema=True)


# Modelo utilizado por el planner.
model = default_openrouter_model("planner")


# Obtener el system con el catálogo y los mensajes nativos de ejemplo.
system_prompt, messages = build_planner_prompts(
    plan_model=Plan,
    agent_catalog=registry.get_catalog(),
)


# El modelo y el contrato se comparten; el estado de reparación nace por petición.
planner = ValidatedPlanner(
    model=model,
    plan_model=Plan,
    system_prompt=system_prompt,
)


if __name__ == "__main__":
    request = (
        "   Go to wallapop.es, accept coockies if exists and search for a Audi Q7 in madrid"
            " Between 25.000€ and 30.000€ and under 200.000. "
            "Extract the  price, year, Kilometers, color and description of every result and save into an excel file called wallapop"
            ""
    )

    agent_logger = AgentLogger()

    config = {
        "callbacks": [agent_logger],
        "run_name": "PlannerAgent",
        "tags": ["planner", "rpa"],
        "recursion_limit": 10,
    }

    try:
        result = planner.invoke(
            {"messages": [
                    *messages,
                    HumanMessage(content=request),
                ]
            },
            config=config,
        )

        plan = result.get("structured_response")

        if plan is None:
            raise RuntimeError(
                "El planner no devolvió una respuesta estructurada."
            )

        visualize_workflow(
            plan,
            output_path="outputs/workflow.html",
        )

        print(plan.model_dump_json(indent=2))

    finally:
        print(agent_logger.format_summary())



