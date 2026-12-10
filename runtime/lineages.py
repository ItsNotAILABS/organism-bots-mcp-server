"""Governed runtime for composable agent lineages.

The runtime separates identity, lifecycle, embodiment, persistence traits,
and authority. It never executes host actions itself; it evaluates whether a
capability is admissible and emits hash-linked receipts.
"""
from __future__ import annotations

import hashlib
import json
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from uuid import uuid4

ROOT = Path(__file__).resolve().parents[1]
LINEAGE_REGISTRY = ROOT / "registries" / "agent-lineages.registry.json"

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
    def __init__(self, registry_path: Path = LINEAGE_REGISTRY) -> None:
        registry = json.loads(registry_path.read_text(encoding="utf-8"))
        self.registry = registry
        self.lineages = {item["id"]: item for item in registry.get("lineages", [])}
        self.agents: dict[str, AgentRecord] = {}

    def list_lineages(self) -> dict[str, Any]:
        return {
            "schema": "nova.organism_agent_lineages.v1",
            "status": "ok",
            "lineages": list(self.lineages.values()),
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
        if agent_id in self.agents:
            return 409, {
                "status": "rejected",
                "reason": "agent_id_exists",
                "agent_id": agent_id,
            }

        capabilities = sorted(set(str(x) for x in request.get("capabilities", [])))
        record = AgentRecord(
            agent_id=agent_id,
            traits=traits,
            body=str(request.get("body", "none")),
            memory_anchor=str(request.get("memory_anchor", "volatile")),
            capabilities=capabilities,
        )
        self.agents[agent_id] = record
        receipt = self._receipt("instantiate", record, {"requested_traits": traits})
        return 201, {"status": "created", "agent": asdict(record), "receipt": receipt}

    def get_agent(self, agent_id: str) -> tuple[int, dict[str, Any]]:
        record = self.agents.get(agent_id)
        if not record:
            return 404, {"status": "not_found", "agent_id": agent_id}
        return 200, {"status": "ok", "agent": asdict(record)}

    def transition(self, request: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        record = self.agents.get(str(request.get("agent_id", "")))
        if not record:
            return 404, {"status": "rejected", "reason": "unknown_agent_id"}

        target = str(request.get("target_state", "")).lower()
        if target not in VALID_STATES:
            return 400, {
                "status": "rejected",
                "reason": "invalid_target_state",
                "valid_states": sorted(VALID_STATES),
            }

        previous = record.state
        record.state = target
        revoked: list[str] = []
        if target in NON_PRIVILEGED_STATES:
            revoked = [c for c in record.capabilities if c in PRIVILEGED_CAPABILITIES]
            record.capabilities = [
                c for c in record.capabilities if c not in PRIVILEGED_CAPABILITIES
            ]

        receipt = self._receipt(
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
        record = self.agents.get(str(request.get("agent_id", "")))
        if not record:
            return 404, {"status": "rejected", "reason": "unknown_agent_id"}

        snapshot = asdict(record)
        snapshot["checkpoint_time"] = utc_now()
        checkpoint_id = stable_hash(snapshot)[:24]
        receipt = self._receipt(
            "checkpoint",
            record,
            {"checkpoint_id": checkpoint_id},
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
        record = self.agents.get(agent_id)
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
        receipt = self._receipt(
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

    def authorize(self, request: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        record = self.agents.get(str(request.get("agent_id", "")))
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

    def _receipt(
        self,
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
        return receipt
