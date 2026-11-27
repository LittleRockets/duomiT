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
import hashlib
import json
from pathlib import Path
import sqlite3
from threading import RLock
from typing import Callable
import uuid

from .contracts import identifier
from .errors import DuomitError, require


WORKFLOW_STATES = ("active", "paused", "completed", "cancelled")
TASK_STATES = ("blocked", "offered", "accepted", "submitted", "completed", "declined", "cancelled")
VERIFICATION_DECISIONS = ("approve", "rework")
HANDOFF_DECISIONS = ("accept", "decline")
EXECUTOR_TYPES = ("human", "agent", "tool")
ARTIFACT_MEDIA_TYPES = ("text/plain", "text/markdown", "application/json", "text/csv")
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
    managed_unit_ids: tuple[str, ...] = ()

    def __post_init__(self):
        identifier(self.organization_id)
        identifier(self.principal_id)
        identifier(self.membership_id)
        require(type(self.can_manage_workflows) is bool, "Invalid workflow authority")
        require(type(self.managed_unit_ids) is tuple, "Managed units must be a tuple")
        for unit_id in self.managed_unit_ids:
            identifier(unit_id)

    def manages_unit(self, unit_id: str | None) -> bool:
        return self.can_manage_workflows or (
            unit_id is not None and unit_id in self.managed_unit_ids
        )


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
    node_id: str | None = None
    executor_type: str = "human"
    depends_on: tuple[str, ...] = ()
    progress_percent: int = 0
    progress_note: str | None = None
    handoff_target_membership_id: str | None = None
    handoff_note: str | None = None
    support_note: str | None = None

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
            "node_id": self.node_id,
            "executor_type": self.executor_type,
            "depends_on": list(self.depends_on),
            "progress_percent": self.progress_percent,
            "progress_note": self.progress_note,
            "handoff_target_membership_id": self.handoff_target_membership_id,
            "handoff_note": self.handoff_note,
            "support_note": self.support_note,
        }


def _task_from_row(row: sqlite3.Row) -> WorkflowTask:
    keys = set(row.keys())
    depends_raw = row["depends_on_json"] if "depends_on_json" in keys and row["depends_on_json"] else "[]"
    return WorkflowTask(
        row["workflow_id"], row["task_id"], row["organization_id"],
        row["workflow_title"], row["title"], row["expected_result"],
        row["assignee_membership_id"], row["state"], row["revision"],
        row["created_at"], row["updated_at"], row["result_summary"],
        row["review_note"], row["decline_reason"],
        row["node_id"] if "node_id" in keys else None,
        (row["executor_type"] if "executor_type" in keys and row["executor_type"] else "human"),
        tuple(json.loads(depends_raw)),
        int(row["progress_percent"]) if "progress_percent" in keys and row["progress_percent"] is not None else 0,
        row["progress_note"] if "progress_note" in keys else None,
        row["handoff_target_membership_id"] if "handoff_target_membership_id" in keys else None,
        row["handoff_note"] if "handoff_note" in keys else None,
        row["support_note"] if "support_note" in keys else None,
    )


def validate_dag_nodes(nodes: list[dict]) -> list[dict]:
    """Validate and topologically sort workflow DAG nodes; reject cycles or unknown deps."""
    require(isinstance(nodes, list) and 1 <= len(nodes) <= 50,
            "Workflow must contain between 1 and 50 nodes")
    normalized: dict[str, dict] = {}
    order: list[str] = []
    for raw in nodes:
        require(isinstance(raw, dict), "Each workflow node must be an object")
        node_id = identifier(raw.get("node_id"))
        require(node_id not in normalized, f"Duplicate node_id: {node_id}")
        title = _text(raw.get("title"), name="task title", maximum=160)
        expected_result = _text(raw.get("expected_result"), name="expected result", maximum=2000)
        assignee = identifier(raw.get("assignee_membership_id"))
        executor_type = raw.get("executor_type", "human")
        require(executor_type in EXECUTOR_TYPES, "Invalid executor_type")
        deps_raw = raw.get("depends_on", ())
        require(isinstance(deps_raw, (list, tuple)), "depends_on must be a list")
        deps: list[str] = []
        for dep in deps_raw:
            dep_id = identifier(dep)
            require(dep_id != node_id, "Node cannot depend on itself")
            if dep_id not in deps:
                deps.append(dep_id)
        criteria = raw.get("verification_criteria")
        if criteria is not None and (not isinstance(criteria, str) or not criteria.strip()):
            criteria = None
        elif criteria is not None:
            criteria = _text(criteria, name="verification criteria", maximum=1000)
        normalized[node_id] = {
            "node_id": node_id,
            "title": title,
            "expected_result": expected_result,
            "assignee_membership_id": assignee,
            "executor_type": executor_type,
            "depends_on": tuple(deps),
            "verification_criteria": criteria,
        }
        order.append(node_id)
    for node in normalized.values():
        for dep in node["depends_on"]:
            require(dep in normalized, f"Unknown dependency node_id: {dep}")
    # Kahn's topological sort to detect cycles deterministically.
    in_degree = {nid: len(normalized[nid]["depends_on"]) for nid in order}
    dependents: dict[str, list[str]] = {nid: [] for nid in order}
    for nid in order:
        for dep in normalized[nid]["depends_on"]:
            dependents[dep].append(nid)
    queue = [nid for nid in order if in_degree[nid] == 0]
    sorted_ids: list[str] = []
    while queue:
        current = queue.pop(0)
        sorted_ids.append(current)
        for nxt in dependents[current]:
            in_degree[nxt] -= 1
            if in_degree[nxt] == 0:
                queue.append(nxt)
    require(len(sorted_ids) == len(order), "Workflow nodes contain a dependency cycle")
    return [normalized[nid] for nid in sorted_ids]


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
        # Additive migration for databases created by earlier P3 slices.
        for column, col_type in (
            ("result_summary", "TEXT"),
            ("review_note", "TEXT"),
            ("decline_reason", "TEXT"),
            ("node_id", "TEXT"),
            ("executor_type", "TEXT NOT NULL DEFAULT 'human'"),
            ("depends_on_json", "TEXT NOT NULL DEFAULT '[]'"),
            ("progress_percent", "INTEGER NOT NULL DEFAULT 0"),
            ("progress_note", "TEXT"),
            ("handoff_target_membership_id", "TEXT"),
            ("handoff_note", "TEXT"),
            ("support_note", "TEXT"),
        ):
            if column not in task_columns:
                self._db.execute(f"ALTER TABLE workflow_tasks ADD COLUMN {column} {col_type}")
        workflow_columns = {
            row["name"] for row in self._db.execute("PRAGMA table_info(workflow_instances)")
        }
        if "source_draft_id" not in workflow_columns:
            self._db.execute("ALTER TABLE workflow_instances ADD COLUMN source_draft_id TEXT")
        if "parent_workflow_id" not in workflow_columns:
            self._db.execute(
                "ALTER TABLE workflow_instances ADD COLUMN parent_workflow_id TEXT "
                "REFERENCES workflow_instances(workflow_id)"
            )
        if "unit_id" not in workflow_columns:
            self._db.execute("ALTER TABLE workflow_instances ADD COLUMN unit_id TEXT")
        self._db.execute("""CREATE UNIQUE INDEX IF NOT EXISTS workflow_source_draft
            ON workflow_instances(organization_id,source_draft_id)
            WHERE source_draft_id IS NOT NULL""")
        self._db.execute("""CREATE INDEX IF NOT EXISTS workflow_instances_parent
            ON workflow_instances(organization_id,parent_workflow_id)""")
        self._db.execute("""CREATE INDEX IF NOT EXISTS workflow_instances_unit
            ON workflow_instances(organization_id,unit_id)""")
        self._db.executescript("""
            CREATE TABLE IF NOT EXISTS workflow_project_projections (
                workflow_id TEXT PRIMARY KEY,
                organization_id TEXT NOT NULL,
                parent_workflow_id TEXT,
                unit_id TEXT,
                title TEXT NOT NULL,
                objective TEXT NOT NULL,
                state TEXT NOT NULL,
                total_tasks INTEGER NOT NULL,
                completed_tasks INTEGER NOT NULL,
                submitted_tasks INTEGER NOT NULL,
                accepted_tasks INTEGER NOT NULL,
                offered_tasks INTEGER NOT NULL,
                declined_tasks INTEGER NOT NULL,
                child_count INTEGER NOT NULL,
                completed_child_count INTEGER NOT NULL,
                verified_progress_pct INTEGER NOT NULL,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            );
            CREATE INDEX IF NOT EXISTS workflow_project_projections_org
                ON workflow_project_projections(organization_id,parent_workflow_id,updated_at);
            CREATE TABLE IF NOT EXISTS workflow_workbench_projections (
                task_id TEXT PRIMARY KEY,
                workflow_id TEXT NOT NULL,
                organization_id TEXT NOT NULL,
                workflow_title TEXT NOT NULL,
                title TEXT NOT NULL,
                expected_result TEXT NOT NULL,
                assignee_membership_id TEXT NOT NULL,
                state TEXT NOT NULL,
                revision INTEGER NOT NULL,
                result_summary TEXT,
                review_note TEXT,
                decline_reason TEXT,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            );
            CREATE INDEX IF NOT EXISTS workflow_workbench_projections_assignee
                ON workflow_workbench_projections(
                    organization_id,assignee_membership_id,state,updated_at
                );
        """)
        wb_columns = {
            row["name"] for row in self._db.execute("PRAGMA table_info(workflow_workbench_projections)")
        }
        for column, col_type in (
            ("node_id", "TEXT"),
            ("executor_type", "TEXT NOT NULL DEFAULT 'human'"),
            ("depends_on_json", "TEXT NOT NULL DEFAULT '[]'"),
            ("progress_percent", "INTEGER NOT NULL DEFAULT 0"),
            ("progress_note", "TEXT"),
            ("handoff_target_membership_id", "TEXT"),
            ("handoff_note", "TEXT"),
            ("support_note", "TEXT"),
        ):
            if column not in wb_columns:
                self._db.execute(
                    f"ALTER TABLE workflow_workbench_projections ADD COLUMN {column} {col_type}"
                )
        self._db.executescript("""
            CREATE TABLE IF NOT EXISTS workflow_task_artifacts (
                artifact_id TEXT PRIMARY KEY,
                organization_id TEXT NOT NULL,
                workflow_id TEXT NOT NULL REFERENCES workflow_instances(workflow_id),
                task_id TEXT NOT NULL REFERENCES workflow_tasks(task_id),
                title TEXT NOT NULL,
                media_type TEXT NOT NULL,
                content TEXT NOT NULL,
                content_sha256 TEXT NOT NULL,
                byte_size INTEGER NOT NULL,
                submitted_by_membership_id TEXT NOT NULL,
                created_at TEXT NOT NULL
            );
            CREATE INDEX IF NOT EXISTS workflow_task_artifacts_task
                ON workflow_task_artifacts(organization_id,task_id,created_at);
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
    def _require_manager(actor: WorkflowActor, unit_id: str | None = None) -> None:
        require(isinstance(actor, WorkflowActor), "Invalid workflow actor")
        if not actor.manages_unit(unit_id):
            raise DuomitError("FORBIDDEN", "Workflow management permission is required")

    def _load_task(self, actor: WorkflowActor, task_id: str) -> sqlite3.Row:
        """Load a task and its Workflow state inside the caller's transaction."""
        row = self._db.execute("""SELECT t.*,w.title AS workflow_title,
            w.state AS workflow_state,w.unit_id AS unit_id,
            w.parent_workflow_id AS parent_workflow_id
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
            values.get("node_id"), values.get("executor_type") or "human",
            tuple(json.loads(values.get("depends_on_json") or "[]")),
            int(values.get("progress_percent") or 0), values.get("progress_note"),
            values.get("handoff_target_membership_id"), values.get("handoff_note"),
            values.get("support_note"),
        )

    def _unblock_downstream_tasks(self, actor: WorkflowActor, workflow_id: str,
                                  now: str) -> None:
        """Promote blocked tasks to offered once all their upstream tasks are completed."""
        rows = self._db.execute("""SELECT task_id,state,revision,depends_on_json
            FROM workflow_tasks WHERE organization_id=? AND workflow_id=?""",
            (actor.organization_id, workflow_id)).fetchall()
        completed_ids = {r["task_id"] for r in rows if r["state"] == "completed"}
        for row in rows:
            if row["state"] != "blocked":
                continue
            deps = json.loads(row["depends_on_json"] or "[]")
            if deps and all(dep in completed_ids for dep in deps):
                new_rev = row["revision"] + 1
                self._db.execute("""UPDATE workflow_tasks SET state='offered',revision=?,
                    updated_at=? WHERE task_id=? AND revision=?""",
                    (new_rev, now, row["task_id"], row["revision"]))
                self._event(actor, workflow_id, "workflow.task_unblocked",
                            task_id=row["task_id"],
                            details={"revision": new_rev, "state": "offered"},
                            occurred_at=now)

    def _try_complete_workflow(self, actor: WorkflowActor, workflow_id: str,
                               now: str) -> None:
        """Complete a workflow only when all its tasks and child workflows are settled."""
        row = self._db.execute("""SELECT workflow_id,state,parent_workflow_id
            FROM workflow_instances WHERE organization_id=? AND workflow_id=?""",
            (actor.organization_id, workflow_id)).fetchone()
        if row is None or row["state"] != "active":
            return
        open_tasks = self._db.execute("""SELECT COUNT(*) FROM workflow_tasks
            WHERE workflow_id=? AND state NOT IN ('completed','cancelled')""",
            (workflow_id,)).fetchone()[0]
        open_children = self._db.execute("""SELECT COUNT(*) FROM workflow_instances
            WHERE organization_id=? AND parent_workflow_id=?
            AND state NOT IN ('completed','cancelled')""",
            (actor.organization_id, workflow_id)).fetchone()[0]
        if open_tasks != 0 or open_children != 0:
            return
        self._db.execute("""UPDATE workflow_instances SET state='completed',
            revision=revision+1,updated_at=? WHERE workflow_id=?""",
            (now, workflow_id))
        self._event(actor, workflow_id, "workflow.completed",
                    details={}, occurred_at=now)
        parent_id = row["parent_workflow_id"]
        if parent_id is not None:
            self._db.execute("""UPDATE workflow_instances SET revision=revision+1,
                updated_at=? WHERE workflow_id=?""", (now, parent_id))
            self._event(actor, parent_id, "workflow.child_completed",
                        details={"child_workflow_id": workflow_id}, occurred_at=now)
            self._try_complete_workflow(actor, parent_id, now)

    def _rebuild_projections_locked(self, organization_id: str) -> dict:
        """Rebuild workbench and project rollup tables strictly from workflow_events."""
        events = self._db.execute("""SELECT * FROM workflow_events
            WHERE organization_id=? ORDER BY workflow_id,sequence""",
            (organization_id,)).fetchall()
        workflows: dict[str, dict] = {}
        tasks: dict[str, dict] = {}
        for row in events:
            details = json.loads(row["details_json"])
            event_type = row["event_type"]
            workflow_id = row["workflow_id"]
            task_id = row["task_id"]
            occurred_at = row["occurred_at"]
            if event_type == "workflow.started":
                workflows[workflow_id] = {
                    "workflow_id": workflow_id,
                    "organization_id": organization_id,
                    "parent_workflow_id": details.get("parent_workflow_id"),
                    "unit_id": details.get("unit_id"),
                    "title": details.get("title", ""),
                    "objective": details.get("objective", ""),
                    "state": "active",
                    "created_at": occurred_at,
                    "updated_at": occurred_at,
                }
            elif event_type == "workflow.completed":
                if workflow_id in workflows:
                    workflows[workflow_id]["state"] = "completed"
                    workflows[workflow_id]["updated_at"] = occurred_at
            elif event_type == "workflow.cancelled":
                if workflow_id in workflows:
                    workflows[workflow_id]["state"] = "cancelled"
                    workflows[workflow_id]["updated_at"] = occurred_at
            elif event_type in ("workflow.child_started", "workflow.child_completed"):
                if workflow_id in workflows:
                    workflows[workflow_id]["updated_at"] = occurred_at
            elif event_type in ("workflow.task_offered", "workflow.task_blocked") and task_id:
                wf = workflows.get(workflow_id)
                tasks[task_id] = {
                    "task_id": task_id,
                    "workflow_id": workflow_id,
                    "organization_id": organization_id,
                    "workflow_title": wf["title"] if wf else "",
                    "title": details.get("title", ""),
                    "expected_result": details.get("expected_result", ""),
                    "assignee_membership_id": details.get("assignee_membership_id", ""),
                    "state": "blocked" if event_type == "workflow.task_blocked" else "offered",
                    "revision": 1,
                    "result_summary": None,
                    "review_note": None,
                    "decline_reason": None,
                    "node_id": details.get("node_id"),
                    "executor_type": details.get("executor_type", "human"),
                    "depends_on_json": json.dumps(details.get("depends_on", []),
                                                  separators=(",", ":")),
                    "progress_percent": 0,
                    "progress_note": None,
                    "handoff_target_membership_id": None,
                    "handoff_note": None,
                    "support_note": None,
                    "created_at": occurred_at,
                    "updated_at": occurred_at,
                }
                if wf:
                    wf["updated_at"] = occurred_at
            elif task_id and task_id in tasks:
                item = tasks[task_id]
                item["revision"] = details.get("revision", item["revision"] + 1)
                item["updated_at"] = occurred_at
                if workflow_id in workflows:
                    workflows[workflow_id]["updated_at"] = occurred_at
                if event_type == "workflow.task_unblocked":
                    item["state"] = "offered"
                elif event_type == "workflow.task_accepted":
                    item["state"] = "accepted"
                elif event_type == "workflow.task_declined":
                    item["state"] = "declined"
                    item["decline_reason"] = details.get("reason")
                elif event_type == "workflow.task_progress_reported":
                    item["progress_percent"] = int(details.get("progress_percent", 0))
                    item["progress_note"] = details.get("note")
                elif event_type == "workflow.task_support_requested":
                    item["support_note"] = details.get("reason")
                elif event_type == "workflow.task_artifact_submitted":
                    pass
                elif event_type == "workflow.task_handoff_requested":
                    item["handoff_target_membership_id"] = details.get("target_membership_id")
                    item["handoff_note"] = details.get("note")
                elif event_type == "workflow.task_handoff_accepted":
                    item["assignee_membership_id"] = details.get(
                        "assignee_membership_id", item["assignee_membership_id"]
                    )
                    item["handoff_target_membership_id"] = None
                    item["handoff_note"] = None
                elif event_type == "workflow.task_handoff_declined":
                    item["handoff_target_membership_id"] = None
                    item["handoff_note"] = None
                elif event_type == "workflow.task_result_submitted":
                    item["state"] = "submitted"
                    item["result_summary"] = details.get("result_summary")
                    item["handoff_target_membership_id"] = None
                    item["handoff_note"] = None
                    item["support_note"] = None
                elif event_type == "workflow.task_rework_requested":
                    item["state"] = "accepted"
                    item["review_note"] = details.get("note")
                elif event_type == "workflow.task_result_verified":
                    item["state"] = "completed"
                    item["review_note"] = details.get("note")
                elif event_type == "workflow.task_cancelled":
                    item["state"] = "cancelled"
                    item["handoff_target_membership_id"] = None
                    item["handoff_note"] = None
                    item["support_note"] = None
                elif event_type == "workflow.task_reassigned":
                    item["state"] = "offered"
                    item["assignee_membership_id"] = details.get(
                        "assignee_membership_id", item["assignee_membership_id"]
                    )
                    item["decline_reason"] = None
                    item["result_summary"] = None
                    item["review_note"] = None
                    item["handoff_target_membership_id"] = None
                    item["handoff_note"] = None
                    item["support_note"] = None

        children_by_parent: dict[str, list[str]] = {}
        for wf_id, wf in workflows.items():
            parent_id = wf["parent_workflow_id"]
            if parent_id and parent_id in workflows:
                children_by_parent.setdefault(parent_id, []).append(wf_id)
        tasks_by_workflow: dict[str, list[dict]] = {}
        for item in tasks.values():
            tasks_by_workflow.setdefault(item["workflow_id"], []).append(item)

        rollup_cache: dict[str, dict] = {}

        def compute_rollup(wf_id: str) -> dict:
            if wf_id in rollup_cache:
                return rollup_cache[wf_id]
            own = tasks_by_workflow.get(wf_id, [])
            counts = {
                "total": len(own),
                "completed": sum(t["state"] == "completed" for t in own),
                "submitted": sum(t["state"] == "submitted" for t in own),
                "accepted": sum(t["state"] == "accepted" for t in own),
                "offered": sum(t["state"] == "offered" for t in own),
                "declined": sum(t["state"] == "declined" for t in own),
            }
            direct_children = children_by_parent.get(wf_id, [])
            for child_id in direct_children:
                sub = compute_rollup(child_id)
                for key in counts:
                    counts[key] += sub[key]
            counts["child_count"] = len(direct_children)
            counts["completed_child_count"] = sum(
                workflows[cid]["state"] == "completed" for cid in direct_children
            )
            counts["verified_progress_pct"] = (
                int(round((counts["completed"] * 100) / counts["total"]))
                if counts["total"] > 0 else 0
            )
            rollup_cache[wf_id] = counts
            return counts

        self._db.execute(
            "DELETE FROM workflow_project_projections WHERE organization_id=?",
            (organization_id,),
        )
        self._db.execute(
            "DELETE FROM workflow_workbench_projections WHERE organization_id=?",
            (organization_id,),
        )
        for wf_id, wf in workflows.items():
            stats = compute_rollup(wf_id)
            self._db.execute("""INSERT INTO workflow_project_projections VALUES
                (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""", (
                wf_id, organization_id, wf["parent_workflow_id"], wf["unit_id"],
                wf["title"], wf["objective"], wf["state"],
                stats["total"], stats["completed"], stats["submitted"],
                stats["accepted"], stats["offered"], stats["declined"],
                stats["child_count"], stats["completed_child_count"],
                stats["verified_progress_pct"], wf["created_at"], wf["updated_at"],
            ))
        workbench_count = 0
        for item in tasks.values():
            if item["state"] in _OPEN_TASK_STATES:
                workbench_count += 1
                self._db.execute("""INSERT INTO workflow_workbench_projections
                    (task_id,workflow_id,organization_id,workflow_title,title,
                     expected_result,assignee_membership_id,state,revision,
                     result_summary,review_note,decline_reason,created_at,updated_at,
                     node_id,executor_type,depends_on_json,progress_percent,progress_note,
                     handoff_target_membership_id,handoff_note,support_note)
                    VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""", (
                    item["task_id"], item["workflow_id"], organization_id,
                    item["workflow_title"], item["title"], item["expected_result"],
                    item["assignee_membership_id"], item["state"], item["revision"],
                    item["result_summary"], item["review_note"], item["decline_reason"],
                    item["created_at"], item["updated_at"],
                    item["node_id"], item["executor_type"], item["depends_on_json"],
                    item["progress_percent"], item["progress_note"],
                    item["handoff_target_membership_id"], item["handoff_note"],
                    item["support_note"],
                ))
        return {
            "workflows": len(workflows),
            "workbench_tasks": workbench_count,
            "events_replayed": len(events),
        }

    def rebuild_projections(self, actor: WorkflowActor) -> dict:
        """Delete and rebuild workbench and project projections strictly from events."""
        self._require_manager(actor)
        with self._transaction():
            return self._rebuild_projections_locked(actor.organization_id)

    def start_workflow(self, actor: WorkflowActor, *, title: str, objective: str,
                       first_task_title: str = "", expected_result: str = "",
                       assignee_membership_id: str = "",
                       source_draft_id: str | None = None,
                       parent_workflow_id: str | None = None,
                       unit_id: str | None = None,
                       tasks: list[dict] | None = None) -> WorkflowTask:
        """Atomically start a Workflow with one or more DAG-validated owned Tasks."""
        if unit_id is not None:
            identifier(unit_id)
        self._require_manager(actor, unit_id)
        title = _text(title, name="workflow title", maximum=160)
        objective = _text(objective, name="workflow objective", maximum=2000)
        if tasks is None:
            first_task_title = _text(first_task_title, name="task title", maximum=160)
            expected_result = _text(expected_result, name="expected result", maximum=2000)
            identifier(assignee_membership_id)
            normalized_nodes = [{
                "node_id": "step_1",
                "title": first_task_title,
                "expected_result": expected_result,
                "assignee_membership_id": assignee_membership_id,
                "executor_type": "human",
                "depends_on": (),
                "verification_criteria": None,
            }]
        else:
            normalized_nodes = validate_dag_nodes(tasks)
        if source_draft_id is not None:
            identifier(source_draft_id)
        if parent_workflow_id is not None:
            identifier(parent_workflow_id)
        workflow_id = uuid.uuid4().hex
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
            if parent_workflow_id is not None:
                parent = self._db.execute("""SELECT workflow_id,state,unit_id
                    FROM workflow_instances
                    WHERE organization_id=? AND workflow_id=?""",
                    (actor.organization_id, parent_workflow_id)).fetchone()
                if parent is None:
                    raise DuomitError("NOT_FOUND", "Parent workflow is not available")
                if parent["state"] != "active":
                    raise DuomitError("CONFLICT", "Parent workflow is not active")
                if unit_id is None and parent["unit_id"] is not None:
                    unit_id = parent["unit_id"]
            for node in normalized_nodes:
                if not self._active_membership(actor.organization_id,
                                               node["assignee_membership_id"]):
                    raise DuomitError("INVALID_ASSIGNMENT",
                                      "Assignee is not an active organization member")
            self._db.execute("""INSERT INTO workflow_instances
                (workflow_id,organization_id,title,objective,state,revision,
                 created_by_membership_id,created_at,updated_at,source_draft_id,
                 parent_workflow_id,unit_id)
                VALUES (?, ?, ?, ?, 'active', 1, ?, ?, ?, ?, ?, ?)""", (
                    workflow_id, actor.organization_id, title, objective,
                    actor.membership_id, now, now, source_draft_id,
                    parent_workflow_id, unit_id,
                ))
            self._event(actor, workflow_id, "workflow.started",
                        details={"title": title, "objective": objective,
                                 "source_draft_id": source_draft_id,
                                 "parent_workflow_id": parent_workflow_id,
                                 "unit_id": unit_id}, occurred_at=now)
            node_to_task_id = {node["node_id"]: uuid.uuid4().hex for node in normalized_nodes}
            created_tasks: list[WorkflowTask] = []
            for node in normalized_nodes:
                task_id = node_to_task_id[node["node_id"]]
                dep_task_ids = tuple(node_to_task_id[dep] for dep in node["depends_on"])
                initial_state = "blocked" if dep_task_ids else "offered"
                depends_json = json.dumps(list(dep_task_ids), separators=(",", ":"))
                self._db.execute("""INSERT INTO workflow_tasks
                    (task_id,workflow_id,organization_id,title,expected_result,
                     assignee_membership_id,state,revision,created_at,updated_at,
                     node_id,executor_type,depends_on_json)
                    VALUES (?, ?, ?, ?, ?, ?, ?, 1, ?, ?, ?, ?, ?)""", (
                        task_id, workflow_id, actor.organization_id, node["title"],
                        node["expected_result"], node["assignee_membership_id"],
                        initial_state, now, now, node["node_id"],
                        node["executor_type"], depends_json,
                    ))
                self._event(
                    actor, workflow_id,
                    "workflow.task_blocked" if dep_task_ids else "workflow.task_offered",
                    task_id=task_id,
                    details={"title": node["title"],
                             "node_id": node["node_id"],
                             "executor_type": node["executor_type"],
                             "depends_on": list(dep_task_ids),
                             "assignee_membership_id": node["assignee_membership_id"],
                             "expected_result": node["expected_result"]},
                    occurred_at=now,
                )
                created_tasks.append(WorkflowTask(
                    workflow_id, task_id, actor.organization_id, title,
                    node["title"], node["expected_result"], node["assignee_membership_id"],
                    initial_state, 1, now, now,
                    node_id=node["node_id"], executor_type=node["executor_type"],
                    depends_on=dep_task_ids,
                ))
            if parent_workflow_id is not None:
                self._db.execute("""UPDATE workflow_instances SET revision=revision+1,
                    updated_at=? WHERE workflow_id=?""", (now, parent_workflow_id))
                self._event(actor, parent_workflow_id, "workflow.child_started",
                            details={"child_workflow_id": workflow_id, "title": title,
                                     "unit_id": unit_id}, occurred_at=now)
            self._rebuild_projections_locked(actor.organization_id)
        return created_tasks[0]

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
            task = self._transition(actor, row, state="accepted",
                                    event_type="workflow.task_accepted", now=now)
            self._rebuild_projections_locked(actor.organization_id)
            return task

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
            task = self._transition(actor, row, state="declined",
                                    event_type="workflow.task_declined", now=now,
                                    changes={"decline_reason": reason},
                                    details={"reason": reason})
            self._rebuild_projections_locked(actor.organization_id)
            return task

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
            task = self._transition(actor, row, state="submitted",
                                    event_type="workflow.task_result_submitted", now=now,
                                    changes={"result_summary": result_summary,
                                             "handoff_target_membership_id": None,
                                             "handoff_note": None,
                                             "support_note": None},
                                    details={"result_summary": result_summary})
            self._rebuild_projections_locked(actor.organization_id)
            return task

    def verify_task_result(self, actor: WorkflowActor, *, task_id: str,
                           expected_revision: int, decision: str,
                           note: str | None = None) -> WorkflowTask:
        """A manager other than the assignee approves or returns a submitted result."""
        require(isinstance(actor, WorkflowActor), "Invalid workflow actor")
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
            self._require_manager(actor, row["unit_id"])
            if row["assignee_membership_id"] == actor.membership_id:
                raise DuomitError("FORBIDDEN", "A task result cannot be verified by its assignee")
            self._check_revision(row, expected_revision)
            if row["state"] != "submitted":
                raise DuomitError("CONFLICT", "Only a submitted result can be verified")
            if decision == "rework":
                task = self._transition(actor, row, state="accepted",
                                        event_type="workflow.task_rework_requested",
                                        now=now, changes={"review_note": note},
                                        details={"note": note})
                self._rebuild_projections_locked(actor.organization_id)
                return task
            task = self._transition(actor, row, state="completed",
                                    event_type="workflow.task_result_verified", now=now,
                                    changes={"review_note": note},
                                    details={"note": note} if note else None)
            self._unblock_downstream_tasks(actor, row["workflow_id"], now)
            self._try_complete_workflow(actor, row["workflow_id"], now)
            self._rebuild_projections_locked(actor.organization_id)
            return task

    def report_task_progress(self, actor: WorkflowActor, *, task_id: str,
                             expected_revision: int, progress_percent: int,
                             note: str) -> WorkflowTask:
        """Assignee reports progress without being able to mark the task completed."""
        require(isinstance(actor, WorkflowActor), "Invalid workflow actor")
        identifier(task_id)
        expected_revision = _revision(expected_revision)
        require(type(progress_percent) is int and 0 <= progress_percent <= 100,
                "Invalid progress percent")
        note = _text(note, name="progress note", maximum=2000)
        now = _timestamp(self._clock())
        with self._transaction():
            row = self._load_task(actor, task_id)
            self._require_assignee(actor, row)
            self._check_revision(row, expected_revision)
            if row["state"] != "accepted":
                raise DuomitError("CONFLICT", "Progress can only be reported on an accepted task")
            task = self._transition(
                actor, row, state="accepted",
                event_type="workflow.task_progress_reported", now=now,
                changes={"progress_percent": progress_percent, "progress_note": note},
                details={"progress_percent": progress_percent, "note": note},
            )
            self._rebuild_projections_locked(actor.organization_id)
            return task

    def request_task_support(self, actor: WorkflowActor, *, task_id: str,
                             expected_revision: int, reason: str) -> WorkflowTask:
        """Assignee requests support/unblocking on an accepted Task without dropping ownership."""
        require(isinstance(actor, WorkflowActor), "Invalid workflow actor")
        identifier(task_id)
        expected_revision = _revision(expected_revision)
        reason = _text(reason, name="support reason", maximum=2000)
        now = _timestamp(self._clock())
        with self._transaction():
            row = self._load_task(actor, task_id)
            self._require_assignee(actor, row)
            self._check_revision(row, expected_revision)
            if row["state"] != "accepted":
                raise DuomitError("CONFLICT", "Support can only be requested on an accepted task")
            task = self._transition(
                actor, row, state="accepted",
                event_type="workflow.task_support_requested", now=now,
                changes={"support_note": reason},
                details={"reason": reason},
            )
            self._rebuild_projections_locked(actor.organization_id)
            return task

    def submit_task_artifact(self, actor: WorkflowActor, *, task_id: str,
                             expected_revision: int, title: str,
                             media_type: str, content: str) -> dict:
        """Attach an immutable content-addressed Artifact to an accepted Workflow Task."""
        require(isinstance(actor, WorkflowActor), "Invalid workflow actor")
        identifier(task_id)
        expected_revision = _revision(expected_revision)
        title = _text(title, name="artifact title", maximum=160)
        require(media_type in ARTIFACT_MEDIA_TYPES, "Unsupported artifact media type")
        require(isinstance(content, str) and len(content.strip()) > 0,
                "Artifact content cannot be empty")
        encoded = content.encode("utf-8")
        require(len(encoded) <= 65536, "Artifact exceeds size limit")
        digest = hashlib.sha256(encoded).hexdigest()
        artifact_id = uuid.uuid4().hex
        now = _timestamp(self._clock())
        with self._transaction():
            row = self._load_task(actor, task_id)
            self._require_assignee(actor, row)
            self._check_revision(row, expected_revision)
            if row["state"] != "accepted":
                raise DuomitError("CONFLICT", "Artifacts can only be submitted on an accepted task")
            self._db.execute("""INSERT INTO workflow_task_artifacts VALUES
                (?,?,?,?,?,?,?,?,?,?,?)""", (
                artifact_id, actor.organization_id, row["workflow_id"], task_id,
                title, media_type, content, digest, len(encoded),
                actor.membership_id, now,
            ))
            task = self._transition(
                actor, row, state="accepted",
                event_type="workflow.task_artifact_submitted", now=now,
                details={"artifact_id": artifact_id, "title": title,
                         "media_type": media_type, "content_sha256": digest,
                         "byte_size": len(encoded)},
            )
            self._rebuild_projections_locked(actor.organization_id)
        return {
            "artifact": {
                "artifact_id": artifact_id,
                "workflow_id": row["workflow_id"],
                "task_id": task_id,
                "title": title,
                "media_type": media_type,
                "content_sha256": digest,
                "byte_size": len(encoded),
                "submitted_by_membership_id": actor.membership_id,
                "created_at": now,
            },
            "workflow_task": task.to_public_dict(),
        }

    def list_task_artifacts(self, actor: WorkflowActor, *, task_id: str) -> list[dict]:
        """List immutable Artifacts for a Task strictly within authorized visibility scope."""
        require(isinstance(actor, WorkflowActor), "Invalid workflow actor")
        identifier(task_id)
        with self._lock:
            row = self._db.execute("""SELECT t.*,w.unit_id AS unit_id
                FROM workflow_tasks t JOIN workflow_instances w
                ON w.workflow_id=t.workflow_id
                WHERE t.organization_id=? AND t.task_id=?""",
                (actor.organization_id, task_id)).fetchone()
            if row is None:
                raise DuomitError("NOT_FOUND", "Workflow task is not available")
            allowed = (
                actor.manages_unit(row["unit_id"])
                or row["assignee_membership_id"] == actor.membership_id
                or row["handoff_target_membership_id"] == actor.membership_id
            )
            if not allowed:
                raise DuomitError("NOT_FOUND", "Workflow task is not available")
            rows = self._db.execute("""SELECT * FROM workflow_task_artifacts
                WHERE organization_id=? AND task_id=? ORDER BY created_at,artifact_id""",
                (actor.organization_id, task_id)).fetchall()
        return [{
            "artifact_id": r["artifact_id"],
            "workflow_id": r["workflow_id"],
            "task_id": r["task_id"],
            "title": r["title"],
            "media_type": r["media_type"],
            "content": r["content"],
            "content_sha256": r["content_sha256"],
            "byte_size": r["byte_size"],
            "submitted_by_membership_id": r["submitted_by_membership_id"],
            "created_at": r["created_at"],
        } for r in rows]

    def request_task_handoff(self, actor: WorkflowActor, *, task_id: str,
                             expected_revision: int, target_membership_id: str,
                             note: str) -> WorkflowTask:
        """Request handoff; original assignee retains responsibility until target accepts."""
        require(isinstance(actor, WorkflowActor), "Invalid workflow actor")
        identifier(task_id)
        expected_revision = _revision(expected_revision)
        identifier(target_membership_id)
        note = _text(note, name="handoff note", maximum=1000)
        require(target_membership_id != actor.membership_id,
                "Cannot hand off a task to yourself")
        now = _timestamp(self._clock())
        with self._transaction():
            row = self._load_task(actor, task_id)
            self._require_assignee(actor, row)
            self._check_revision(row, expected_revision)
            if row["state"] != "accepted":
                raise DuomitError("CONFLICT", "Only an accepted task can request handoff")
            if not self._active_membership(actor.organization_id, target_membership_id):
                raise DuomitError("INVALID_ASSIGNMENT",
                                  "Handoff target is not an active organization member")
            task = self._transition(
                actor, row, state="accepted",
                event_type="workflow.task_handoff_requested", now=now,
                changes={"handoff_target_membership_id": target_membership_id,
                         "handoff_note": note},
                details={"target_membership_id": target_membership_id, "note": note},
            )
            self._rebuild_projections_locked(actor.organization_id)
            return task

    def respond_task_handoff(self, actor: WorkflowActor, *, task_id: str,
                             expected_revision: int, decision: str,
                             note: str | None = None) -> WorkflowTask:
        """Handoff target accepts (atomically transferring ownership) or declines."""
        require(isinstance(actor, WorkflowActor), "Invalid workflow actor")
        identifier(task_id)
        expected_revision = _revision(expected_revision)
        require(decision in HANDOFF_DECISIONS, "Invalid handoff decision")
        if decision == "decline":
            note = _text(note, name="handoff decline reason", maximum=1000)
        elif note is None or (isinstance(note, str) and not note.strip()):
            note = None
        else:
            note = _text(note, name="handoff note", maximum=1000)
        now = _timestamp(self._clock())
        with self._transaction():
            row = self._load_task(actor, task_id)
            if row["handoff_target_membership_id"] != actor.membership_id:
                raise DuomitError("FORBIDDEN", "No pending handoff for this member")
            self._check_revision(row, expected_revision)
            if row["state"] != "accepted":
                raise DuomitError("CONFLICT", "Task is no longer eligible for handoff")
            if decision == "accept":
                if not self._active_membership(actor.organization_id, actor.membership_id):
                    raise DuomitError("INVALID_ASSIGNMENT", "Handoff target is not active")
                task = self._transition(
                    actor, row, state="accepted",
                    event_type="workflow.task_handoff_accepted", now=now,
                    changes={"assignee_membership_id": actor.membership_id,
                             "handoff_target_membership_id": None,
                             "handoff_note": None},
                    details={"previous_assignee_membership_id": row["assignee_membership_id"],
                             "assignee_membership_id": actor.membership_id,
                             "note": note},
                )
            else:
                task = self._transition(
                    actor, row, state="accepted",
                    event_type="workflow.task_handoff_declined", now=now,
                    changes={"handoff_target_membership_id": None,
                             "handoff_note": None},
                    details={"reason": note},
                )
            self._rebuild_projections_locked(actor.organization_id)
            return task

    def cancel_workflow(self, actor: WorkflowActor, *, workflow_id: str,
                        reason: str) -> dict:
        """Cancel an active Workflow, its open Tasks, and any active descendant Workflows."""
        require(isinstance(actor, WorkflowActor), "Invalid workflow actor")
        identifier(workflow_id)
        reason = _text(reason, name="cancellation reason", maximum=1000)
        now = _timestamp(self._clock())
        with self._transaction():
            root = self._db.execute("""SELECT * FROM workflow_instances
                WHERE organization_id=? AND workflow_id=?""",
                (actor.organization_id, workflow_id)).fetchone()
            if root is None:
                raise DuomitError("NOT_FOUND", "Workflow is not available")
            self._require_manager(actor, root["unit_id"])
            if root["state"] != "active":
                raise DuomitError("CONFLICT", "Only an active workflow can be cancelled")

            # Collect subtree to cancel bottom-up.
            to_cancel: list[str] = []
            stack = [workflow_id]
            while stack:
                current = stack.pop()
                to_cancel.append(current)
                children = self._db.execute("""SELECT workflow_id FROM workflow_instances
                    WHERE organization_id=? AND parent_workflow_id=? AND state='active'""",
                    (actor.organization_id, current)).fetchall()
                for child in children:
                    stack.append(child["workflow_id"])

            cancelled_tasks = 0
            for wf_id in reversed(to_cancel):
                open_rows = self._db.execute("""SELECT task_id,revision FROM workflow_tasks
                    WHERE organization_id=? AND workflow_id=?
                    AND state NOT IN ('completed','cancelled')""",
                    (actor.organization_id, wf_id)).fetchall()
                for t_row in open_rows:
                    new_rev = t_row["revision"] + 1
                    self._db.execute("""UPDATE workflow_tasks SET state='cancelled',
                        revision=?,handoff_target_membership_id=NULL,handoff_note=NULL,
                        updated_at=? WHERE task_id=?""", (new_rev, now, t_row["task_id"]))
                    self._event(actor, wf_id, "workflow.task_cancelled",
                                task_id=t_row["task_id"],
                                details={"revision": new_rev, "reason": reason},
                                occurred_at=now)
                    cancelled_tasks += 1
                self._db.execute("""UPDATE workflow_instances SET state='cancelled',
                    revision=revision+1,updated_at=? WHERE workflow_id=?""",
                    (now, wf_id))
                self._event(actor, wf_id, "workflow.cancelled",
                            details={"reason": reason}, occurred_at=now)
            if root["parent_workflow_id"] is not None:
                self._try_complete_workflow(actor, root["parent_workflow_id"], now)
            self._rebuild_projections_locked(actor.organization_id)
        return {"workflow_id": workflow_id, "state": "cancelled",
                "cancelled_workflows": len(to_cancel), "cancelled_tasks": cancelled_tasks}

    def reassign_task(self, actor: WorkflowActor, *, task_id: str, expected_revision: int,
                      assignee_membership_id: str) -> WorkflowTask:
        """Offer a declined, unaccepted or orphaned Task to another active member."""
        require(isinstance(actor, WorkflowActor), "Invalid workflow actor")
        identifier(task_id)
        expected_revision = _revision(expected_revision)
        identifier(assignee_membership_id)
        now = _timestamp(self._clock())
        with self._transaction():
            row = self._load_task(actor, task_id)
            self._require_manager(actor, row["unit_id"])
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
            task = self._transition(
                actor, row, state="offered", event_type="workflow.task_reassigned", now=now,
                changes={"assignee_membership_id": assignee_membership_id,
                         "decline_reason": None, "result_summary": None,
                         "review_note": None},
                details={"previous_assignee_membership_id": row["assignee_membership_id"],
                         "assignee_membership_id": assignee_membership_id,
                         "previous_state": row["state"]},
            )
            self._rebuild_projections_locked(actor.organization_id)
            return task

    def workbench(self, actor: WorkflowActor) -> dict:
        require(isinstance(actor, WorkflowActor), "Invalid workflow actor")
        with self._lock:
            rows = self._db.execute("""SELECT *
                FROM workflow_workbench_projections
                WHERE organization_id=? AND assignee_membership_id=?
                AND state IN ('offered','accepted','submitted')
                ORDER BY updated_at DESC,task_id""",
                (actor.organization_id, actor.membership_id)).fetchall()
            handoff_rows = self._db.execute("""SELECT *
                FROM workflow_workbench_projections
                WHERE organization_id=? AND handoff_target_membership_id=?
                AND state='accepted'
                ORDER BY updated_at DESC,task_id""",
                (actor.organization_id, actor.membership_id)).fetchall()
        tasks = [_task_from_row(row).to_public_dict() for row in rows]
        handoffs = [_task_from_row(row).to_public_dict() for row in handoff_rows]
        result = {
            "summary": {
                "active_tasks": sum(item["state"] == "accepted" for item in tasks),
                "pending_decisions": sum(item["state"] == "offered" for item in tasks),
                "deliveries": sum(item["state"] == "submitted" for item in tasks),
            },
            "tasks": tasks,
        }
        if handoffs:
            result["pending_handoffs"] = handoffs
        return result

    def workflow_overview(self, actor: WorkflowActor) -> dict:
        """Manager projection: Workflows in the actor's managed scope with their Tasks."""
        require(isinstance(actor, WorkflowActor), "Invalid workflow actor")
        if not actor.can_manage_workflows and not actor.managed_unit_ids:
            raise DuomitError("FORBIDDEN", "Workflow management permission is required")
        with self._lock:
            workflows = self._db.execute("""SELECT * FROM workflow_instances
                WHERE organization_id=? ORDER BY updated_at DESC,workflow_id""",
                (actor.organization_id,)).fetchall()
            if not actor.can_manage_workflows:
                workflows = [row for row in workflows if row["unit_id"] in actor.managed_unit_ids]
            allowed_ids = {row["workflow_id"] for row in workflows}
            tasks = self._db.execute("""SELECT t.*,w.title AS workflow_title
                FROM workflow_tasks t
                JOIN workflow_instances w ON w.workflow_id=t.workflow_id
                WHERE t.organization_id=? ORDER BY t.created_at,t.task_id""",
                (actor.organization_id,)).fetchall()
        by_workflow: dict[str, list[dict]] = {}
        for row in tasks:
            if row["workflow_id"] not in allowed_ids:
                continue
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
            "parent_workflow_id": row["parent_workflow_id"],
            "unit_id": row["unit_id"],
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

    def project_view(self, actor: WorkflowActor, *,
                     unit_names: dict[str, str] | None = None,
                     pending_reviews_by_unit: dict[str, int] | None = None) -> dict:
        """Layered project management projection tailored to executive, lead, or member scope."""
        require(isinstance(actor, WorkflowActor), "Invalid workflow actor")
        unit_names = unit_names or {}
        pending_reviews_by_unit = pending_reviews_by_unit or {}
        if actor.can_manage_workflows:
            view_level = "executive"
        elif actor.managed_unit_ids:
            view_level = "lead"
        else:
            view_level = "member"

        with self._lock:
            proj_rows = self._db.execute("""SELECT * FROM workflow_project_projections
                WHERE organization_id=? ORDER BY updated_at DESC,workflow_id""",
                (actor.organization_id,)).fetchall()
            task_rows = self._db.execute("""SELECT t.*,w.title AS workflow_title
                FROM workflow_tasks t JOIN workflow_instances w
                ON w.workflow_id=t.workflow_id
                WHERE t.organization_id=? ORDER BY t.created_at,t.task_id""",
                (actor.organization_id,)).fetchall()

        proj_by_id = {row["workflow_id"]: dict(row) for row in proj_rows}
        children_map: dict[str, list[str]] = {}
        for wf_id, row in proj_by_id.items():
            parent_id = row["parent_workflow_id"]
            if parent_id and parent_id in proj_by_id:
                children_map.setdefault(parent_id, []).append(wf_id)

        if view_level == "executive":
            visible_ids = set(proj_by_id)
        elif view_level == "lead":
            visible_ids = {
                wf_id for wf_id, row in proj_by_id.items()
                if row["unit_id"] in actor.managed_unit_ids
            }
            # Include descendant child workflows under visible unit workflows.
            stack = list(visible_ids)
            while stack:
                current = stack.pop()
                for child_id in children_map.get(current, []):
                    if child_id not in visible_ids:
                        visible_ids.add(child_id)
                        stack.append(child_id)
        else:
            visible_ids = {
                row["workflow_id"] for row in task_rows
                if row["assignee_membership_id"] == actor.membership_id
            }

        tasks_by_wf: dict[str, list[dict]] = {}
        for row in task_rows:
            wf_id = row["workflow_id"]
            if wf_id not in visible_ids:
                continue
            if view_level == "member" and row["assignee_membership_id"] != actor.membership_id:
                continue
            item = _task_from_row(row).to_public_dict()
            member = self._membership_reference(actor.organization_id,
                                                row["assignee_membership_id"])
            item["assignee_display_name"] = member["display_name"] if member else None
            item["assignee_membership_state"] = (
                "active" if member and member["is_active"] else "inactive"
            )
            item["self_assigned"] = row["assignee_membership_id"] == actor.membership_id
            tasks_by_wf.setdefault(wf_id, []).append(item)

        def build_node(wf_id: str) -> dict:
            row = proj_by_id[wf_id]
            child_nodes = [
                build_node(cid) for cid in children_map.get(wf_id, [])
                if cid in visible_ids
            ]
            unit_id = row["unit_id"]
            node = {
                "workflow_id": wf_id,
                "parent_workflow_id": row["parent_workflow_id"],
                "unit_id": unit_id,
                "unit_name": unit_names.get(unit_id) if unit_id else None,
                "title": row["title"],
                "objective": row["objective"],
                "state": row["state"],
                "total_tasks": row["total_tasks"],
                "completed_tasks": row["completed_tasks"],
                "submitted_tasks": row["submitted_tasks"],
                "accepted_tasks": row["accepted_tasks"],
                "offered_tasks": row["offered_tasks"],
                "declined_tasks": row["declined_tasks"],
                "child_count": row["child_count"],
                "completed_child_count": row["completed_child_count"],
                "verified_progress_pct": row["verified_progress_pct"],
                "updated_at": row["updated_at"],
                "children": child_nodes,
                "tasks": tasks_by_wf.get(wf_id, []),
            }
            return node

        roots = [
            build_node(wf_id) for wf_id in proj_by_id
            if wf_id in visible_ids
            and (proj_by_id[wf_id]["parent_workflow_id"] not in visible_ids)
        ]

        if view_level == "executive":
            pending_reviews = sum(pending_reviews_by_unit.values())
        elif view_level == "lead":
            pending_reviews = sum(
                pending_reviews_by_unit.get(uid, 0) for uid in actor.managed_unit_ids
            )
        else:
            pending_reviews = 0

        if view_level == "member":
            my_tasks = [t for wf_id in visible_ids for t in tasks_by_wf.get(wf_id, [])]
            verified_done = sum(t["state"] == "completed" for t in my_tasks)
            submitted_pending = sum(t["state"] == "submitted" for t in my_tasks)
            needs_attention = sum(t["state"] == "offered" for t in my_tasks)
        else:
            verified_done = sum(node["completed_tasks"] for node in roots)
            submitted_pending = sum(node["submitted_tasks"] for node in roots)
            needs_attention = sum(node["declined_tasks"] for node in roots) + pending_reviews

        return {
            "view_level": view_level,
            "summary": {
                "projects": len(roots),
                "active_workflows": sum(
                    proj_by_id[wf_id]["state"] == "active" for wf_id in visible_ids
                ),
                "verified_completed_tasks": verified_done,
                "submitted_pending_verification": submitted_pending,
                "needs_attention": needs_attention,
                "pending_draft_reviews": pending_reviews,
            },
            "projects": roots,
        }

    def list_events(self, actor: WorkflowActor, workflow_id: str) -> list[dict]:
        require(isinstance(actor, WorkflowActor), "Invalid workflow actor")
        identifier(workflow_id)
        with self._lock:
            wf = self._db.execute("""SELECT unit_id FROM workflow_instances
                WHERE organization_id=? AND workflow_id=?""",
                (actor.organization_id, workflow_id)).fetchone()
            if not actor.can_manage_workflows:
                manages_wf = wf is not None and actor.manages_unit(wf["unit_id"])
                participant = self._db.execute("""SELECT 1 FROM workflow_tasks
                    WHERE organization_id=? AND workflow_id=? AND assignee_membership_id=?""",
                    (actor.organization_id, workflow_id, actor.membership_id)).fetchone()
                if not manages_wf and participant is None:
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
