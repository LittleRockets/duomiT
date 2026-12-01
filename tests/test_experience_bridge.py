import unittest

from duomit.experience_bridge import (
    record_verified_workflow_outcome,
    sync_draft_experience_signals,
)
from duomit.experience_port import ReferenceExperienceStore


class ExperienceBridgeTests(unittest.TestCase):
    def setUp(self):
        self.store = ReferenceExperienceStore()
        self.addCleanup(self.store.close)

    def test_rework_never_creates_candidate_while_approved_verification_does(self):
        reworked = record_verified_workflow_outcome(
            self.store,
            organization_id="org-1",
            workflow_id="wf-1",
            task_id="task-1",
            decision="rework",
            note="缺少回滚步骤",
        )
        self.assertFalse(reworked["verified_success"])
        self.assertIsNone(reworked["candidate_experience_id"])
        self.assertEqual(self.store.list_experiences("org-1", "workflow"), [])

        approved = record_verified_workflow_outcome(
            self.store,
            organization_id="org-1",
            workflow_id="wf-1",
            task_id="task-1",
            decision="approve",
            result_summary="已补齐回滚步骤并通过演练",
            edit_diff={"added_nodes": ["rollback_check"]},
        )
        self.assertTrue(approved["verified_success"])
        self.assertIsNotNone(approved["candidate_experience_id"])
        records = self.store.list_experiences("org-1", "workflow")
        self.assertEqual((len(records), records[0]["state"]), (1, "candidate"))
        self.assertEqual(records[0]["delta"]["edit_diff"]["added_nodes"], ["rollback_check"])

    def test_sync_draft_experience_signals_is_idempotent(self):
        signals = [{
            "draft_id": "draft-101",
            "workflow_id": "wf-101",
            "mode": "manual",
            "node_count": 3,
            "edit_diff": {"is_from_scratch": True, "added_nodes": ["s1", "s2", "s3"]},
        }]
        first = sync_draft_experience_signals(
            self.store, organization_id="org-1", signals=signals
        )
        second = sync_draft_experience_signals(
            self.store, organization_id="org-1", signals=signals
        )
        self.assertEqual((first["ingested_count"], first["skipped_count"]), (1, 0))
        self.assertEqual((second["ingested_count"], second["skipped_count"]), (0, 1))
        self.assertEqual(len(self.store.list_experiences("org-1", "workflow")), 1)


if __name__ == "__main__":
    unittest.main()
