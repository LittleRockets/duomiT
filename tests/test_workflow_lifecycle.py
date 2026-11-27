from datetime import datetime, timedelta, timezone
from pathlib import Path
import sqlite3
import tempfile
import unittest

from duomit.access_control import OrganizationAccessStore
from duomit.errors import DuomitError
from duomit.workflow_lifecycle import WorkflowActor, WorkflowLifecycleStore


class WorkflowLifecycleTests(unittest.TestCase):
    def setUp(self):
        root = Path(__file__).resolve().parents[1] / "build" / "tmp"
        root.mkdir(parents=True, exist_ok=True)
        self.temp = tempfile.TemporaryDirectory(dir=root)
        self.addCleanup(self.temp.cleanup)
        self.database = Path(self.temp.name) / "workflow.sqlite3"
        self.now = datetime(2026, 11, 26, 3, 0, tzinfo=timezone.utc)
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
        owner_grant = self.access.login(
            organization_id="organization-one",
            login_name="owner@example.com",
            password="Owner-password-2026",
        )
        member = self.access.create_member(
            owner_grant.access_token,
            login_name="member@example.com",
            display_name="Member",
            password="Member-password-2026",
        )
        self.workflow = WorkflowLifecycleStore(
            self.database,
            clock=lambda: self.now,
            membership_resolver=self.access.is_active_membership,
            membership_projector=self.access.membership_reference,
        )
        self.addCleanup(self.workflow.close)
        self.owner = WorkflowActor(
            "organization-one", owner.principal_id, owner.membership_id, True
        )
        self.member = WorkflowActor(
            "organization-one", member.principal_id, member.membership_id, False
        )

    def start(self):
        return self.workflow.start_workflow(
            self.owner,
            title="客户交付准备",
            objective="形成可验收的交付包",
            first_task_title="整理交付清单",
            expected_result="一份覆盖全部验收项的清单",
            assignee_membership_id=self.member.membership_id,
        )

    def test_workflow_starts_atomically_with_a_workflow_owned_task(self):
        task = self.start()
        self.assertTrue(task.workflow_id)
        self.assertTrue(task.task_id)
        self.assertEqual(task.state, "offered")
        workbench = self.workflow.workbench(self.member)
        self.assertEqual(workbench["summary"], {
            "active_tasks": 0, "pending_decisions": 1, "deliveries": 0,
        })
        self.assertEqual(workbench["tasks"][0]["workflow_id"], task.workflow_id)
        self.assertEqual(self.workflow.workbench(self.owner)["tasks"], [])
        events = self.workflow.list_events(self.owner, task.workflow_id)
        self.assertEqual([event["sequence"] for event in events], [1, 2])
        self.assertEqual([event["event_type"] for event in events], [
            "workflow.started", "workflow.task_offered",
        ])

    def test_workflow_module_uses_identity_capability_ports_only(self):
        source = (Path(__file__).resolve().parents[1] / "src" / "duomit" /
                  "workflow_lifecycle.py").read_text(encoding="utf-8")
        self.assertNotIn("access_memberships", source)
        self.assertNotIn("access_principals", source)

    def test_only_assignee_can_accept_and_revision_is_checked(self):
        task = self.start()
        with self.assertRaises(DuomitError) as error:
            self.workflow.accept_assignment(
                self.owner, task_id=task.task_id, expected_revision=task.revision
            )
        self.assertEqual(error.exception.code, "FORBIDDEN")
        with self.assertRaises(DuomitError) as error:
            self.workflow.accept_assignment(
                self.member, task_id=task.task_id, expected_revision=99
            )
        self.assertEqual(error.exception.code, "CONFLICT")

        self.now += timedelta(minutes=2)
        accepted = self.workflow.accept_assignment(
            self.member, task_id=task.task_id, expected_revision=task.revision
        )
        self.assertEqual(accepted.state, "accepted")
        self.assertEqual(accepted.revision, 2)
        projection = self.workflow.workbench(self.member)
        self.assertEqual(projection["summary"]["active_tasks"], 1)
        self.assertEqual(projection["summary"]["pending_decisions"], 0)
        with self.assertRaises(DuomitError) as error:
            self.workflow.accept_assignment(
                self.member, task_id=task.task_id, expected_revision=2
            )
        self.assertEqual(error.exception.code, "CONFLICT")

    def test_ordinary_member_cannot_start_workflow(self):
        with self.assertRaises(DuomitError) as error:
            self.workflow.start_workflow(
                self.member,
                title="Unauthorized",
                objective="Must fail",
                first_task_title="Task",
                expected_result="Nothing",
                assignee_membership_id=self.member.membership_id,
            )
        self.assertEqual(error.exception.code, "FORBIDDEN")

    def test_inactive_member_cannot_receive_new_work(self):
        owner_grant = self.access.login(
            organization_id="organization-one",
            login_name="owner@example.com",
            password="Owner-password-2026",
        )
        self.access.set_membership_state(
            owner_grant.access_token, self.member.membership_id, "suspended"
        )
        with self.assertRaises(DuomitError) as error:
            self.start()
        self.assertEqual(error.exception.code, "INVALID_ASSIGNMENT")

    def owner_grant(self):
        return self.access.login(
            organization_id="organization-one",
            login_name="owner@example.com",
            password="Owner-password-2026",
        )

    def second_member(self):
        member = self.access.create_member(
            self.owner_grant().access_token,
            login_name="second@example.com",
            display_name="Second",
            password="Second-password-2026",
        )
        return WorkflowActor("organization-one", member.principal_id, member.membership_id)

    def assertCode(self, code, function, **kwargs):
        with self.assertRaises(DuomitError) as error:
            function(**kwargs)
        self.assertEqual(error.exception.code, code)

    def test_assignee_declines_and_manager_reassigns_responsibility(self):
        task = self.start()
        self.assertCode("FORBIDDEN", self.workflow.decline_assignment, actor=self.owner,
                        task_id=task.task_id, expected_revision=1, reason="Not mine")
        self.assertCode("INVALID_CONTRACT", self.workflow.decline_assignment,
                        actor=self.member, task_id=task.task_id, expected_revision=1,
                        reason="   ")
        declined = self.workflow.decline_assignment(
            self.member, task_id=task.task_id, expected_revision=1, reason="本周无法排期"
        )
        self.assertEqual((declined.state, declined.revision), ("declined", 2))
        self.assertEqual(declined.decline_reason, "本周无法排期")
        self.assertEqual(self.workflow.workbench(self.member)["tasks"], [])
        overview = self.workflow.workflow_overview(self.owner)
        self.assertEqual(overview["summary"]["needs_reassignment"], 1)
        self.assertEqual(overview["workflows"][0]["tasks"][0]["assignee_display_name"], "Member")
        self.assertCode("FORBIDDEN", self.workflow.workflow_overview, actor=self.member)

        second = self.second_member()
        self.assertCode("FORBIDDEN", self.workflow.reassign_task, actor=self.member,
                        task_id=task.task_id, expected_revision=2,
                        assignee_membership_id=second.membership_id)
        self.assertCode("CONFLICT", self.workflow.reassign_task, actor=self.owner,
                        task_id=task.task_id, expected_revision=1,
                        assignee_membership_id=second.membership_id)
        offered = self.workflow.reassign_task(
            self.owner, task_id=task.task_id, expected_revision=2,
            assignee_membership_id=second.membership_id,
        )
        self.assertEqual((offered.state, offered.revision), ("offered", 3))
        self.assertIsNone(offered.decline_reason)
        self.assertEqual(self.workflow.workbench(second)["summary"]["pending_decisions"], 1)
        self.assertEqual(
            [event["event_type"] for event in self.workflow.list_events(self.owner, task.workflow_id)],
            ["workflow.started", "workflow.task_offered", "workflow.task_declined",
             "workflow.task_reassigned"],
        )

    def test_submitted_result_requires_independent_verification_before_completion(self):
        task = self.start()
        self.assertCode("CONFLICT", self.workflow.submit_task_result, actor=self.member,
                        task_id=task.task_id, expected_revision=1, result_summary="Early")
        accepted = self.workflow.accept_assignment(
            self.member, task_id=task.task_id, expected_revision=1
        )
        self.assertCode("FORBIDDEN", self.workflow.submit_task_result, actor=self.owner,
                        task_id=task.task_id, expected_revision=accepted.revision,
                        result_summary="Not assignee")
        submitted = self.workflow.submit_task_result(
            self.member, task_id=task.task_id, expected_revision=accepted.revision,
            result_summary="清单已覆盖 12 个验收项",
        )
        self.assertEqual((submitted.state, submitted.revision), ("submitted", 3))
        self.assertEqual(self.workflow.workbench(self.member)["summary"]["deliveries"], 1)
        self.assertCode("FORBIDDEN", self.workflow.verify_task_result, actor=self.member,
                        task_id=task.task_id, expected_revision=3, decision="approve")
        self.assertCode("INVALID_CONTRACT", self.workflow.verify_task_result,
                        actor=self.owner, task_id=task.task_id, expected_revision=3,
                        decision="rework")
        self.assertCode("INVALID_CONTRACT", self.workflow.verify_task_result,
                        actor=self.owner, task_id=task.task_id, expected_revision=3,
                        decision="complete")
        rework = self.workflow.verify_task_result(
            self.owner, task_id=task.task_id, expected_revision=3, decision="rework",
            note="补充签收人",
        )
        self.assertEqual((rework.state, rework.review_note), ("accepted", "补充签收人"))
        resubmitted = self.workflow.submit_task_result(
            self.member, task_id=task.task_id, expected_revision=rework.revision,
            result_summary="已补充签收人",
        )
        completed = self.workflow.verify_task_result(
            self.owner, task_id=task.task_id, expected_revision=resubmitted.revision,
            decision="approve",
        )
        self.assertEqual(completed.state, "completed")
        self.assertCode("CONFLICT", self.workflow.verify_task_result, actor=self.owner,
                        task_id=task.task_id, expected_revision=resubmitted.revision,
                        decision="approve")
        self.assertEqual(self.workflow.workbench(self.member)["tasks"], [])
        overview = self.workflow.workflow_overview(self.owner)
        self.assertEqual(overview["workflows"][0]["state"], "completed")
        self.assertEqual(overview["summary"]["active_workflows"], 0)
        events = self.workflow.list_events(self.owner, task.workflow_id)
        self.assertEqual([event["sequence"] for event in events], list(range(1, 9)))
        self.assertEqual(events[-1]["event_type"], "workflow.completed")
        self.assertEqual(events[-2]["event_type"], "workflow.task_result_verified")

    def test_assignee_manager_cannot_verify_own_result(self):
        task = self.workflow.start_workflow(
            self.owner, title="Self", objective="Self-check", first_task_title="Do",
            expected_result="Done", assignee_membership_id=self.owner.membership_id,
        )
        self.workflow.accept_assignment(self.owner, task_id=task.task_id, expected_revision=1)
        self.workflow.submit_task_result(self.owner, task_id=task.task_id,
                                         expected_revision=2, result_summary="Done")
        self.assertCode("FORBIDDEN", self.workflow.verify_task_result, actor=self.owner,
                        task_id=task.task_id, expected_revision=3, decision="approve")

    def test_accepted_work_of_suspended_member_can_be_reassigned(self):
        task = self.start()
        self.workflow.accept_assignment(self.member, task_id=task.task_id, expected_revision=1)
        second = self.second_member()
        self.assertCode("CONFLICT", self.workflow.reassign_task, actor=self.owner,
                        task_id=task.task_id, expected_revision=2,
                        assignee_membership_id=second.membership_id)
        self.access.set_membership_state(
            self.owner_grant().access_token, self.member.membership_id, "suspended"
        )
        self.assertEqual(
            self.workflow.workflow_overview(self.owner)["summary"]["needs_reassignment"], 1
        )
        moved = self.workflow.reassign_task(
            self.owner, task_id=task.task_id, expected_revision=2,
            assignee_membership_id=second.membership_id,
        )
        self.assertEqual((moved.state, moved.assignee_membership_id),
                         ("offered", second.membership_id))

    def test_events_are_visible_only_to_managers_and_participants(self):
        task = self.start()
        self.assertEqual(len(self.workflow.list_events(self.member, task.workflow_id)), 2)
        outsider = self.second_member()
        self.assertCode("NOT_FOUND", self.workflow.list_events, actor=outsider,
                        workflow_id=task.workflow_id)

    def test_first_slice_database_is_migrated_additively(self):
        database = Path(self.temp.name) / "legacy.sqlite3"
        connection = sqlite3.connect(database)
        connection.execute("""CREATE TABLE workflow_tasks (task_id TEXT PRIMARY KEY,
            workflow_id TEXT NOT NULL, organization_id TEXT NOT NULL, title TEXT NOT NULL,
            expected_result TEXT NOT NULL, assignee_membership_id TEXT NOT NULL,
            state TEXT NOT NULL, revision INTEGER NOT NULL, created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL)""")
        connection.close()
        WorkflowLifecycleStore(database).close()
        connection = sqlite3.connect(database)
        columns = {row[1] for row in connection.execute("PRAGMA table_info(workflow_tasks)")}
        connection.close()
        self.assertTrue({"result_summary", "review_note", "decline_reason"} <= columns)

    def test_parent_workflow_waits_for_child_verification_and_cascades_rollup(self):
        second = self.second_member()
        parent_task = self.workflow.start_workflow(
            self.owner, title="年度交付项目", objective="完成大客户年度交付",
            first_task_title="总体方案评审", expected_result="方案签字件",
            assignee_membership_id=self.member.membership_id, unit_id="unit-delivery",
        )
        child_task = self.workflow.start_workflow(
            self.owner, title="现场部署子流程", objective="完成现场环境部署",
            first_task_title="执行现场部署", expected_result="部署验收单",
            assignee_membership_id=second.membership_id,
            parent_workflow_id=parent_task.workflow_id, unit_id="unit-delivery",
        )
        # Complete parent's own task, while child is only submitted (not yet verified).
        self.workflow.accept_assignment(self.member, task_id=parent_task.task_id, expected_revision=1)
        self.workflow.submit_task_result(self.member, task_id=parent_task.task_id,
                                         expected_revision=2, result_summary="方案已签字")
        self.workflow.verify_task_result(self.owner, task_id=parent_task.task_id,
                                         expected_revision=3, decision="approve")
        self.workflow.accept_assignment(second, task_id=child_task.task_id, expected_revision=1)
        self.workflow.submit_task_result(second, task_id=child_task.task_id,
                                         expected_revision=2, result_summary="已部署待验收")

        executive = self.workflow.project_view(self.owner, unit_names={"unit-delivery": "交付部"})
        self.assertEqual(executive["view_level"], "executive")
        root = executive["projects"][0]
        self.assertEqual(root["state"], "active")
        self.assertEqual(root["total_tasks"], 2)
        self.assertEqual(root["completed_tasks"], 1)
        self.assertEqual(root["submitted_tasks"], 1)
        self.assertEqual(root["verified_progress_pct"], 50)
        self.assertEqual(root["child_count"], 1)
        self.assertEqual(root["completed_child_count"], 0)
        self.assertEqual(root["children"][0]["workflow_id"], child_task.workflow_id)

        # Verifying the child task completes child and cascades completion to parent.
        self.workflow.verify_task_result(self.owner, task_id=child_task.task_id,
                                         expected_revision=3, decision="approve")
        executive_done = self.workflow.project_view(self.owner, unit_names={"unit-delivery": "交付部"})
        root_done = executive_done["projects"][0]
        self.assertEqual(root_done["state"], "completed")
        self.assertEqual(root_done["completed_tasks"], 2)
        self.assertEqual(root_done["submitted_tasks"], 0)
        self.assertEqual(root_done["completed_child_count"], 1)
        self.assertEqual(root_done["verified_progress_pct"], 100)
        parent_events = [e["event_type"] for e in self.workflow.list_events(
            self.owner, parent_task.workflow_id
        )]
        self.assertIn("workflow.child_started", parent_events)
        self.assertIn("workflow.child_completed", parent_events)
        self.assertEqual(parent_events[-1], "workflow.completed")

    def test_layered_project_view_enforces_executive_lead_and_member_boundaries(self):
        second = self.second_member()
        lead_a = WorkflowActor("organization-one", self.member.principal_id,
                               self.member.membership_id, False, ("unit-a",))
        wf_a = self.workflow.start_workflow(
            self.owner, title="A单元项目", objective="A目标",
            first_task_title="A任务", expected_result="A产物",
            assignee_membership_id=second.membership_id, unit_id="unit-a",
        )
        wf_b = self.workflow.start_workflow(
            self.owner, title="B单元项目", objective="B目标",
            first_task_title="B任务", expected_result="B产物",
            assignee_membership_id=self.member.membership_id, unit_id="unit-b",
        )
        # Executive sees both projects.
        exec_view = self.workflow.project_view(
            self.owner,
            unit_names={"unit-a": "研发部", "unit-b": "交付部"},
            pending_reviews_by_unit={"unit-a": 2, "unit-b": 1},
        )
        self.assertEqual(exec_view["view_level"], "executive")
        self.assertEqual(exec_view["summary"]["projects"], 2)
        self.assertEqual(exec_view["summary"]["pending_draft_reviews"], 3)

        # Lead of unit-a sees ONLY unit-a, and cannot manage unit-b tasks.
        lead_view = self.workflow.project_view(
            lead_a,
            unit_names={"unit-a": "研发部", "unit-b": "交付部"},
            pending_reviews_by_unit={"unit-a": 2, "unit-b": 1},
        )
        self.assertEqual(lead_view["view_level"], "lead")
        self.assertEqual([p["workflow_id"] for p in lead_view["projects"]], [wf_a.workflow_id])
        self.assertEqual(lead_view["summary"]["pending_draft_reviews"], 2)
        self.workflow.accept_assignment(second, task_id=wf_a.task_id, expected_revision=1)
        self.workflow.submit_task_result(second, task_id=wf_a.task_id,
                                         expected_revision=2, result_summary="A完成")
        verified = self.workflow.verify_task_result(
            lead_a, task_id=wf_a.task_id, expected_revision=3, decision="approve"
        )
        self.assertEqual(verified.state, "completed")
        self.assertCode("FORBIDDEN", self.workflow.reassign_task, actor=lead_a,
                        task_id=wf_b.task_id, expected_revision=1,
                        assignee_membership_id=second.membership_id)

        # Ordinary member (second) sees ONLY workflows they participate in (wf_a), not wf_b.
        member_view = self.workflow.project_view(second)
        self.assertEqual(member_view["view_level"], "member")
        self.assertEqual([p["workflow_id"] for p in member_view["projects"]], [wf_a.workflow_id])
        self.assertEqual(member_view["summary"]["verified_completed_tasks"], 1)

    def test_projections_rebuild_identically_from_events_after_deletion(self):
        second = self.second_member()
        parent = self.workflow.start_workflow(
            self.owner, title="主项目", objective="主目标",
            first_task_title="主任务", expected_result="主交付",
            assignee_membership_id=self.member.membership_id, unit_id="unit-x",
        )
        child = self.workflow.start_workflow(
            self.owner, title="子项目", objective="子目标",
            first_task_title="子任务", expected_result="子交付",
            assignee_membership_id=second.membership_id,
            parent_workflow_id=parent.workflow_id, unit_id="unit-x",
        )
        self.workflow.accept_assignment(self.member, task_id=parent.task_id, expected_revision=1)
        self.workflow.accept_assignment(second, task_id=child.task_id, expected_revision=1)
        self.workflow.submit_task_result(second, task_id=child.task_id,
                                         expected_revision=2, result_summary="子交付完成")

        before_workbench = self.workflow.workbench(self.member)
        before_projects = self.workflow.project_view(self.owner, unit_names={"unit-x": "X组"})

        # Wipe both projection tables directly to prove they are disposable caches.
        conn = sqlite3.connect(self.database)
        conn.execute("DELETE FROM workflow_project_projections")
        conn.execute("DELETE FROM workflow_workbench_projections")
        conn.commit()
        conn.close()
        self.assertEqual(self.workflow.workbench(self.member)["tasks"], [])
        self.assertEqual(self.workflow.project_view(self.owner)["projects"], [])

        stats = self.workflow.rebuild_projections(self.owner)
        self.assertEqual(stats["workflows"], 2)
        self.assertEqual(stats["workbench_tasks"], 2)
        self.assertEqual(self.workflow.workbench(self.member), before_workbench)
        self.assertEqual(
            self.workflow.project_view(self.owner, unit_names={"unit-x": "X组"}),
            before_projects,
        )

    def test_multi_task_dag_blocks_downstream_until_upstream_verified_and_rejects_cycles(self):
        second = self.second_member()
        self.assertCode(
            "INVALID_CONTRACT", self.workflow.start_workflow, actor=self.owner,
            title="Cycle", objective="Must fail",
            tasks=[
                {"node_id": "a", "title": "A", "expected_result": "RA",
                 "assignee_membership_id": self.member.membership_id, "depends_on": ["b"]},
                {"node_id": "b", "title": "B", "expected_result": "RB",
                 "assignee_membership_id": second.membership_id, "depends_on": ["a"]},
            ],
        )
        root_task = self.workflow.start_workflow(
            self.owner, title="两阶段交付", objective="先调研再由Agent生成报告",
            tasks=[
                {"node_id": "step_1", "title": "收集材料", "expected_result": "原始材料包",
                 "assignee_membership_id": self.member.membership_id,
                 "executor_type": "human", "depends_on": []},
                {"node_id": "step_2", "title": "生成交付初稿", "expected_result": "结构化初稿",
                 "assignee_membership_id": second.membership_id,
                 "executor_type": "agent", "depends_on": ["step_1"]},
            ],
        )
        self.assertEqual(root_task.state, "offered")
        self.assertEqual(self.workflow.workbench(self.member)["summary"]["pending_decisions"], 1)
        # Downstream task is blocked and does not appear in second's workbench yet.
        self.assertEqual(self.workflow.workbench(second)["tasks"], [])

        self.workflow.accept_assignment(self.member, task_id=root_task.task_id, expected_revision=1)
        self.workflow.submit_task_result(self.member, task_id=root_task.task_id,
                                         expected_revision=2, result_summary="材料已齐备")
        # Still blocked before verification!
        self.assertEqual(self.workflow.workbench(second)["tasks"], [])
        self.workflow.verify_task_result(self.owner, task_id=root_task.task_id,
                                         expected_revision=3, decision="approve")
        # Now step_2 is unblocked into second's workbench with executor_type='agent'.
        wb2 = self.workflow.workbench(second)
        self.assertEqual(len(wb2["tasks"]), 1)
        self.assertEqual((wb2["tasks"][0]["state"], wb2["tasks"][0]["executor_type"]),
                         ("offered", "agent"))

    def test_progress_and_handoff_preserve_responsibility_until_accepted_and_rebuild(self):
        second = self.second_member()
        task = self.start()
        self.workflow.accept_assignment(self.member, task_id=task.task_id, expected_revision=1)
        progressed = self.workflow.report_task_progress(
            self.member, task_id=task.task_id, expected_revision=2,
            progress_percent=100, note="草稿已基本完成，准备交接复核",
        )
        # Reporting 100% progress still cannot bypass verification.
        self.assertEqual((progressed.state, progressed.progress_percent), ("accepted", 100))

        requested = self.workflow.request_task_handoff(
            self.member, task_id=task.task_id, expected_revision=3,
            target_membership_id=second.membership_id, note="请接手后续整理",
        )
        # Original assignee still holds responsibility until target accepts!
        self.assertEqual(requested.assignee_membership_id, self.member.membership_id)
        self.assertEqual(requested.handoff_target_membership_id, second.membership_id)
        self.assertEqual(len(self.workflow.workbench(second)["pending_handoffs"]), 1)
        self.assertCode("FORBIDDEN", self.workflow.respond_task_handoff, actor=self.owner,
                        task_id=task.task_id, expected_revision=4, decision="accept")

        declined = self.workflow.respond_task_handoff(
            second, task_id=task.task_id, expected_revision=4, decision="decline",
            note="本周排期冲突",
        )
        self.assertEqual(declined.assignee_membership_id, self.member.membership_id)
        self.assertIsNone(declined.handoff_target_membership_id)

        self.workflow.request_task_handoff(
            self.member, task_id=task.task_id, expected_revision=5,
            target_membership_id=second.membership_id, note="已协调下周排期",
        )
        transferred = self.workflow.respond_task_handoff(
            second, task_id=task.task_id, expected_revision=6, decision="accept",
        )
        self.assertEqual(transferred.assignee_membership_id, second.membership_id)
        self.assertEqual(self.workflow.workbench(self.member)["tasks"], [])
        before = self.workflow.workbench(second)
        self.workflow.rebuild_projections(self.owner)
        self.assertEqual(self.workflow.workbench(second), before)

    def test_cancel_child_workflow_cancels_tasks_and_unblocks_parent_completion(self):
        second = self.second_member()
        parent = self.workflow.start_workflow(
            self.owner, title="母项目", objective="主目标",
            first_task_title="主任务", expected_result="主交付",
            assignee_membership_id=self.member.membership_id,
        )
        child = self.workflow.start_workflow(
            self.owner, title="可选子项目", objective="子目标",
            first_task_title="子任务", expected_result="子交付",
            assignee_membership_id=second.membership_id,
            parent_workflow_id=parent.workflow_id,
        )
        self.workflow.accept_assignment(self.member, task_id=parent.task_id, expected_revision=1)
        self.workflow.submit_task_result(self.member, task_id=parent.task_id,
                                         expected_revision=2, result_summary="完成")
        self.workflow.verify_task_result(self.owner, task_id=parent.task_id,
                                         expected_revision=3, decision="approve")
        # Parent still active because child is active.
        self.assertEqual(self.workflow.project_view(self.owner)["projects"][0]["state"], "active")
        res = self.workflow.cancel_workflow(
            self.owner, workflow_id=child.workflow_id, reason="需求变更不再需要"
        )
        self.assertEqual((res["state"], res["cancelled_tasks"]), ("cancelled", 1))
        self.assertEqual(self.workflow.project_view(self.owner)["projects"][0]["state"], "completed")

    def test_submit_task_artifact_and_request_support_enforce_visibility_and_rebuild(self):
        second = self.second_member()
        task = self.start()
        self.workflow.accept_assignment(self.member, task_id=task.task_id, expected_revision=1)
        supported = self.workflow.request_task_support(
            self.member, task_id=task.task_id, expected_revision=2,
            reason="需要客户方提供测试环境账号",
        )
        self.assertEqual((supported.state, supported.support_note),
                         ("accepted", "需要客户方提供测试环境账号"))

        attached = self.workflow.submit_task_artifact(
            self.member, task_id=task.task_id, expected_revision=3,
            title="交付检查清单.md", media_type="text/markdown",
            content="# 交付清单\n- 验收项 1\n",
        )
        self.assertEqual(attached["workflow_task"]["revision"], 4)
        self.assertEqual(len(attached["artifact"]["content_sha256"]), 64)
        # Assignee and manager can read artifacts; unrelated member gets NOT_FOUND.
        self.assertEqual(
            len(self.workflow.list_task_artifacts(self.member, task_id=task.task_id)), 1
        )
        self.assertEqual(
            len(self.workflow.list_task_artifacts(self.owner, task_id=task.task_id)), 1
        )
        self.assertCode("NOT_FOUND", self.workflow.list_task_artifacts,
                        actor=second, task_id=task.task_id)
        # Projection rebuild preserves support_note cleanly.
        before = self.workflow.workbench(self.member)
        self.workflow.rebuild_projections(self.owner)
        self.assertEqual(self.workflow.workbench(self.member), before)
        self.assertEqual(before["tasks"][0]["support_note"], "需要客户方提供测试环境账号")


if __name__ == "__main__":
    unittest.main()
