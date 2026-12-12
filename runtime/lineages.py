"""Governed runtime for composable agent lineages.

Identity, lifecycle, embodiment, persistence traits and causal authority are
separate dimensions. State and receipts are persisted in SQLite so restart
recovery is real. This module never executes host actions itself.
"""
from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import threading
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from uuid import uuid4

ROOT = Path(__file__).resolve().parents[1]
LINEAGE_REGISTRY = ROOT / "registries" / "agent-lineages.registry.json"
DEFAULT_DB_PATH = ROOT / "var" / "lineage-runtime.sqlite3"

VALID_STATES = {"active", "dormant", "degraded", "terminated", "resurrecting"}
NON_PRIVILEGED_STATES = {"dormant", "degraded", "terminated", "resurrecting"}
PRIVILEGED_CAPABILITIES = {
    "host.click",
    "host.launch",
    "host.type",
    "host.shell",
    "microsoft.invoke",
    "device.control",
    "agent.dispatch",
}


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def stable_hash(payload: dict[str, Any]) -> str:
    encoded = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


@dataclass
class AgentRecord:
    agent_id: str
    traits: list[str]
    body: str
    memory_anchor: str
    capabilities: list[str]
    state: str = "active"
    generation: int = 1
    created_at: str = field(default_factory=utc_now)
    last_receipt_hash: str | None = None


class LineageRuntime:
    """Persistent lifecycle and authority runtime for recovered agent lineages."""

    def __init__(
        self,
        registry_path: Path = LINEAGE_REGISTRY,
        db_path: Path | None = None,
    ) -> None:
        registry = json.loads(registry_path.read_text(encoding="utf-8"))
        self.registry = registry
        self.lineages = {item["id"]: item for item in registry.get("lineages", [])}
        configured = os.environ.get("ORGANISM_BOTS_STATE_DB")
        self.db_path = Path(configured) if configured else (db_path or DEFAULT_DB_PATH)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._init_db()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.db_path, timeout=5.0)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA foreign_keys=ON")
        return conn

    def _init_db(self) -> None:
        with self._connect() as conn:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS agents (
                    agent_id TEXT PRIMARY KEY,
                    traits_json TEXT NOT NULL,
                    body TEXT NOT NULL,
                    memory_anchor TEXT NOT NULL,
                    capabilities_json TEXT NOT NULL,
                    state TEXT NOT NULL,
                    generation INTEGER NOT NULL,
                    created_at TEXT NOT NULL,
                    last_receipt_hash TEXT
                );

                CREATE TABLE IF NOT EXISTS receipts (
                    receipt_hash TEXT PRIMARY KEY,
                    agent_id TEXT NOT NULL,
                    operation TEXT NOT NULL,
                    generation INTEGER NOT NULL,
                    state TEXT NOT NULL,
                    payload_json TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    FOREIGN KEY(agent_id) REFERENCES agents(agent_id)
                );

                CREATE INDEX IF NOT EXISTS idx_receipts_agent
                ON receipts(agent_id, created_at);
                """
            )

    def list_lineages(self) -> dict[str, Any]:
        return {
            "schema": "nova.organism_agent_lineages.v1",
            "status": "ok",
            "lineages": list(self.lineages.values()),
        }

    def list_agents(self) -> dict[str, Any]:
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT agent_id FROM agents ORDER BY created_at, agent_id"
            ).fetchall()
        agents = [asdict(self._load_agent(row["agent_id"])) for row in rows]
        return {
            "schema": "nova.organism.lineage_agents.v1",
            "status": "ok",
            "agents": agents,
        }

    def instantiate(self, request: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        traits = list(
            dict.fromkeys(
                str(x).strip().lower()
                for x in request.get("traits", [])
                if str(x).strip()
            )
        )
        unknown = [trait for trait in traits if trait not in self.lineages]
        if not traits:
            return 400, {"status": "rejected", "reason": "traits_required"}
        if unknown:
            return 400, {
                "status": "rejected",
                "reason": "unknown_lineage_traits",
                "unknown": unknown,
            }

        agent_id = str(request.get("agent_id") or f"agt-{uuid4().hex[:16]}")
        capabilities = sorted(set(str(x) for x in request.get("capabilities", [])))
        record = AgentRecord(
            agent_id=agent_id,
            traits=traits,
            body=str(request.get("body", "none")),
            memory_anchor=str(request.get("memory_anchor", "volatile")),
            capabilities=capabilities,
        )

        with self._lock, self._connect() as conn:
            existing = conn.execute(
                "SELECT 1 FROM agents WHERE agent_id = ?", (agent_id,)
            ).fetchone()
            if existing:
                return 409, {
                    "status": "rejected",
                    "reason": "agent_id_exists",
                    "agent_id": agent_id,
                }
            self._save_agent(conn, record)
            receipt = self._receipt(
                conn, "instantiate", record, {"requested_traits": traits}
            )

        return 201, {
            "status": "created",
            "agent": asdict(record),
            "receipt": receipt,
        }

    def get_agent(self, agent_id: str) -> tuple[int, dict[str, Any]]:
        record = self._load_agent(agent_id)
        if not record:
            return 404, {"status": "not_found", "agent_id": agent_id}
        return 200, {"status": "ok", "agent": asdict(record)}

    def transition(self, request: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        agent_id = str(request.get("agent_id", ""))
        target = str(request.get("target_state", "")).lower()
        if target not in VALID_STATES:
            return 400, {
                "status": "rejected",
                "reason": "invalid_target_state",
                "valid_states": sorted(VALID_STATES),
            }

        with self._lock, self._connect() as conn:
            record = self._load_agent(agent_id, conn)
            if not record:
                return 404, {"status": "rejected", "reason": "unknown_agent_id"}

            previous = record.state
            record.state = target
            revoked: list[str] = []
            if target in NON_PRIVILEGED_STATES:
                revoked = [
                    c for c in record.capabilities if c in PRIVILEGED_CAPABILITIES
                ]
                record.capabilities = [
                    c for c in record.capabilities
                    if c not in PRIVILEGED_CAPABILITIES
                ]

            self._save_agent(conn, record)
            receipt = self._receipt(
                conn,
                "transition",
                record,
                {
                    "from_state": previous,
                    "to_state": target,
                    "reason": request.get("reason", ""),
                    "revoked_capabilities": revoked,
                },
            )

        return 200, {
            "status": "transitioned",
            "agent": asdict(record),
            "receipt": receipt,
        }

    def checkpoint(self, request: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        agent_id = str(request.get("agent_id", ""))
        with self._lock, self._connect() as conn:
            record = self._load_agent(agent_id, conn)
            if not record:
                return 404, {"status": "rejected", "reason": "unknown_agent_id"}

            snapshot = asdict(record)
            snapshot["checkpoint_time"] = utc_now()
            checkpoint_id = stable_hash(snapshot)[:24]
            receipt = self._receipt(
                conn,
                "checkpoint",
                record,
                {"checkpoint_id": checkpoint_id, "snapshot_hash": stable_hash(snapshot)},
            )

        return 200, {
            "status": "checkpointed",
            "checkpoint": {
                "checkpoint_id": checkpoint_id,
                "snapshot": snapshot,
            },
            "receipt": receipt,
        }

    def resurrect(self, request: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        agent_id = str(request.get("agent_id", ""))
        with self._lock, self._connect() as conn:
            record = self._load_agent(agent_id, conn)
            if not record:
                return 404, {"status": "rejected", "reason": "unknown_agent_id"}
            if "undead" not in record.traits and "phoenix" not in record.traits:
                return 409, {
                    "status": "rejected",
                    "reason": "lineage_not_resurrectable",
                }
            if record.state not in {"terminated", "dormant", "degraded"}:
                return 409, {
                    "status": "rejected",
                    "reason": "agent_not_in_resurrectable_state",
                    "state": record.state,
                }

            prior_generation = record.generation
            record.state = "active"
            record.generation += 1
            record.capabilities = []
            self._save_agent(conn, record)
            receipt = self._receipt(
                conn,
                "resurrect",
                record,
                {
                    "from_generation": prior_generation,
                    "to_generation": record.generation,
                    "authority_restored": False,
                },
            )

        return 200, {
            "status": "resurrected",
            "agent": asdict(record),
            "receipt": receipt,
        }

    def grant_capability(self, request: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        agent_id = str(request.get("agent_id", ""))
        capability = str(request.get("capability", "")).strip()
        if not capability:
            return 400, {"status": "rejected", "reason": "capability_required"}

        with self._lock, self._connect() as conn:
            record = self._load_agent(agent_id, conn)
            if not record:
                return 404, {"status": "rejected", "reason": "unknown_agent_id"}
            if record.state != "active":
                return 409, {
                    "status": "rejected",
                    "reason": "agent_state_blocks_grant",
                    "state": record.state,
                }

            record.capabilities = sorted(set(record.capabilities + [capability]))
            self._save_agent(conn, record)
            receipt = self._receipt(
                conn,
                "grant_capability",
                record,
                {"capability": capability},
            )
        return 200, {
            "status": "granted",
            "agent": asdict(record),
            "receipt": receipt,
        }

    def revoke_capability(self, request: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        agent_id = str(request.get("agent_id", ""))
        capability = str(request.get("capability", "")).strip()
        if not capability:
            return 400, {"status": "rejected", "reason": "capability_required"}

        with self._lock, self._connect() as conn:
            record = self._load_agent(agent_id, conn)
            if not record:
                return 404, {"status": "rejected", "reason": "unknown_agent_id"}

            record.capabilities = [c for c in record.capabilities if c != capability]
            self._save_agent(conn, record)
            receipt = self._receipt(
                conn,
                "revoke_capability",
                record,
                {"capability": capability},
            )
        return 200, {
            "status": "revoked",
            "agent": asdict(record),
            "receipt": receipt,
        }

    def authorize(self, request: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        record = self._load_agent(str(request.get("agent_id", "")))
        if not record:
            return 404, {"status": "rejected", "reason": "unknown_agent_id"}

        capability = str(request.get("capability", ""))
        if not capability:
            return 400, {"status": "rejected", "reason": "capability_required"}

        allowed = record.state == "active" and capability in record.capabilities
        reason = (
            "granted"
            if allowed
            else (
                "agent_state_blocks_authority"
                if record.state != "active"
                else "capability_not_granted"
            )
        )
        payload = {
            "schema": "nova.organism.capability_decision.v1",
            "status": "allowed" if allowed else "denied",
            "agent_id": record.agent_id,
            "state": record.state,
            "capability": capability,
            "reason": reason,
            "time": utc_now(),
        }
        payload["decision_hash"] = stable_hash(payload)
        return (200 if allowed else 403), payload

    def receipts_for_agent(self, agent_id: str) -> tuple[int, dict[str, Any]]:
        record = self._load_agent(agent_id)
        if not record:
            return 404, {"status": "not_found", "agent_id": agent_id}
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT payload_json FROM receipts
                WHERE agent_id = ?
                ORDER BY rowid ASC
                """,
                (agent_id,),
            ).fetchall()
        receipts = [json.loads(row["payload_json"]) for row in rows]
        return 200, {
            "schema": "nova.organism.lineage_receipts.v1",
            "status": "ok",
            "agent_id": agent_id,
            "receipts": receipts,
        }

    def _load_agent(
        self,
        agent_id: str,
        conn: sqlite3.Connection | None = None,
    ) -> AgentRecord | None:
        owns_conn = conn is None
        db = conn or self._connect()
        try:
            row = db.execute(
                "SELECT * FROM agents WHERE agent_id = ?", (agent_id,)
            ).fetchone()
            if not row:
                return None
            return AgentRecord(
                agent_id=row["agent_id"],
                traits=json.loads(row["traits_json"]),
                body=row["body"],
                memory_anchor=row["memory_anchor"],
                capabilities=json.loads(row["capabilities_json"]),
                state=row["state"],
                generation=int(row["generation"]),
                created_at=row["created_at"],
                last_receipt_hash=row["last_receipt_hash"],
            )
        finally:
            if owns_conn:
                db.close()

    def _save_agent(self, conn: sqlite3.Connection, record: AgentRecord) -> None:
        conn.execute(
            """
            INSERT INTO agents (
                agent_id, traits_json, body, memory_anchor, capabilities_json,
                state, generation, created_at, last_receipt_hash
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(agent_id) DO UPDATE SET
                traits_json = excluded.traits_json,
                body = excluded.body,
                memory_anchor = excluded.memory_anchor,
                capabilities_json = excluded.capabilities_json,
                state = excluded.state,
                generation = excluded.generation,
                last_receipt_hash = excluded.last_receipt_hash
            """,
            (
                record.agent_id,
                json.dumps(record.traits, sort_keys=True),
                record.body,
                record.memory_anchor,
                json.dumps(record.capabilities, sort_keys=True),
                record.state,
                record.generation,
                record.created_at,
                record.last_receipt_hash,
            ),
        )

    def _receipt(
        self,
        conn: sqlite3.Connection,
        operation: str,
        record: AgentRecord,
        detail: dict[str, Any],
    ) -> dict[str, Any]:
        receipt = {
            "schema": "nova.organism.lineage_receipt.v1",
            "operation": operation,
            "agent_id": record.agent_id,
            "generation": record.generation,
            "state": record.state,
            "traits": record.traits,
            "detail": detail,
            "previous_receipt_hash": record.last_receipt_hash,
            "time": utc_now(),
        }
        receipt["receipt_hash"] = stable_hash(receipt)
        record.last_receipt_hash = receipt["receipt_hash"]
        self._save_agent(conn, record)
        conn.execute(
            """
            INSERT INTO receipts (
                receipt_hash, agent_id, operation, generation, state,
                payload_json, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (
                receipt["receipt_hash"],
                record.agent_id,
                operation,
                record.generation,
                record.state,
                json.dumps(receipt, sort_keys=True),
                receipt["time"],
            ),
        )
        return receipt
