from typing import Any


class AgentRegistry:
    """Registro compartido de agentes y sus capacidades."""

    def __init__(self) -> None:
        self._agents: dict[str, dict[str, Any]] = {}

    def register(
        self,
        agent_id: str,
        agent: Any,
        description: str,
        capabilities: list[str],
    ) -> None:
        """Registra un agente o una herramienta que lo ejecuta."""

        if agent_id in self._agents:
            raise ValueError(
                f"Ya existe un agente registrado con el ID '{agent_id}'."
            )

        self._agents[agent_id] = {
            "agent": agent,
            "description": description,
            "capabilities": list(capabilities),
        }

    def get_agent(self, agent_id: str) -> Any:
        """Devuelve el agente o herramienta asociado al identificador."""

        if agent_id not in self._agents:
            raise KeyError(
                f"No existe ningún agente con el ID '{agent_id}'."
            )

        return self._agents[agent_id]["agent"]

    def get_catalog(self) -> list[dict[str, Any]]:
        """Devuelve las fichas descriptivas para el organizador."""

        return [
            {
                "agent_id": agent_id,
                "description": entry["description"],
                "capabilities": list(entry["capabilities"]),
            }
            for agent_id, entry in self._agents.items()
        ]


# Instancia compartida por los módulos de esta aplicación.
registry = AgentRegistry()