"""robots.txt según RFC 9309: comodines '*', ancla '$' y la regla más larga gana.

urllib.robotparser no interpreta comodines, por lo que reglas habituales como
'Disallow: /*?MinPrice=*' se ignoraban y la descarga quedaba permitida.
"""
from __future__ import annotations

import re
from urllib.parse import unquote, urlsplit


def _pattern(path: str) -> re.Pattern:
    anchored = path.endswith("$")
    body = path[:-1] if anchored else path
    regex = "".join(".*" if char == "*" else re.escape(char) for char in body)
    return re.compile(regex + ("$" if anchored else ""))


class RobotsRules:
    def __init__(self, text: str):
        self.groups: list[tuple[list[str], list[tuple[bool, str, re.Pattern]]]] = []
        agents: list[str] = []
        rules: list[tuple[bool, str, re.Pattern]] = []
        collecting_agents = False
        for raw in text.splitlines():
            line = raw.split("#", 1)[0].strip()
            if ":" not in line:
                continue
            key, value = (part.strip() for part in line.split(":", 1))
            key = key.lower()
            if key == "user-agent":
                if not collecting_agents and (agents or rules):
                    self.groups.append((agents, rules))
                    agents, rules = [], []
                agents.append(value.lower())
                collecting_agents = True
            elif key in ("allow", "disallow"):
                collecting_agents = False
                if agents and value:
                    path = unquote(value)
                    rules.append((key == "allow", path, _pattern(path)))
            else:
                collecting_agents = False
        if agents:
            self.groups.append((agents, rules))

    def _rules_for(self, user_agent: str):
        product = user_agent.lower()
        specific = [rules for agents, rules in self.groups
                    if any(agent != "*" and agent in product for agent in agents)]
        if specific:
            return [rule for rules in specific for rule in rules]
        return [rule for agents, rules in self.groups if "*" in agents for rule in rules]

    def can_fetch(self, user_agent: str, url: str) -> bool:
        parts = urlsplit(url)
        target = unquote(parts.path or "/") + (f"?{unquote(parts.query)}" if parts.query else "")
        if target == "/robots.txt":
            return True
        best: tuple[int, bool] | None = None
        for allow, path, pattern in self._rules_for(user_agent):
            if pattern.match(target):
                length = len(path)
                # Más larga gana; con empate, Allow (la menos restrictiva).
                if best is None or length > best[0] or (length == best[0] and allow):
                    best = (length, allow)
        return True if best is None else best[1]
