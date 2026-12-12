from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from runtime.lineages import LineageRuntime


class LineageRuntimeTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.db = Path(self.tmp.name) / "lineages.sqlite3"
        self.runtime = LineageRuntime(db_path=self.db)

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def create_agent(self, traits=None, capabilities=None, agent_id="agt-test"):
        return self.runtime.instantiate({
            "agent_id": agent_id,
            "traits": traits or ["undead", "ninja"],
            "body": "browser",
            "memory_anchor": "pixel://test",
            "capabilities": capabilities or ["host.click", "read.public"],
        })

    def test_unknown_lineage_is_rejected(self):
        status, payload = self.runtime.instantiate({"traits": ["unknown"]})
        self.assertEqual(status, 400)
        self.assertEqual(payload["reason"], "unknown_lineage_traits")

    def test_agent_is_persisted_across_runtime_restart(self):
        status, created = self.create_agent()
        self.assertEqual(status, 201)
        restarted = LineageRuntime(db_path=self.db)
        status, found = restarted.get_agent(created["agent"]["agent_id"])
        self.assertEqual(status, 200)
        self.assertEqual(found["agent"]["traits"], ["undead", "ninja"])

    def test_degraded_state_revokes_privileged_capability(self):
        self.create_agent()
        status, changed = self.runtime.transition({
            "agent_id": "agt-test",
            "target_state": "degraded",
            "reason": "fault injection",
        })
        self.assertEqual(status, 200)
        self.assertNotIn("host.click", changed["agent"]["capabilities"])
        self.assertIn("read.public", changed["agent"]["capabilities"])
        self.assertIn("host.click", changed["receipt"]["detail"]["revoked_capabilities"])

    def test_degraded_agent_cannot_authorize_privileged_action(self):
        self.create_agent()
        self.runtime.transition({"agent_id": "agt-test", "target_state": "degraded"})
        status, decision = self.runtime.authorize({
            "agent_id": "agt-test",
            "capability": "host.click",
        })
        self.assertEqual(status, 403)
        self.assertEqual(decision["status"], "denied")

    def test_resurrection_requires_supported_lineage(self):
        self.create_agent(traits=["ninja"])
        self.runtime.transition({"agent_id": "agt-test", "target_state": "terminated"})
        status, payload = self.runtime.resurrect({"agent_id": "agt-test"})
        self.assertEqual(status, 409)
        self.assertEqual(payload["reason"], "lineage_not_resurrectable")

    def test_undead_resurrection_increments_generation(self):
        self.create_agent(traits=["undead"])
        self.runtime.transition({"agent_id": "agt-test", "target_state": "terminated"})
        status, payload = self.runtime.resurrect({"agent_id": "agt-test"})
        self.assertEqual(status, 200)
        self.assertEqual(payload["agent"]["generation"], 2)
        self.assertEqual(payload["agent"]["state"], "active")

    def test_resurrection_never_restores_authority_implicitly(self):
        self.create_agent(traits=["undead"], capabilities=["host.click"])
        self.runtime.transition({"agent_id": "agt-test", "target_state": "terminated"})
        _, payload = self.runtime.resurrect({"agent_id": "agt-test"})
        self.assertEqual(payload["agent"]["capabilities"], [])
        status, decision = self.runtime.authorize({
            "agent_id": "agt-test",
            "capability": "host.click",
        })
        self.assertEqual(status, 403)
        self.assertEqual(decision["reason"], "capability_not_granted")

    def test_explicit_grant_restores_named_capability_only(self):
        self.create_agent(traits=["undead"], capabilities=["host.click", "host.shell"])
        self.runtime.transition({"agent_id": "agt-test", "target_state": "terminated"})
        self.runtime.resurrect({"agent_id": "agt-test"})
        status, payload = self.runtime.grant_capability({
            "agent_id": "agt-test",
            "capability": "host.click",
        })
        self.assertEqual(status, 200)
        self.assertEqual(payload["agent"]["capabilities"], ["host.click"])
        status, allowed = self.runtime.authorize({
            "agent_id": "agt-test",
            "capability": "host.click",
        })
        self.assertEqual(status, 200)
        self.assertEqual(allowed["status"], "allowed")
        status, denied = self.runtime.authorize({
            "agent_id": "agt-test",
            "capability": "host.shell",
        })
        self.assertEqual(status, 403)
        self.assertEqual(denied["status"], "denied")

    def test_receipts_form_hash_chain(self):
        self.create_agent()
        self.runtime.transition({"agent_id": "agt-test", "target_state": "dormant"})
        self.runtime.resurrect({"agent_id": "agt-test"})
        status, payload = self.runtime.receipts_for_agent("agt-test")
        self.assertEqual(status, 200)
        receipts = payload["receipts"]
        self.assertGreaterEqual(len(receipts), 3)
        for previous, current in zip(receipts, receipts[1:]):
            self.assertEqual(current["previous_receipt_hash"], previous["receipt_hash"])

    def test_checkpoint_has_stable_identifier_and_snapshot_hash(self):
        self.create_agent()
        status, payload = self.runtime.checkpoint({"agent_id": "agt-test"})
        self.assertEqual(status, 200)
        self.assertEqual(len(payload["checkpoint"]["checkpoint_id"]), 24)
        self.assertEqual(len(payload["receipt"]["detail"]["snapshot_hash"]), 64)

    def test_duplicate_agent_id_is_rejected(self):
        self.create_agent()
        status, payload = self.create_agent()
        self.assertEqual(status, 409)
        self.assertEqual(payload["reason"], "agent_id_exists")

    def test_capability_grant_blocked_when_not_active(self):
        self.create_agent()
        self.runtime.transition({"agent_id": "agt-test", "target_state": "dormant"})
        status, payload = self.runtime.grant_capability({
            "agent_id": "agt-test",
            "capability": "host.click",
        })
        self.assertEqual(status, 409)
        self.assertEqual(payload["reason"], "agent_state_blocks_grant")

    def test_capability_revoke_is_durable(self):
        self.create_agent(capabilities=["host.click", "read.public"])
        status, _ = self.runtime.revoke_capability({
            "agent_id": "agt-test",
            "capability": "host.click",
        })
        self.assertEqual(status, 200)
        restarted = LineageRuntime(db_path=self.db)
        _, found = restarted.get_agent("agt-test")
        self.assertEqual(found["agent"]["capabilities"], ["read.public"])

    def test_list_agents_reads_persistent_state(self):
        self.create_agent(agent_id="agt-a")
        self.create_agent(agent_id="agt-b")
        restarted = LineageRuntime(db_path=self.db)
        payload = restarted.list_agents()
        ids = {item["agent_id"] for item in payload["agents"]}
        self.assertEqual(ids, {"agt-a", "agt-b"})


if __name__ == "__main__":
    unittest.main()
