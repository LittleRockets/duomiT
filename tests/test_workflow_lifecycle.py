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


if __name__ == "__main__":
    unittest.main()
