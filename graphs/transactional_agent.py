"""Deterministic scheduler; SQLite is the authoritative durable checkpoint.

Only the run identity travels through LangGraph. Each tick reads and atomically
commits application state via the runtime store, avoiding two competing stores.
"""
from collections.abc import Callable
from typing import TypedDict

from langgraph.graph import END, START, StateGraph


class State(TypedDict):
    run_id: str
    done: bool


def build_execution_graph(tick: Callable[[str], bool]):
    def advance(state: State):
        return {"done": tick(state["run_id"])}

    graph = StateGraph(State)
    graph.add_node("advance", advance)
    graph.add_edge(START, "advance")
    graph.add_conditional_edges("advance", lambda state: "finish" if state["done"] else "continue",
                                {"finish": END, "continue": "advance"})
    return graph.compile()
