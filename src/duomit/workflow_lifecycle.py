"""Workflow-owned task lifecycle for the first P3 vertical slice.

Tasks in this module cannot exist outside a Workflow.  Mutations are expressed
as commands and every accepted command appends evidence that can later rebuild
the user workbench projection.
"""

from __future__ import annotations

from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
import json
from pathlib import Path
import sqlite3
from threading import RLock
import uuid

from .contracts import identifier
from .errors import DuomitError, require


WORKFLOW_STATES = ("active", "paused", "completed", "cancelled")
TASK_STATES = ("offered", "accepted", "submitted", "completed", "declined", "cancelled")


def _timestamp(value: datetime) -> str:
    require(isinstance(value, datetime) and value.tzinfo is not None,
            "Clock must return a timezone-aware datetime")
    return value.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


def _text(value: object, *, name: str, maximum: int) -> str:
    require(isinstance(value, str) and 1 <= len(value.strip()) <= maximum,
            f"Invalid {name}")
    return value.strip()


@dataclass(frozen=True)
class WorkflowActor:
    organization_id: str
    principal_id: str
    membership_id: str
    can_manage_workflows: bool = False

    def __post_init__(self):
        identifier(self.organization_id)
        identifier(self.principal_id)
        identifier(self.membership_id)


@dataclass(frozen=True)
class WorkflowTask:
    workflow_id: str
    task_id: str
    organization_id: str
    workflow_title: str
    task_title: str
    expected_result: str
    assignee_membership_id: str
    state: str
    revision: int
    created_at: str
    updated_at: str

    def to_public_dict(self) -> dict:
        return {
            "workflow_id": self.workflow_id,
            "task_id": self.task_id,
            "organization_id": self.organization_id,
            "workflow_title": self.workflow_title,
            "task_title": self.task_title,
            "expected_result": self.expected_result,
            "assignee_membership_id": self.assignee_membership_id,
            "state": self.state,
            "revision": self.revision,
            "created_at": self.created_at,
            "updated_at": self.updated_at,
        }


class WorkflowLifecycleStore:
    """SQLite reference adapter; authoritative writes remain command-only."""

    def __init__(self, database: str | Path, *, clock=None):
        self._clock = clock or (lambda: datetime.now(timezone.utc))
        self._lock = RLock()
        self._db = sqlite3.connect(str(database), isolation_level=None, timeout=5,
                                   check_same_thread=False)
        self._db.row_factory = sqlite3.Row
        self._db.execute("PRAGMA foreign_keys=ON")
        self._db.executescript("""
            CREATE TABLE IF NOT EXISTS workflow_instances (
                workflow_id TEXT PRIMARY KEY,
                organization_id TEXT NOT NULL,
                title TEXT NOT NULL,
                objective TEXT NOT NULL,
                state TEXT NOT NULL,
                revision INTEGER NOT NULL,
                created_by_membership_id TEXT NOT NULL,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            );
            CREATE INDEX IF NOT EXISTS workflow_instances_organization
                ON workflow_instances(organization_id,state,updated_at);
            CREATE TABLE IF NOT EXISTS workflow_tasks (
                task_id TEXT PRIMARY KEY,
                workflow_id TEXT NOT NULL REFERENCES workflow_instances(workflow_id),
                organization_id TEXT NOT NULL,
                title TEXT NOT NULL,
                expected_result TEXT NOT NULL,
                assignee_membership_id TEXT NOT NULL,
                state TEXT NOT NULL,
                revision INTEGER NOT NULL,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                CHECK(length(workflow_id) > 0)
            );
            CREATE INDEX IF NOT EXISTS workflow_tasks_assignee
                ON workflow_tasks(organization_id,assignee_membership_id,state,updated_at);
            CREATE TABLE IF NOT EXISTS workflow_events (
                event_id TEXT PRIMARY KEY,
                organization_id TEXT NOT NULL,
                workflow_id TEXT NOT NULL,
                task_id TEXT,
                sequence INTEGER NOT NULL,
                event_type TEXT NOT NULL,
                actor_membership_id TEXT NOT NULL,
                occurred_at TEXT NOT NULL,
                details_json TEXT NOT NULL,
                UNIQUE(workflow_id,sequence)
            );
            CREATE INDEX IF NOT EXISTS workflow_events_stream
                ON workflow_events(organization_id,workflow_id,sequence);
        """)

    def close(self) -> None:
        self._db.close()

    @contextmanager
    def _transaction(self):
        with self._lock:
            self._db.execute("BEGIN IMMEDIATE")
            try:
                yield
            except Exception:
                self._db.execute("ROLLBACK")
                raise
            else:
                self._db.execute("COMMIT")

    def _event(self, actor: WorkflowActor, workflow_id: str, event_type: str, *,
               task_id: str | None = None, details: dict | None = None,
               occurred_at: str) -> None:
        sequence = self._db.execute("""SELECT COALESCE(MAX(sequence),0)+1
            FROM workflow_events WHERE workflow_id=?""", (workflow_id,)).fetchone()[0]
        self._db.execute("INSERT INTO workflow_events VALUES (?,?,?,?,?,?,?,?,?)", (
            uuid.uuid4().hex, actor.organization_id, workflow_id, task_id, sequence, event_type,
            actor.membership_id, occurred_at,
            json.dumps(details or {}, ensure_ascii=False, sort_keys=True,
                       separators=(",", ":")),
        ))

    def _active_membership(self, organization_id: str, membership_id: str) -> bool:
        row = self._db.execute("""SELECT 1 FROM access_memberships
            WHERE organization_id=? AND membership_id=? AND state='active'""",
            (organization_id, membership_id)).fetchone()
        return row is not None

    def start_workflow(self, actor: WorkflowActor, *, title: str, objective: str,
                       first_task_title: str, expected_result: str,
                       assignee_membership_id: str) -> WorkflowTask:
        """Atomically start a Workflow with its first owned Task."""
        require(isinstance(actor, WorkflowActor), "Invalid workflow actor")
        if not actor.can_manage_workflows:
            raise DuomitError("FORBIDDEN", "Workflow management permission is required")
        title = _text(title, name="workflow title", maximum=160)
        objective = _text(objective, name="workflow objective", maximum=2000)
        first_task_title = _text(first_task_title, name="task title", maximum=160)
        expected_result = _text(expected_result, name="expected result", maximum=2000)
        identifier(assignee_membership_id)
        workflow_id = uuid.uuid4().hex
        task_id = uuid.uuid4().hex
        now = _timestamp(self._clock())
        with self._transaction():
            if not self._active_membership(actor.organization_id, assignee_membership_id):
                raise DuomitError("INVALID_ASSIGNMENT", "Assignee is not an active organization member")
            self._db.execute("""INSERT INTO workflow_instances VALUES
                (?, ?, ?, ?, 'active', 1, ?, ?, ?)""", (
                    workflow_id, actor.organization_id, title, objective,
                    actor.membership_id, now, now,
                ))
            self._db.execute("""INSERT INTO workflow_tasks VALUES
                (?, ?, ?, ?, ?, ?, 'offered', 1, ?, ?)""", (
                    task_id, workflow_id, actor.organization_id, first_task_title,
                    expected_result, assignee_membership_id, now, now,
                ))
            self._event(actor, workflow_id, "workflow.started",
                        details={"title": title, "objective": objective}, occurred_at=now)
            self._event(actor, workflow_id, "workflow.task_offered", task_id=task_id,
                        details={"assignee_membership_id": assignee_membership_id,
                                 "expected_result": expected_result}, occurred_at=now)
        return WorkflowTask(workflow_id, task_id, actor.organization_id, title,
                            first_task_title, expected_result, assignee_membership_id,
                            "offered", 1, now, now)

    def accept_assignment(self, actor: WorkflowActor, *, task_id: str,
                          expected_revision: int) -> WorkflowTask:
        require(isinstance(actor, WorkflowActor), "Invalid workflow actor")
        identifier(task_id)
        require(type(expected_revision) is int and expected_revision > 0,
                "Invalid task revision")
        now = _timestamp(self._clock())
        with self._transaction():
            row = self._db.execute("""SELECT t.*,w.title AS workflow_title
                FROM workflow_tasks t JOIN workflow_instances w
                ON w.workflow_id=t.workflow_id
                WHERE t.task_id=? AND t.organization_id=?""",
                (task_id, actor.organization_id)).fetchone()
            if row is None:
                raise DuomitError("NOT_FOUND", "Workflow task is not available")
            if row["assignee_membership_id"] != actor.membership_id:
                raise DuomitError("FORBIDDEN", "Task is assigned to another member")
            if row["revision"] != expected_revision:
                raise DuomitError("CONFLICT", "Task revision has changed")
            if row["state"] != "offered":
                raise DuomitError("CONFLICT", "Task can no longer be accepted")
            revision = expected_revision + 1
            self._db.execute("""UPDATE workflow_tasks SET state='accepted',revision=?,
                updated_at=? WHERE task_id=?""", (revision, now, task_id))
            self._db.execute("""UPDATE workflow_instances SET revision=revision+1,
                updated_at=? WHERE workflow_id=?""", (now, row["workflow_id"]))
            self._event(actor, row["workflow_id"], "workflow.task_accepted",
                        task_id=task_id, details={"revision": revision}, occurred_at=now)
        return WorkflowTask(row["workflow_id"], task_id, actor.organization_id,
                            row["workflow_title"], row["title"], row["expected_result"],
                            row["assignee_membership_id"], "accepted", revision,
                            row["created_at"], now)

    def workbench(self, actor: WorkflowActor) -> dict:
        require(isinstance(actor, WorkflowActor), "Invalid workflow actor")
        with self._lock:
            rows = self._db.execute("""SELECT t.*,w.title AS workflow_title
                FROM workflow_tasks t JOIN workflow_instances w
                ON w.workflow_id=t.workflow_id
                WHERE t.organization_id=? AND t.assignee_membership_id=?
                AND t.state NOT IN ('cancelled','completed')
                ORDER BY t.updated_at DESC,t.task_id""",
                (actor.organization_id, actor.membership_id)).fetchall()
        tasks = [WorkflowTask(
            row["workflow_id"], row["task_id"], row["organization_id"],
            row["workflow_title"], row["title"], row["expected_result"],
            row["assignee_membership_id"], row["state"], row["revision"],
            row["created_at"], row["updated_at"],
        ).to_public_dict() for row in rows]
        return {
            "summary": {
                "active_tasks": sum(item["state"] == "accepted" for item in tasks),
                "pending_decisions": sum(item["state"] == "offered" for item in tasks),
                "deliveries": sum(item["state"] == "submitted" for item in tasks),
            },
            "tasks": tasks,
        }

    def list_events(self, actor: WorkflowActor, workflow_id: str) -> list[dict]:
        identifier(workflow_id)
        with self._lock:
            rows = self._db.execute("""SELECT * FROM workflow_events
                WHERE organization_id=? AND workflow_id=?
                ORDER BY sequence""",
                (actor.organization_id, workflow_id)).fetchall()
        return [{
            "event_id": row["event_id"],
            "workflow_id": row["workflow_id"],
            "task_id": row["task_id"],
            "sequence": row["sequence"],
            "event_type": row["event_type"],
            "actor_membership_id": row["actor_membership_id"],
            "occurred_at": row["occurred_at"],
            "details": json.loads(row["details_json"]),
        } for row in rows]
