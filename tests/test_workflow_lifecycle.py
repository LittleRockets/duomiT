from datetime import datetime, timedelta, timezone
from pathlib import Path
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
        self.workflow = WorkflowLifecycleStore(self.database, clock=lambda: self.now)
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


if __name__ == "__main__":
    unittest.main()
