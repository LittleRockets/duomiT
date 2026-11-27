from datetime import datetime, timedelta, timezone
from pathlib import Path
import tempfile
import unittest

from duomit.access_control import OrganizationAccessStore
from duomit.errors import DuomitError
from duomit.workflow_governance import GovernanceActor, WorkflowGovernanceStore
from duomit.workflow_lifecycle import WorkflowActor, WorkflowLifecycleStore


class WorkflowGovernanceTests(unittest.TestCase):
    def setUp(self):
        root = Path(__file__).resolve().parents[1] / "build" / "tmp"
        root.mkdir(parents=True, exist_ok=True)
        self.temp = tempfile.TemporaryDirectory(dir=root)
        self.addCleanup(self.temp.cleanup)
        self.database = Path(self.temp.name) / "governance.sqlite3"
        self.now = datetime(2026, 11, 27, 7, 0, tzinfo=timezone.utc)
        self.access = OrganizationAccessStore(self.database, clock=lambda: self.now)
        self.addCleanup(self.access.close)
        owner = self.access.bootstrap_owner(
            deployment_id="deployment-one",
            organization_id="organization-one",
            organization_name="Example Organization",
            login_name="owner@example.com",
            display_name="Owner",
            password="Owner-password-2026",
        )
        self.owner_grant = self.access.login(
            organization_id="organization-one", login_name="owner@example.com",
            password="Owner-password-2026",
        )
        member = self.access.create_member(
            self.owner_grant.access_token, login_name="member@example.com",
            display_name="Member", password="Member-password-2026",
        )
        second = self.access.create_member(
            self.owner_grant.access_token, login_name="second@example.com",
            display_name="Second", password="Second-password-2026",
        )
        self.workflow = WorkflowLifecycleStore(
            self.database, clock=lambda: self.now,
            membership_resolver=self.access.is_active_membership,
            membership_projector=self.access.membership_reference,
        )
        self.addCleanup(self.workflow.close)
        self.governance = WorkflowGovernanceStore(
            self.database, clock=lambda: self.now,
            membership_resolver=self.access.is_active_membership,
            membership_projector=self.access.membership_reference,
        )
        self.addCleanup(self.governance.close)
        self.owner = GovernanceActor(
            "organization-one", owner.principal_id, owner.membership_id, True
        )
        self.member = GovernanceActor(
            "organization-one", member.principal_id, member.membership_id
        )
        self.second = GovernanceActor(
            "organization-one", second.principal_id, second.membership_id
        )
        self.unit = self.governance.create_unit(
            self.owner, name="客户交付", lead_membership_id=self.owner.membership_id,
            member_membership_ids=(self.member.membership_id,),
        )

    def create_draft(self):
        return self.governance.create_draft(
            self.member, unit_id=self.unit["unit_id"], title="客户上线准备",
            objective="形成可验收的上线准备包", first_task_title="整理上线清单",
            expected_result="覆盖负责人和验收条件的完整清单",
            first_assignee_membership_id=self.member.membership_id, mode="manual",
        )

    def instantiate(self, draft):
        task = self.workflow.start_workflow(
            WorkflowActor(
                self.owner.organization_id, self.owner.principal_id,
                self.owner.membership_id, True,
            ),
            title=draft.title, objective=draft.objective,
            first_task_title=draft.first_task_title,
            expected_result=draft.expected_result,
            assignee_membership_id=draft.first_assignee_membership_id,
            source_draft_id=draft.draft_id,
        )
        return task.workflow_id

    def assertCode(self, code, function, **kwargs):
        with self.assertRaises(DuomitError) as error:
            function(**kwargs)
        self.assertEqual(error.exception.code, code)

    def test_member_submits_and_independent_unit_lead_approves_into_workflow(self):
        draft = self.create_draft()
        self.assertEqual(draft.state, "editing")
        submitted = self.governance.submit_draft(
            self.member, draft_id=draft.draft_id, expected_revision=1
        )
        self.assertEqual((submitted.state, submitted.revision), ("submitted", 2))
        owner_dashboard = self.governance.dashboard(self.owner)
        self.assertEqual(owner_dashboard["summary"]["awaiting_my_review"], 1)
        self.assertEqual(owner_dashboard["reviews"][0]["author_display_name"], "Member")

        self.now += timedelta(minutes=5)
        approved = self.governance.review_draft(
            self.owner, draft_id=draft.draft_id, expected_revision=2,
            decision="approve", note="目标和验收条件清晰", instantiate=self.instantiate,
        )
        self.assertEqual((approved.state, approved.revision), ("instantiated", 4))
        self.assertTrue(approved.workflow_id)
        workbench = self.workflow.workbench(WorkflowActor(
            self.member.organization_id, self.member.principal_id,
            self.member.membership_id,
        ))
        self.assertEqual(workbench["summary"]["pending_decisions"], 1)
        self.assertEqual(workbench["tasks"][0]["workflow_id"], approved.workflow_id)
        events = self.governance.list_events(
            self.member, stream_type="draft", stream_id=draft.draft_id
        )
        self.assertEqual([event["event_type"] for event in events], [
            "workflow.draft_created", "workflow.draft_submitted",
            "workflow.draft_approved", "workflow.draft_instantiated",
        ])

    def test_returned_draft_can_be_revised_resubmitted_and_rejected(self):
        draft = self.create_draft()
        submitted = self.governance.submit_draft(
            self.member, draft_id=draft.draft_id, expected_revision=1
        )
        returned = self.governance.review_draft(
            self.owner, draft_id=draft.draft_id, expected_revision=submitted.revision,
            decision="request_changes", note="补充上线回滚条件",
        )
        self.assertEqual(returned.state, "changes_requested")
        revised = self.governance.update_draft(
            self.member, draft_id=draft.draft_id, expected_revision=returned.revision,
            title=draft.title, objective="形成含回滚条件的上线准备包",
            first_task_title=draft.first_task_title,
            expected_result="完整清单和回滚条件",
            first_assignee_membership_id=self.member.membership_id,
            mode="ai_assisted",
        )
        self.assertEqual((revised.state, revised.mode), ("editing", "ai_assisted"))
        submitted_again = self.governance.submit_draft(
            self.member, draft_id=draft.draft_id, expected_revision=revised.revision
        )
        rejected = self.governance.review_draft(
            self.owner, draft_id=draft.draft_id,
            expected_revision=submitted_again.revision,
            decision="reject", note="目标已被另一个项目覆盖",
        )
        self.assertEqual((rejected.state, rejected.review_note),
                         ("rejected", "目标已被另一个项目覆盖"))

    def test_draft_author_cannot_review_own_submission(self):
        unit = self.governance.create_unit(
            self.owner, name="研发", lead_membership_id=self.member.membership_id,
            member_membership_ids=(),
        )
        draft = self.governance.create_draft(
            self.member, unit_id=unit["unit_id"], title="技术升级",
            objective="完成升级", first_task_title="验证兼容性",
            expected_result="兼容性报告",
            first_assignee_membership_id=self.member.membership_id, mode="manual",
        )
        submitted = self.governance.submit_draft(
            self.member, draft_id=draft.draft_id, expected_revision=1
        )
        self.assertCode(
            "FORBIDDEN", self.governance.review_draft, actor=self.member,
            draft_id=draft.draft_id, expected_revision=submitted.revision,
            decision="approve", note=None, instantiate=self.instantiate,
        )

    def test_unit_scope_prevents_unrelated_member_from_creating_or_reviewing(self):
        self.assertCode(
            "FORBIDDEN", self.governance.create_draft, actor=self.second,
            unit_id=self.unit["unit_id"], title="Out of scope", objective="No",
            first_task_title="No", expected_result="No",
            first_assignee_membership_id=self.member.membership_id, mode="manual",
        )
        submitted = self.governance.submit_draft(
            self.member, draft_id=self.create_draft().draft_id, expected_revision=1
        )
        self.assertCode(
            "FORBIDDEN", self.governance.review_draft, actor=self.second,
            draft_id=submitted.draft_id, expected_revision=submitted.revision,
            decision="reject", note="No access",
        )
        self.assertEqual(self.governance.dashboard(self.second)["units"], [])

    def test_non_owner_cannot_create_organization_unit(self):
        self.assertCode(
            "FORBIDDEN", self.governance.create_unit, actor=self.member,
            name="Unauthorized", lead_membership_id=self.member.membership_id,
        )

    def test_approved_draft_instantiation_is_idempotent(self):
        draft = self.create_draft()
        submitted = self.governance.submit_draft(
            self.member, draft_id=draft.draft_id, expected_revision=1
        )
        created = self.governance.review_draft(
            self.owner, draft_id=draft.draft_id, expected_revision=submitted.revision,
            decision="approve", note=None, instantiate=self.instantiate,
        )
        first = self.workflow.start_workflow(
            WorkflowActor(self.owner.organization_id, self.owner.principal_id,
                          self.owner.membership_id, True),
            title=draft.title, objective=draft.objective,
            first_task_title=draft.first_task_title,
            expected_result=draft.expected_result,
            assignee_membership_id=self.member.membership_id,
            source_draft_id=draft.draft_id,
        )
        self.assertEqual(first.workflow_id, created.workflow_id)

    def test_governance_module_never_reads_identity_or_workflow_private_tables(self):
        source = (Path(__file__).resolve().parents[1] / "src" / "duomit" /
                  "workflow_governance.py").read_text(encoding="utf-8")
        self.assertNotIn("access_memberships", source)
        self.assertNotIn("access_principals", source)
        self.assertNotIn("workflow_instances", source)
        self.assertNotIn("workflow_tasks", source)

    def test_child_draft_carries_parent_workflow_and_actor_scope_port_reports_units(self):
        parent_task = self.workflow.start_workflow(
            WorkflowActor(self.owner.organization_id, self.owner.principal_id,
                          self.owner.membership_id, True),
            title="母项目", objective="总体目标", first_task_title="母任务",
            expected_result="母交付", assignee_membership_id=self.member.membership_id,
            unit_id=self.unit["unit_id"],
        )
        draft = self.governance.create_draft(
            self.member, unit_id=self.unit["unit_id"], title="子阶段流程",
            objective="细化子任务", first_task_title="执行子任务",
            expected_result="子交付", first_assignee_membership_id=self.member.membership_id,
            mode="manual", parent_workflow_id=parent_task.workflow_id,
        )
        self.assertEqual(draft.parent_workflow_id, parent_task.workflow_id)
        submitted = self.governance.submit_draft(
            self.member, draft_id=draft.draft_id, expected_revision=1
        )
        owner_scope = self.governance.actor_scope(self.owner)
        self.assertIn(self.unit["unit_id"], owner_scope["lead_unit_ids"])
        self.assertEqual(owner_scope["pending_reviews_by_unit"][self.unit["unit_id"]], 1)
        member_scope = self.governance.actor_scope(self.member)
        self.assertEqual(member_scope["lead_unit_ids"], ())
        self.assertIn(self.unit["unit_id"], member_scope["member_unit_ids"])
        self.assertEqual(submitted.parent_workflow_id, parent_task.workflow_id)

    def test_ai_advisor_is_advisory_only_and_multi_node_edit_diff_records_experience_signal(self):
        starter = self.governance.advise_draft_nodes(
            self.member, unit_id=self.unit["unit_id"], title="生产发布流程",
            objective="安全完成核心服务生产发布", mode="ai_assisted",
        )
        self.assertTrue(starter["advisory_only"])
        self.assertEqual(len(starter["suggested_nodes"]), 3)
        # Advisory call never creates a draft.
        self.assertEqual(self.governance.dashboard(self.member)["my_drafts"], [])

        # Human tweaks baseline: switches step_2 executor from agent -> human and removes criteria to test advisor warnings.
        baseline = starter["suggested_nodes"]
        tweaked = [
            {**baseline[0], "assignee_membership_id": self.member.membership_id},
            {**baseline[1], "assignee_membership_id": self.member.membership_id,
             "executor_type": "human", "verification_criteria": None},
        ]
        advice = self.governance.advise_draft_nodes(
            self.member, unit_id=self.unit["unit_id"], title="生产发布流程",
            objective="安全完成核心服务生产发布", mode="ai_assisted", nodes=tweaked,
        )
        severities = {item["severity"] for item in advice["suggestions"]}
        self.assertIn("warning", severities)
        self.assertIn("risk", severities)

        draft = self.governance.create_draft(
            self.member, unit_id=self.unit["unit_id"], title="生产发布流程",
            objective="安全完成核心服务生产发布", mode="ai_assisted",
            nodes=tweaked, ai_baseline_nodes=baseline,
        )
        self.assertEqual(len(draft.nodes), 2)
        self.assertEqual(draft.edit_diff["removed_nodes"], ["step_3"])
        self.assertEqual(draft.edit_diff["executor_changes"], [
            {"node_id": "step_2", "from": "agent", "to": "human"}
        ])
        submitted = self.governance.submit_draft(
            self.member, draft_id=draft.draft_id, expected_revision=1
        )
        self.governance.review_draft(
            self.owner, draft_id=draft.draft_id, expected_revision=submitted.revision,
            decision="approve", note="已核对回滚步骤",
            instantiate=lambda approved: self.workflow.start_workflow(
                WorkflowActor(self.owner.organization_id, self.owner.principal_id,
                              self.owner.membership_id, True),
                title=approved.title, objective=approved.objective,
                tasks=list(approved.nodes), source_draft_id=approved.draft_id,
                unit_id=approved.unit_id,
            ).workflow_id,
        )
        signals = self.governance.list_experience_signals(self.owner)
        self.assertEqual(len(signals), 1)
        self.assertEqual(signals[0]["node_count"], 2)
        self.assertEqual(signals[0]["edit_diff"]["removed_nodes"], ["step_3"])
        self.assertCode("FORBIDDEN", self.governance.list_experience_signals, actor=self.member)


if __name__ == "__main__":
    unittest.main()
