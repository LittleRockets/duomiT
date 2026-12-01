from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
import tempfile
import unittest

from duomit.access_control import OrganizationAccessStore
from duomit.execution_sandbox import (
    DockerSandboxAdapter,
    ExecutionGrantStore,
    IsolatedDirectorySandboxAdapter,
    run_sandbox_adapter_conformance,
)
from duomit.experience_port import ReferenceExperienceStore
from duomit.tool_catalog import create_default_tool_catalog
from duomit.workflow_governance import GovernanceActor, WorkflowGovernanceStore
from duomit.workflow_lifecycle import WorkflowActor, WorkflowLifecycleStore
from duomit.workflow_orchestrator import (
    execute_task_with_capabilities,
    verify_and_handoff_downstream,
)


class RectificationR1R2Tests(unittest.TestCase):
    def setUp(self):
        root = Path(__file__).resolve().parents[1] / "build" / "tmp"
        root.mkdir(parents=True, exist_ok=True)
        self.temp = tempfile.TemporaryDirectory(dir=root)
        self.addCleanup(self.temp.cleanup)
        self.now = datetime(2026, 12, 1, 16, 0, tzinfo=timezone.utc)
        self.db = Path(self.temp.name) / "r1r2.sqlite3"
        self.access = OrganizationAccessStore(self.db, clock=lambda: self.now)
        self.addCleanup(self.access.close)
        self.owner = self.access.bootstrap_owner(
            deployment_id="dep-r1", organization_id="org-r1",
            organization_name="智能硬件公司", login_name="boss@example.com",
            display_name="张总", password="Owner-password-2026",
        )
        owner_token = self.access.login(
            organization_id="org-r1", login_name="boss@example.com",
            password="Owner-password-2026",
        ).access_token
        self.designer = self.access.create_member(
            owner_token, login_name="designer1@example.com",
            display_name="员工1（工业设计）", password="Designer-password-2026",
        )
        self.buyer = self.access.create_member(
            owner_token, login_name="buyer1@example.com",
            display_name="采购专员", password="Buyer-password-2026",
        )
        self.workflow = WorkflowLifecycleStore(
            self.db, clock=lambda: self.now,
            membership_resolver=self.access.is_active_membership,
            membership_projector=self.access.membership_reference,
        )
        self.addCleanup(self.workflow.close)
        self.governance = WorkflowGovernanceStore(
            self.db, clock=lambda: self.now,
            membership_resolver=self.access.is_active_membership,
            membership_projector=self.access.membership_reference,
        )
        self.addCleanup(self.governance.close)
        self.grants = ExecutionGrantStore(
            self.db, clock=lambda: self.now,
            membership_resolver=self.access.is_active_membership,
        )
        self.addCleanup(self.grants.close)
        self.experience = ReferenceExperienceStore(self.db, clock=lambda: self.now)
        self.addCleanup(self.experience.close)
        self.tools = create_default_tool_catalog()

    def test_end_to_end_design_controller_produces_real_artifacts_hands_off_to_procurement_and_learns(self):
        owner_gov = GovernanceActor("org-r1", self.owner.principal_id, self.owner.membership_id, True)
        design_unit = self.governance.create_unit(
            owner_gov, name="设计部A", lead_membership_id=self.owner.membership_id,
            member_membership_ids=(self.designer.membership_id,),
        )
        proc_unit = self.governance.create_unit(
            owner_gov, name="采购部", lead_membership_id=self.owner.membership_id,
            member_membership_ids=(self.buyer.membership_id,),
        )

        owner_wf = WorkflowActor("org-r1", self.owner.principal_id, self.owner.membership_id, True)
        designer_wf = WorkflowActor("org-r1", self.designer.principal_id, self.designer.membership_id)
        buyer_wf = WorkflowActor("org-r1", self.buyer.principal_id, self.buyer.membership_id)

        # 1. Leader assigns "设计一个手柄" to Employee 1 in Design Dept A.
        design_task = self.workflow.start_workflow(
            owner_wf, title="设计一个手柄", objective="完成人体工学游戏手柄设计并输出可打样图纸",
            first_task_title="调研、建模并输出手柄图纸", expected_result="调研报告、CAD参数化模型、BOM与交付包",
            assignee_membership_id=self.designer.membership_id, unit_id=design_unit["unit_id"],
        )

        # 2. Missing constraints -> NeedDomain requests clarification instead of blind execution.
        sandbox = IsolatedDirectorySandboxAdapter(base_dir=Path(self.temp.name) / "sb")
        clarify = execute_task_with_capabilities(
            workflow_store=self.workflow, grant_store=self.grants,
            tool_catalog=self.tools, sandbox_adapter=sandbox,
            experience_port=self.experience,
            issuer_membership_id=self.owner.membership_id,
            actor=designer_wf, task_id=design_task.task_id, expected_revision=1,
            goal="设计一个手柄", constraints=[],
            tool_ids=["skill/market_research@1"],
        )
        self.assertEqual(clarify["status"], "needs_clarification")

        # 3. With constraints -> Need + Workflow + Grant + Research Skill + CAD/SolidWorks MCP + Packager!
        executed = execute_task_with_capabilities(
            workflow_store=self.workflow, grant_store=self.grants,
            tool_catalog=self.tools, sandbox_adapter=sandbox,
            experience_port=self.experience,
            issuer_membership_id=self.owner.membership_id,
            actor=designer_wf, task_id=design_task.task_id, expected_revision=1,
            goal="设计一个手柄",
            constraints=["人体工学握持", "单套BOM成本<=80元", "输出CAD参数化脚本与BOM"],
            tool_ids=[
                "skill/market_research@1",
                "mcp/cad_solidworks@1",
                "skill/doc_packager@1",
            ],
        )
        self.assertEqual(executed["status"], "submitted")
        self.assertEqual(executed["workflow_task"]["state"], "submitted")
        self.assertTrue(executed["receipt"]["temp_cleaned"])
        self.assertEqual(len(executed["artifacts"]), 4)
        stored_artifacts = self.workflow.list_task_artifacts(owner_wf, task_id=design_task.task_id)
        self.assertEqual(len(stored_artifacts), 4)
        self.assertTrue(any("BOM" in a["title"] for a in stored_artifacts))

        # 4. Leader independently verifies & triggers downstream Procurement Workflow for vendor customization!
        verified = verify_and_handoff_downstream(
            workflow_store=self.workflow,
            experience_port=self.experience,
            verifier_actor=owner_wf,
            task_id=design_task.task_id,
            expected_revision=executed["workflow_task"]["revision"],
            decision="approve",
            note="图纸与BOM验收通过，转采购部找厂家打样定制",
            downstream_handoff={
                "unit_id": proc_unit["unit_id"],
                "title": "手柄厂家打样定制",
                "objective": "根据设计部已验收图纸对接厂家报价与打样",
                "first_task_title": "向合格厂家发起打样询价",
                "expected_result": "三家厂家报价单与打样排期",
                "assignee_membership_id": self.buyer.membership_id,
            },
        )
        self.assertEqual(verified["workflow_task"]["state"], "completed")
        self.assertIsNotNone(verified["experience_candidate_id"])
        self.assertIsNotNone(verified["downstream_workflow_task"])

        # Buyer now sees the downstream procurement task with verified upstream artifact digests!
        buyer_wb = self.workflow.workbench(buyer_wf)
        self.assertEqual(buyer_wb["summary"]["pending_decisions"], 1)
        self.assertEqual(buyer_wb["tasks"][0]["workflow_title"], "手柄厂家打样定制")

        # Experience candidate is recorded in workflow domain!
        exps = self.experience.list_experiences("org-r1", "workflow", state="candidate")
        self.assertEqual(len(exps), 1)

    def test_docker_oci_sandbox_adapter_passes_conformance_and_enforces_hardened_flags(self):
        recorded_cmds: list[list[str]] = []

        def fake_oci_runner(cmd, timeout=60):
            recorded_cmds.append(list(cmd))
            return SimpleNamespace(returncode=0, stdout="", stderr="")

        docker_adapter = DockerSandboxAdapter(
            image="alpine:3.20",
            base_dir=Path(self.temp.name) / "oci",
            runner=fake_oci_runner,
        )
        report = run_sandbox_adapter_conformance(docker_adapter, clock=lambda: self.now)
        self.assertTrue(report["conformance_passed"])
        self.assertTrue(recorded_cmds)
        cmd = recorded_cmds[0]
        self.assertIn("--rm", cmd)
        self.assertIn("--read-only", cmd)
        self.assertIn("--cap-drop=ALL", cmd)
        self.assertIn("--security-opt=no-new-privileges:true", cmd)
        self.assertIn("--network=none", cmd)
        self.assertTrue(any(arg.endswith(":/workspace/inputs:ro") for arg in cmd))
        self.assertFalse(docker_adapter.last_temp_dir.exists())


if __name__ == "__main__":
    unittest.main()
