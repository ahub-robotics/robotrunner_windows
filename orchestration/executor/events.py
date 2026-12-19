"""Buzón SQLite local para eventos anticipados y correlacionados."""

from __future__ import annotations

import json
import sqlite3
import time
from pathlib import Path
from typing import Any
from uuid import uuid4

from .data import scalar_equal, validate_output


class EventInbox:
    """El mismo evento no puede desbloquear dos instancias de tarea.

    La reclamación queda asociada a task_path. Repetir una lectura tras un
    reinicio devuelve la misma reclamación, sin perder el evento.
    """

    def __init__(self, path: Path):
        self.connection = sqlite3.connect(path, timeout=10, check_same_thread=False)
        self.connection.row_factory = sqlite3.Row
        self.connection.execute("PRAGMA journal_mode=WAL")
        self.connection.execute(
            """CREATE TABLE IF NOT EXISTS events (
                run_id TEXT NOT NULL, event_id TEXT NOT NULL,
                source TEXT NOT NULL, name TEXT NOT NULL,
                payload TEXT NOT NULL, received_at REAL NOT NULL,
                claimed_by TEXT,
                PRIMARY KEY (run_id, event_id)
            )"""
        )
        self.connection.commit()

    def publish(
        self, run_id: str, source: str, name: str, payload: Any,
        event_id: str | None = None,
    ) -> str:
        value = validate_output(payload, "object")
        if not source.strip() or not name.strip():
            raise ValueError("El evento necesita source y name.")
        event_id = event_id or str(uuid4())
        encoded = json.dumps(value, ensure_ascii=False, sort_keys=True, allow_nan=False)
        with self.connection:
            old = self.connection.execute(
                "SELECT source,name,payload FROM events WHERE run_id=? AND event_id=?",
                (run_id, event_id),
            ).fetchone()
            if old:
                if (old["source"], old["name"], old["payload"]) != (source, name, encoded):
                    raise ValueError("El event_id ya existe con otro contenido.")
                return event_id
            self.connection.execute(
                "INSERT INTO events VALUES (?,?,?,?,?,?,NULL)",
                (run_id, event_id, source, name, encoded, time.time()),
            )
        return event_id

    def find(
        self, wait: dict[str, Any], *, claim: bool = False,
        received_before: float | None = None,
    ) -> dict[str, Any] | None:
        """Todas las correlaciones coinciden; los campos son nombres literales."""
        with self.connection:
            if claim:
                self.connection.execute("BEGIN IMMEDIATE")
            rows = self.connection.execute(
                """SELECT * FROM events
                WHERE run_id=? AND source=? AND name=?
                  AND (claimed_by IS NULL OR claimed_by=?)
                ORDER BY received_at, event_id""",
                (wait["run_id"], wait["event_source"], wait["event_name"],
                 wait["task_path"]),
            ).fetchall()
            for row in rows:
                if received_before is not None and row["received_at"] > received_before:
                    continue
                payload = json.loads(row["payload"])
                if not all(
                    field in payload and scalar_equal(payload[field], expected)
                    for field, expected in wait["correlation"].items()
                ):
                    continue
                if claim and row["claimed_by"] is None:
                    self.connection.execute(
                        "UPDATE events SET claimed_by=? WHERE run_id=? AND event_id=?",
                        (wait["task_path"], wait["run_id"], row["event_id"]),
                    )
                return {"event_id": row["event_id"], "payload": payload,
                        "received_at": row["received_at"]}
        return None

    def close(self) -> None:
        self.connection.close()

    def reject_claim(self, wait: dict[str, Any]) -> list[str]:
        """Conserva el recibo, pero un operador decide no reutilizar ese evento."""
        with self.connection:
            rows = self.connection.execute(
                "SELECT event_id FROM events WHERE run_id=? AND claimed_by=?",
                (wait["run_id"], wait["task_path"]),
            ).fetchall()
            self.connection.execute(
                "UPDATE events SET claimed_by=? WHERE run_id=? AND claimed_by=?",
                ("rejected:" + wait["task_path"], wait["run_id"], wait["task_path"]),
            )
        return [row["event_id"] for row in rows]
