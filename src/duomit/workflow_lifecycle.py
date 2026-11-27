"""Workflow-owned task responsibility and verification lifecycle for P3.

Tasks in this module cannot exist outside a Workflow.  Mutations are expressed
as commands and every accepted command appends evidence that can later rebuild
the user workbench projection.

Command authority in this slice:

* ``start_workflow`` / ``reassign_task`` / ``verify_task_result`` require
  Workflow management permission.
* ``accept_assignment`` / ``decline_assignment`` / ``submit_task_result`` may
  only be issued by the current assignee.
* Every task command carries ``expected_revision``; stale or repeated commands
  fail with ``CONFLICT`` instead of silently applying twice.
* A result can never be completed by its own author; ``SUBMITTED`` only becomes
  ``COMPLETED`` through a verification command from another manager.
"""

from __future__ import annotations

from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
import json
from pathlib import Path
import sqlite3
from threading import RLock
from typing import Callable
import uuid

from .contracts import identifier
from .errors import DuomitError, require


WORKFLOW_STATES = ("active", "paused", "completed", "cancelled")
TASK_STATES = ("offered", "accepted", "submitted", "completed", "declined", "cancelled")
VERIFICATION_DECISIONS = ("approve", "rework")
_OPEN_TASK_STATES = ("offered", "accepted", "submitted")


def _timestamp(value: datetime) -> str:
    require(isinstance(value, datetime) and value.tzinfo is not None,
            "Clock must return a timezone-aware datetime")
    return value.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


def _text(value: object, *, name: str, maximum: int) -> str:
    require(isinstance(value, str) and 1 <= len(value.strip()) <= maximum,
            f"Invalid {name}")
    return value.strip()


def _revision(value: object) -> int:
    require(type(value) is int and value > 0, "Invalid task revision")
    return value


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
    result_summary: str | None = None
    review_note: str | None = None
    decline_reason: str | None = None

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
            "result_summary": self.result_summary,
            "review_note": self.review_note,
            "decline_reason": self.decline_reason,
        }


def _task_from_row(row: sqlite3.Row) -> WorkflowTask:
    return WorkflowTask(
        row["workflow_id"], row["task_id"], row["organization_id"],
        row["workflow_title"], row["title"], row["expected_result"],
        row["assignee_membership_id"], row["state"], row["revision"],
        row["created_at"], row["updated_at"], row["result_summary"],
        row["review_note"], row["decline_reason"],
    )


class WorkflowLifecycleStore:
    """SQLite reference adapter; authoritative writes remain command-only."""

    def __init__(self, database: str | Path, *, clock=None,
                 membership_resolver: Callable[[str, str], bool] | None = None,
                 membership_projector: Callable[[str, str], dict | None] | None = None):
        self._clock = clock or (lambda: datetime.now(timezone.utc))
        self._membership_resolver = membership_resolver
        self._membership_projector = membership_projector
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
        task_columns = {
            row["name"] for row in self._db.execute("PRAGMA table_info(workflow_tasks)")
        }
        # Additive migration for databases created by the first kernel slice.
        for column in ("result_summary", "review_note", "decline_reason"):
            if column not in task_columns:
                self._db.execute(f"ALTER TABLE workflow_tasks ADD COLUMN {column} TEXT")
        workflow_columns = {
            row["name"] for row in self._db.execute("PRAGMA table_info(workflow_instances)")
        }
        if "source_draft_id" not in workflow_columns:
            self._db.execute("ALTER TABLE workflow_instances ADD COLUMN source_draft_id TEXT")
        self._db.execute("""CREATE UNIQUE INDEX IF NOT EXISTS workflow_source_draft
            ON workflow_instances(organization_id,source_draft_id)
            WHERE source_draft_id IS NOT NULL""")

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
        if self._membership_resolver is None:
            raise DuomitError("DEPENDENCY_UNAVAILABLE",
                              "Membership capability is unavailable")
        return self._membership_resolver(organization_id, membership_id)

    def _membership_reference(self, organization_id: str, membership_id: str) -> dict | None:
        if self._membership_projector is None:
            raise DuomitError("DEPENDENCY_UNAVAILABLE",
                              "Membership projection capability is unavailable")
        return self._membership_projector(organization_id, membership_id)

    @staticmethod
    def _require_manager(actor: WorkflowActor) -> None:
        require(isinstance(actor, WorkflowActor), "Invalid workflow actor")
        if not actor.can_manage_workflows:
            raise DuomitError("FORBIDDEN", "Workflow management permission is required")

    def _load_task(self, actor: WorkflowActor, task_id: str) -> sqlite3.Row:
        """Load a task and its Workflow state inside the caller's transaction."""
        row = self._db.execute("""SELECT t.*,w.title AS workflow_title,
            w.state AS workflow_state
            FROM workflow_tasks t JOIN workflow_instances w
            ON w.workflow_id=t.workflow_id
            WHERE t.task_id=? AND t.organization_id=?""",
            (task_id, actor.organization_id)).fetchone()
        if row is None:
            raise DuomitError("NOT_FOUND", "Workflow task is not available")
        return row

    @staticmethod
    def _check_revision(row: sqlite3.Row, expected_revision: int) -> None:
        if row["revision"] != expected_revision:
            raise DuomitError("CONFLICT", "Task revision has changed")
        if row["workflow_state"] != "active":
            raise DuomitError("CONFLICT", "Workflow is not active")

    @staticmethod
    def _require_assignee(actor: WorkflowActor, row: sqlite3.Row) -> None:
        if row["assignee_membership_id"] != actor.membership_id:
            raise DuomitError("FORBIDDEN", "Task is assigned to another member")

    def _transition(self, actor: WorkflowActor, row: sqlite3.Row, *, state: str,
                    event_type: str, now: str, changes: dict | None = None,
                    details: dict | None = None) -> WorkflowTask:
        """Apply one guarded task transition and append its evidence."""
        changes = dict(changes or {})
        revision = row["revision"] + 1
        assignments = ", ".join(f"{column}=?" for column in changes)
        sql = "UPDATE workflow_tasks SET state=?,revision=?,updated_at=?"
        if assignments:
            sql += ", " + assignments
        sql += " WHERE task_id=? AND revision=?"
        cursor = self._db.execute(sql, (state, revision, now, *changes.values(),
                                        row["task_id"], row["revision"]))
        if cursor.rowcount != 1:
            raise DuomitError("CONFLICT", "Task revision has changed")
        self._db.execute("""UPDATE workflow_instances SET revision=revision+1,
            updated_at=? WHERE workflow_id=?""", (now, row["workflow_id"]))
        self._event(actor, row["workflow_id"], event_type, task_id=row["task_id"],
                    details={"revision": revision, "state": state, **(details or {})},
                    occurred_at=now)
        values = {key: row[key] for key in row.keys()}
        values.update(changes)
        values.update({"state": state, "revision": revision, "updated_at": now})
        return WorkflowTask(
            values["workflow_id"], values["task_id"], values["organization_id"],
            values["workflow_title"], values["title"], values["expected_result"],
            values["assignee_membership_id"], state, revision, values["created_at"], now,
            values["result_summary"], values["review_note"], values["decline_reason"],
        )

    def start_workflow(self, actor: WorkflowActor, *, title: str, objective: str,
                       first_task_title: str, expected_result: str,
                       assignee_membership_id: str,
                       source_draft_id: str | None = None) -> WorkflowTask:
        """Atomically start a Workflow with its first owned Task."""
        self._require_manager(actor)
        title = _text(title, name="workflow title", maximum=160)
        objective = _text(objective, name="workflow objective", maximum=2000)
        first_task_title = _text(first_task_title, name="task title", maximum=160)
        expected_result = _text(expected_result, name="expected result", maximum=2000)
        identifier(assignee_membership_id)
        if source_draft_id is not None:
            identifier(source_draft_id)
        workflow_id = uuid.uuid4().hex
        task_id = uuid.uuid4().hex
        now = _timestamp(self._clock())
        with self._transaction():
            if source_draft_id is not None:
                existing = self._db.execute("""SELECT t.*,w.title AS workflow_title
                    FROM workflow_instances w JOIN workflow_tasks t
                    ON t.workflow_id=w.workflow_id
                    WHERE w.organization_id=? AND w.source_draft_id=?
                    ORDER BY t.created_at,t.task_id LIMIT 1""",
                    (actor.organization_id, source_draft_id)).fetchone()
                if existing is not None:
                    return _task_from_row(existing)
            if not self._active_membership(actor.organization_id, assignee_membership_id):
                raise DuomitError("INVALID_ASSIGNMENT", "Assignee is not an active organization member")
            self._db.execute("""INSERT INTO workflow_instances
                (workflow_id,organization_id,title,objective,state,revision,
                 created_by_membership_id,created_at,updated_at,source_draft_id)
                VALUES (?, ?, ?, ?, 'active', 1, ?, ?, ?, ?)""", (
                    workflow_id, actor.organization_id, title, objective,
                    actor.membership_id, now, now, source_draft_id,
                ))
            self._db.execute("""INSERT INTO workflow_tasks
                (task_id,workflow_id,organization_id,title,expected_result,
                 assignee_membership_id,state,revision,created_at,updated_at)
                VALUES (?, ?, ?, ?, ?, ?, 'offered', 1, ?, ?)""", (
                    task_id, workflow_id, actor.organization_id, first_task_title,
                    expected_result, assignee_membership_id, now, now,
                ))
            self._event(actor, workflow_id, "workflow.started",
                        details={"title": title, "objective": objective,
                                 "source_draft_id": source_draft_id}, occurred_at=now)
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
        expected_revision = _revision(expected_revision)
        now = _timestamp(self._clock())
        with self._transaction():
            row = self._load_task(actor, task_id)
            self._require_assignee(actor, row)
            self._check_revision(row, expected_revision)
            if row["state"] != "offered":
                raise DuomitError("CONFLICT", "Task can no longer be accepted")
            return self._transition(actor, row, state="accepted",
                                    event_type="workflow.task_accepted", now=now)

    def decline_assignment(self, actor: WorkflowActor, *, task_id: str,
                           expected_revision: int, reason: str) -> WorkflowTask:
        """Assignee refuses an offered Task; responsibility returns to the manager."""
        require(isinstance(actor, WorkflowActor), "Invalid workflow actor")
        identifier(task_id)
        expected_revision = _revision(expected_revision)
        reason = _text(reason, name="decline reason", maximum=500)
        now = _timestamp(self._clock())
        with self._transaction():
            row = self._load_task(actor, task_id)
            self._require_assignee(actor, row)
            self._check_revision(row, expected_revision)
            if row["state"] != "offered":
                raise DuomitError("CONFLICT", "Task can no longer be declined")
            return self._transition(actor, row, state="declined",
                                    event_type="workflow.task_declined", now=now,
                                    changes={"decline_reason": reason},
                                    details={"reason": reason})

    def submit_task_result(self, actor: WorkflowActor, *, task_id: str,
                           expected_revision: int, result_summary: str) -> WorkflowTask:
        """Assignee submits a result; it is not complete until verified."""
        require(isinstance(actor, WorkflowActor), "Invalid workflow actor")
        identifier(task_id)
        expected_revision = _revision(expected_revision)
        result_summary = _text(result_summary, name="result summary", maximum=4000)
        now = _timestamp(self._clock())
        with self._transaction():
            row = self._load_task(actor, task_id)
            self._require_assignee(actor, row)
            self._check_revision(row, expected_revision)
            if row["state"] != "accepted":
                raise DuomitError("CONFLICT", "Only an accepted task can submit a result")
            return self._transition(actor, row, state="submitted",
                                    event_type="workflow.task_result_submitted", now=now,
                                    changes={"result_summary": result_summary},
                                    details={"result_summary": result_summary})

    def verify_task_result(self, actor: WorkflowActor, *, task_id: str,
                           expected_revision: int, decision: str,
                           note: str | None = None) -> WorkflowTask:
        """A manager other than the assignee approves or returns a submitted result."""
        self._require_manager(actor)
        identifier(task_id)
        expected_revision = _revision(expected_revision)
        require(decision in VERIFICATION_DECISIONS, "Invalid verification decision")
        if decision == "rework":
            note = _text(note, name="rework note", maximum=1000)
        elif note is None or (isinstance(note, str) and not note.strip()):
            note = None
        else:
            note = _text(note, name="review note", maximum=1000)
        now = _timestamp(self._clock())
        with self._transaction():
            row = self._load_task(actor, task_id)
            if row["assignee_membership_id"] == actor.membership_id:
                raise DuomitError("FORBIDDEN", "A task result cannot be verified by its assignee")
            self._check_revision(row, expected_revision)
            if row["state"] != "submitted":
                raise DuomitError("CONFLICT", "Only a submitted result can be verified")
            if decision == "rework":
                return self._transition(actor, row, state="accepted",
                                        event_type="workflow.task_rework_requested",
                                        now=now, changes={"review_note": note},
                                        details={"note": note})
            task = self._transition(actor, row, state="completed",
                                    event_type="workflow.task_result_verified", now=now,
                                    changes={"review_note": note},
                                    details={"note": note} if note else None)
            open_tasks = self._db.execute("""SELECT COUNT(*) FROM workflow_tasks
                WHERE workflow_id=? AND state NOT IN ('completed','cancelled')""",
                (row["workflow_id"],)).fetchone()[0]
            if open_tasks == 0:
                self._db.execute("""UPDATE workflow_instances SET state='completed',
                    revision=revision+1,updated_at=? WHERE workflow_id=?""",
                    (now, row["workflow_id"]))
                self._event(actor, row["workflow_id"], "workflow.completed",
                            details={}, occurred_at=now)
            return task

    def reassign_task(self, actor: WorkflowActor, *, task_id: str, expected_revision: int,
                      assignee_membership_id: str) -> WorkflowTask:
        """Offer a declined, unaccepted or orphaned Task to another active member."""
        self._require_manager(actor)
        identifier(task_id)
        expected_revision = _revision(expected_revision)
        identifier(assignee_membership_id)
        now = _timestamp(self._clock())
        with self._transaction():
            row = self._load_task(actor, task_id)
            self._check_revision(row, expected_revision)
            current_active = self._active_membership(actor.organization_id,
                                                     row["assignee_membership_id"])
            if not (row["state"] in ("offered", "declined")
                    or (row["state"] == "accepted" and not current_active)):
                raise DuomitError("CONFLICT", "Task responsibility cannot be reassigned now")
            if row["state"] == "offered" and row["assignee_membership_id"] == assignee_membership_id:
                raise DuomitError("CONFLICT", "Task is already offered to this member")
            if not self._active_membership(actor.organization_id, assignee_membership_id):
                raise DuomitError("INVALID_ASSIGNMENT", "Assignee is not an active organization member")
            return self._transition(
                actor, row, state="offered", event_type="workflow.task_reassigned", now=now,
                changes={"assignee_membership_id": assignee_membership_id,
                         "decline_reason": None, "result_summary": None,
                         "review_note": None},
                details={"previous_assignee_membership_id": row["assignee_membership_id"],
                         "assignee_membership_id": assignee_membership_id,
                         "previous_state": row["state"]},
            )

    def workbench(self, actor: WorkflowActor) -> dict:
        require(isinstance(actor, WorkflowActor), "Invalid workflow actor")
        with self._lock:
            rows = self._db.execute("""SELECT t.*,w.title AS workflow_title
                FROM workflow_tasks t JOIN workflow_instances w
                ON w.workflow_id=t.workflow_id
                WHERE t.organization_id=? AND t.assignee_membership_id=?
                AND t.state IN ('offered','accepted','submitted')
                ORDER BY t.updated_at DESC,t.task_id""",
                (actor.organization_id, actor.membership_id)).fetchall()
        tasks = [_task_from_row(row).to_public_dict() for row in rows]
        return {
            "summary": {
                "active_tasks": sum(item["state"] == "accepted" for item in tasks),
                "pending_decisions": sum(item["state"] == "offered" for item in tasks),
                "deliveries": sum(item["state"] == "submitted" for item in tasks),
            },
            "tasks": tasks,
        }

    def workflow_overview(self, actor: WorkflowActor) -> dict:
        """Manager projection: every Workflow in the organization with its Tasks."""
        self._require_manager(actor)
        with self._lock:
            workflows = self._db.execute("""SELECT * FROM workflow_instances
                WHERE organization_id=? ORDER BY updated_at DESC,workflow_id""",
                (actor.organization_id,)).fetchall()
            tasks = self._db.execute("""SELECT t.*,w.title AS workflow_title
                FROM workflow_tasks t
                JOIN workflow_instances w ON w.workflow_id=t.workflow_id
                WHERE t.organization_id=? ORDER BY t.created_at,t.task_id""",
                (actor.organization_id,)).fetchall()
        by_workflow: dict[str, list[dict]] = {}
        for row in tasks:
            item = _task_from_row(row).to_public_dict()
            member = self._membership_reference(actor.organization_id,
                                                row["assignee_membership_id"])
            item["assignee_display_name"] = member["display_name"] if member else None
            item["assignee_membership_state"] = (
                "active" if member and member["is_active"] else "inactive"
            )
            item["self_assigned"] = row["assignee_membership_id"] == actor.membership_id
            by_workflow.setdefault(row["workflow_id"], []).append(item)
        result = [{
            "workflow_id": row["workflow_id"],
            "title": row["title"],
            "objective": row["objective"],
            "state": row["state"],
            "revision": row["revision"],
            "created_by_membership_id": row["created_by_membership_id"],
            "created_at": row["created_at"],
            "updated_at": row["updated_at"],
            "tasks": by_workflow.get(row["workflow_id"], []),
        } for row in workflows]
        all_tasks = [task for item in result for task in item["tasks"]]
        return {
            "summary": {
                "active_workflows": sum(item["state"] == "active" for item in result),
                "awaiting_verification": sum(task["state"] == "submitted" for task in all_tasks),
                "needs_reassignment": sum(
                    task["state"] == "declined"
                    or (task["state"] in _OPEN_TASK_STATES
                        and task["assignee_membership_state"] != "active")
                    for task in all_tasks
                ),
            },
            "workflows": result,
        }

    def list_events(self, actor: WorkflowActor, workflow_id: str) -> list[dict]:
        require(isinstance(actor, WorkflowActor), "Invalid workflow actor")
        identifier(workflow_id)
        with self._lock:
            if not actor.can_manage_workflows:
                participant = self._db.execute("""SELECT 1 FROM workflow_tasks
                    WHERE organization_id=? AND workflow_id=? AND assignee_membership_id=?""",
                    (actor.organization_id, workflow_id, actor.membership_id)).fetchone()
                if participant is None:
                    raise DuomitError("NOT_FOUND", "Workflow is not available")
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
