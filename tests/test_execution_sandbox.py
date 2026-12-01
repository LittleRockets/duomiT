from datetime import datetime, timedelta, timezone
from pathlib import Path
import tempfile
import unittest

from duomit.access_control import OrganizationAccessStore
from duomit.capability_domains import CapabilityInvocation
from duomit.errors import DuomitError
from duomit.execution_sandbox import (
    ExecutionGrantStore,
    IsolatedDirectorySandboxAdapter,
    SandboxExecutionPlan,
    SandboxRunDomain,
    SimulatedSandboxAdapter,
    run_sandbox_adapter_conformance,
)


class ExecutionSandboxP5Tests(unittest.TestCase):
    def setUp(self):
        root = Path(__file__).resolve().parents[1] / "build" / "tmp"
        root.mkdir(parents=True, exist_ok=True)
        self.temp = tempfile.TemporaryDirectory(dir=root)
        self.addCleanup(self.temp.cleanup)
        self.now = datetime(2026, 12, 1, 15, 0, tzinfo=timezone.utc)
        self.db = Path(self.temp.name) / "p5.sqlite3"
        self.access = OrganizationAccessStore(self.db, clock=lambda: self.now)
        self.addCleanup(self.access.close)
        self.owner = self.access.bootstrap_owner(
            deployment_id="dep-1", organization_id="org-1",
            organization_name="Example", login_name="owner@example.com",
            display_name="Owner", password="Owner-password-2026",
        )
        self.owner_grant = self.access.login(
            organization_id="org-1", login_name="owner@example.com",
            password="Owner-password-2026",
        )
        self.member = self.access.create_member(
            self.owner_grant.access_token, login_name="member@example.com",
            display_name="Member", password="Member-password-2026",
        )
        self.store = ExecutionGrantStore(
            self.db, clock=lambda: self.now,
            membership_resolver=self.access.is_active_membership,
        )
        self.addCleanup(self.store.close)

    def test_simulated_and_isolated_directory_adapters_pass_identical_conformance_suite(self):
        sim_report = run_sandbox_adapter_conformance(
            SimulatedSandboxAdapter(), clock=lambda: self.now
        )
        iso = IsolatedDirectorySandboxAdapter(base_dir=Path(self.temp.name) / "sandboxes")
        iso_report = run_sandbox_adapter_conformance(iso, clock=lambda: self.now)
        self.assertTrue(sim_report["conformance_passed"])
        self.assertTrue(iso_report["conformance_passed"])
        # Ephemeral directory MUST be completely cleaned up after exit.
        self.assertIsNotNone(iso.last_temp_dir)
        self.assertFalse(iso.last_temp_dir.exists())

    def test_session_or_membership_credentials_cannot_be_injected_into_sandbox(self):
        for bad_secret in ("duomit_access", "access_token_prod", "csrf_token", "access_session"):
            with self.assertRaises(DuomitError) as err:
                self.store.issue_grant(
                    organization_id="org-1", workflow_id="wf-1", task_id="t-1",
                    issued_by_membership_id=self.owner.membership_id,
                    subject_membership_id=self.member.membership_id,
                    idempotency_key=f"idem-{bad_secret}",
                    allowed_secret_names=(bad_secret,),
                )
            self.assertEqual(err.exception.code, "FORBIDDEN_CREDENTIAL_INJECTION")

    def test_membership_suspension_immediately_invalidates_unstarted_grant(self):
        grant = self.store.issue_grant(
            organization_id="org-1", workflow_id="wf-1", task_id="t-1",
            issued_by_membership_id=self.owner.membership_id,
            subject_membership_id=self.member.membership_id,
            idempotency_key="idem-suspend",
        )
        self.access.set_membership_state(
            self.owner_grant.access_token, self.member.membership_id, "suspended"
        )
        with self.assertRaises(DuomitError) as err:
            self.store.execute_grant(
                "org-1", grant.grant_id, SandboxExecutionPlan(),
                adapter=SimulatedSandboxAdapter(),
            )
        self.assertEqual(err.exception.code, "GRANT_INVALID")
        audit = self.store.get_receipts_and_audit("org-1", grant.grant_id)
        self.assertEqual(audit["grant"]["state"], "revoked")
        self.assertIn("grant.invalidated_by_membership",
                      [e["event_type"] for e in audit["audit_events"]])

    def test_expired_grant_and_unsafe_output_path_are_rejected(self):
        grant = self.store.issue_grant(
            organization_id="org-1", workflow_id="wf-1", task_id="t-exp",
            issued_by_membership_id=self.owner.membership_id,
            subject_membership_id=self.member.membership_id,
            idempotency_key="idem-exp", valid_seconds=30,
        )
        self.now += timedelta(seconds=60)
        with self.assertRaises(DuomitError) as err:
            self.store.execute_grant(
                "org-1", grant.grant_id, SandboxExecutionPlan(),
                adapter=SimulatedSandboxAdapter(),
            )
        self.assertEqual(err.exception.code, "GRANT_INVALID")

        grant2 = self.store.issue_grant(
            organization_id="org-1", workflow_id="wf-1", task_id="t-path",
            issued_by_membership_id=self.owner.membership_id,
            subject_membership_id=self.member.membership_id,
            idempotency_key="idem-path",
        )
        with self.assertRaises(DuomitError) as err:
            self.store.execute_grant(
                "org-1", grant2.grant_id,
                SandboxExecutionPlan(output_files={"../escape.txt": "bad"}),
                adapter=IsolatedDirectorySandboxAdapter(base_dir=Path(self.temp.name) / "sb"),
            )
        self.assertEqual(err.exception.code, "SANDBOX_POLICY_VIOLATION")

    def test_receipt_lost_side_effect_blocks_blind_retry_until_reconciled_and_deduplicates(self):
        adapter = SimulatedSandboxAdapter()
        g1 = self.store.issue_grant(
            organization_id="org-1", workflow_id="wf-1", task_id="t-se-1",
            issued_by_membership_id=self.owner.membership_id,
            subject_membership_id=self.member.membership_id,
            idempotency_key="idem-external-payment-42", max_side_effects=1,
        )
        plan = SandboxExecutionPlan(
            side_effects=({"effect_key": "pay", "target": "erp", "action": "post"},),
            simulated_receipt_lost=True,
        )
        r1 = self.store.execute_grant("org-1", g1.grant_id, plan, adapter=adapter)
        self.assertEqual(r1.status, "reconciliation_required")

        # Issuing a second grant with the same idempotency_key MUST block blind retry!
        g2 = self.store.issue_grant(
            organization_id="org-1", workflow_id="wf-1", task_id="t-se-1",
            issued_by_membership_id=self.owner.membership_id,
            subject_membership_id=self.member.membership_id,
            idempotency_key="idem-external-payment-42", max_side_effects=1,
        )
        with self.assertRaises(DuomitError) as err:
            self.store.execute_grant(
                "org-1", g2.grant_id,
                SandboxExecutionPlan(
                    side_effects=({"effect_key": "pay", "target": "erp", "action": "post"},)
                ),
                adapter=adapter,
            )
        self.assertEqual(err.exception.code, "CONFLICT")

        # Reconcile confirming external effect committed -> subsequent duplicate is safely skipped.
        reconciled = self.store.reconcile_grant(
            "org-1", g1.grant_id, external_committed=True, note="Confirmed on ERP ledger"
        )
        self.assertEqual(reconciled.state, "completed")
        r_dup = self.store.execute_grant(
            "org-1", g2.grant_id,
            SandboxExecutionPlan(
                side_effects=({"effect_key": "pay", "target": "erp", "action": "post"},)
            ),
            adapter=adapter,
        )
        self.assertEqual((r_dup.status, r_dup.side_effect_status),
                         ("succeeded", "duplicate_skipped"))

    def test_sandbox_run_domain_executes_grant_and_emits_verified_receipt(self):
        iso = IsolatedDirectorySandboxAdapter(base_dir=Path(self.temp.name) / "domain-sb")
        run_domain = SandboxRunDomain(self.store, iso)
        grant = self.store.issue_grant(
            organization_id="org-1", workflow_id="wf-dom", task_id="t-dom",
            issued_by_membership_id=self.owner.membership_id,
            subject_membership_id=self.member.membership_id,
            idempotency_key="idem-dom-1", allowed_artifact_ids=("art-spec",),
        )
        res = run_domain.invoke(CapabilityInvocation(
            organization_id="org-1", workflow_id="wf-dom", step_id="run-1",
            capability_id="run/execute@1",
            payload={
                "goal": "沙盒构建输出",
                "grant_id": grant.grant_id,
                "artifact_reads": ["art-spec"],
                "artifacts": {"art-spec": "spec-v1"},
                "output_files": {"summary.txt": "ok"},
            },
        ))
        self.assertEqual(res.status, "succeeded")
        self.assertTrue(res.output["receipt"]["temp_cleaned"])
        self.assertFalse(iso.last_temp_dir.exists())


if __name__ == "__main__":
    unittest.main()
