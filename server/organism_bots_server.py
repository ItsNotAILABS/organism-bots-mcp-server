#!/usr/bin/env python3
"""NOVA Organism Bots MCP development server.

The service exposes governed bot discovery plus the composable lineage runtime.
It never executes arbitrary host code directly. Lineage endpoints make lifecycle
and authority decisions explicit and return hash-linked receipts.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import sys
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from runtime.lineages import LineageRuntime
REGISTRY_PATH = ROOT / "organism-bots.registry.json"
MCP_PATH = ROOT / "mcp" / "organism-bots.mcp.json"

ROUTE_KEYWORDS = {
    "build": "origo-builder-bot",
    "repo": "origo-builder-bot",
    "connect": "transitus-connector-bot",
    "mcp": "transitus-connector-bot",
    "proof": "sace-proof-bot",
    "audit": "sace-proof-bot",
    "launch": "mercatus-launch-bot",
    "market": "mercatus-launch-bot",
    "memory": "memoria-consequence-bot",
    "lesson": "memoria-consequence-bot",
    "spec": "aedificium-spec-bot",
    "browser": "speculum-browser-bot",
    "service worker": "speculum-browser-bot",
    "ci": "custos-ci-bot",
    "test": "custos-ci-bot",
    "security": "vigil-securitas-bot",
    "auth": "vigil-securitas-bot",
    "seo": "indexus-seo-bot",
    "pricing": "pretium-pricing-bot",
    "customer": "civitas-customer-bot",
}


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def load_json(path: Path) -> dict[str, Any]:
    return json.loads(path.read_text(encoding="utf-8"))


def receipt_hash(payload: dict[str, Any]) -> str:
    encoded = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


class OrganismState:
    def __init__(self) -> None:
        self.registry = load_json(REGISTRY_PATH)
        self.manifest = load_json(MCP_PATH)
        self.bots = {bot["id"]: bot for bot in self.registry.get("bots", [])}
        self.lineages = LineageRuntime()

    def health(self) -> dict[str, Any]:
        return {
            "status": "ok",
            "service": "nova-organism-bots-mcp",
            "time": utc_now(),
            "bot_count": len(self.bots),
            "lineage_count": len(self.lineages.lineages),
            "active_agent_count": len(self.lineages.list_agents()["agents"]),
            "tool_count": len(self.manifest.get("tools", [])),
            "execution_boundary": "no_arbitrary_host_execution",
        }

    def describe_bot(self, bot_id: str) -> tuple[int, dict[str, Any]]:
        bot = self.bots.get(bot_id)
        if not bot:
            return 404, {"status": "not_found", "known_bots": sorted(self.bots)}
        return 200, {"status": "ok", "bot": bot}

    def route_plan(self, request: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        task = str(request.get("task", "")).lower()
        target_surface = str(request.get("target_surface", "")).lower()
        haystack = f"{task} {target_surface}"
        bot_id = "origo-builder-bot"
        for keyword, candidate in ROUTE_KEYWORDS.items():
            if keyword in haystack:
                bot_id = candidate
                break
        bot = self.bots[bot_id]
        return 200, {
            "schema": "nova.organism.route_plan.v1",
            "status": "planned",
            "selected_bot_id": bot_id,
            "selected_bot_name": bot.get("name"),
            "house": bot.get("house"),
            "risk_level": request.get("risk_level", "unknown"),
            "proof_gates": bot.get("proof_gates", []),
            "next_handoff": "submit_task_after_operator_scope_is_confirmed",
        }

    def readiness_report(self, request: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        bot_id = request.get("bot_id")
        target_level = request.get("target_level", "L3")
        if bot_id not in self.bots:
            return 404, {
                "status": "rejected",
                "reason": "unknown_bot_id",
                "known_bots": sorted(self.bots),
            }
        bot = self.bots[bot_id]
        gaps = ["persistent receipt storage", "replay fixture", "CI validation"]
        if target_level == "L4":
            gaps.extend(["operator dashboard", "support path", "market proof page"])
        return 200, {
            "schema": "nova.organism.readiness_report.v1",
            "status": "needs_work" if gaps else "ready",
            "bot_id": bot_id,
            "current_level": bot.get("launch_level", "L0"),
            "target_level": target_level,
            "required_gaps": gaps,
            "proof_gates": bot.get("proof_gates", []),
        }

    def create_task_receipt(self, task: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        bot_id = task.get("bot_id")
        if bot_id not in self.bots:
            return 404, {
                "status": "rejected",
                "reason": "unknown_bot_id",
                "known_bots": sorted(self.bots),
            }

        bot = self.bots[bot_id]
        requested = {
            "bot_id": bot_id,
            "task": task.get("task", ""),
            "target": task.get("target", ""),
            "operator_scope": task.get("operator_scope", "dry-run"),
            "time": utc_now(),
        }
        task_id = receipt_hash(requested)[:24]
        receipt = {
            "schema": "nova.organism.task_receipt.v1",
            "status": "accepted",
            "task_id": task_id,
            "bot": {
                "id": bot_id,
                "name": bot.get("name"),
                "house": bot.get("house"),
                "role": bot.get("role"),
            },
            "request": requested,
            "proof_gates": bot.get("proof_gates", []),
            "execution_mode": "receipt_only_no_external_code_execution",
            "next_gate": "persist_receipt_and_bind_real_tool_execution",
        }
        receipt["receipt_hash"] = receipt_hash(receipt)
        return 202, receipt


class Handler(BaseHTTPRequestHandler):
    state: OrganismState

    def log_message(self, format: str, *args: object) -> None:  # noqa: A003
        print(f"[{utc_now()}] {self.address_string()} {format % args}")

    def send_json(self, status: int, payload: dict[str, Any]) -> None:
        body = json.dumps(payload, indent=2, sort_keys=True).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def read_json_body(self) -> dict[str, Any]:
        length = int(self.headers.get("Content-Length", "0") or "0")
        if length <= 0:
            return {}
        if length > 1_000_000:
            raise ValueError("request_body_too_large")
        raw = self.rfile.read(length)
        return json.loads(raw.decode("utf-8"))

    def do_GET(self) -> None:  # noqa: N802
        path = urlparse(self.path).path
        if path == "/health":
            self.send_json(200, self.state.health())
        elif path == "/registry":
            self.send_json(200, self.state.registry)
        elif path == "/tools":
            self.send_json(200, {"tools": self.state.manifest.get("tools", [])})
        elif path == "/lineages":
            self.send_json(200, self.state.lineages.list_lineages())
        elif path == "/lineage-agents":
            self.send_json(200, self.state.lineages.list_agents())
        elif path.startswith("/lineage-receipts/"):
            agent_id = path.removeprefix("/lineage-receipts/").strip("/")
            status, payload = self.state.lineages.receipts_for_agent(agent_id)
            self.send_json(status, payload)
        elif path.startswith("/lineage-agents/"):
            agent_id = path.removeprefix("/lineage-agents/").strip("/")
            status, payload = self.state.lineages.get_agent(agent_id)
            self.send_json(status, payload)
        elif path.startswith("/bots/"):
            bot_id = path.removeprefix("/bots/").strip("/")
            status, payload = self.state.describe_bot(bot_id)
            self.send_json(status, payload)
        else:
            self.send_json(
                404,
                {
                    "status": "not_found",
                    "paths": [
                        "/health",
                        "/registry",
                        "/tools",
                        "/bots/{bot_id}",
                        "/lineages",
                        "/lineage-agents",
                        "/lineage-agents/{agent_id}",
                        "/lineage-receipts/{agent_id}",
                        "/tasks",
                        "/route",
                        "/readiness",
                        "/lineage-agents",
                        "/lineage-transition",
                        "/lineage-checkpoint",
                        "/lineage-resurrect",
                        "/lineage-authorize",
                    "/lineage-grant",
                    "/lineage-revoke",
                    ],
                },
            )

    def do_POST(self) -> None:  # noqa: N802
        path = urlparse(self.path).path
        try:
            body = self.read_json_body()
        except json.JSONDecodeError as exc:
            self.send_json(
                400,
                {"status": "rejected", "reason": "invalid_json", "detail": str(exc)},
            )
            return
        except ValueError as exc:
            self.send_json(413, {"status": "rejected", "reason": str(exc)})
            return

        if path == "/tasks":
            status, payload = self.state.create_task_receipt(body)
        elif path == "/route":
            status, payload = self.state.route_plan(body)
        elif path == "/readiness":
            status, payload = self.state.readiness_report(body)
        elif path == "/lineage-agents":
            status, payload = self.state.lineages.instantiate(body)
        elif path == "/lineage-transition":
            status, payload = self.state.lineages.transition(body)
        elif path == "/lineage-checkpoint":
            status, payload = self.state.lineages.checkpoint(body)
        elif path == "/lineage-resurrect":
            status, payload = self.state.lineages.resurrect(body)
        elif path == "/lineage-authorize":
            status, payload = self.state.lineages.authorize(body)
        elif path == "/lineage-grant":
            status, payload = self.state.lineages.grant_capability(body)
        elif path == "/lineage-revoke":
            status, payload = self.state.lineages.revoke_capability(body)
        else:
            status, payload = 404, {
                "status": "not_found",
                "paths": [
                    "/tasks",
                    "/route",
                    "/readiness",
                    "/lineage-agents",
                    "/lineage-transition",
                    "/lineage-checkpoint",
                    "/lineage-resurrect",
                    "/lineage-authorize",
                ],
            }
        self.send_json(status, payload)


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Run the NOVA Organism Bots MCP development server"
    )
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8766)
    args = parser.parse_args()

    Handler.state = OrganismState()
    server = ThreadingHTTPServer((args.host, args.port), Handler)
    print(f"NOVA Organism Bots MCP server listening on http://{args.host}:{args.port}")
    print(
        "Lineage runtime enabled; arbitrary host execution remains outside this service."
    )
    server.serve_forever()


if __name__ == "__main__":
    main()
