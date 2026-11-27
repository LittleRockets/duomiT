"""Organization-scoped Workflow draft and approval governance for P3 slice A.

Identity administration does not imply business authority here. Organization
owners establish lightweight units, unit leads review drafts in their scope,
and ordinary unit members can propose work. Approved drafts are instantiated
through an idempotent Workflow command port; this module never reads identity
tables or writes Workflow lifecycle tables directly.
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
from .workflow_lifecycle import validate_dag_nodes


DRAFT_MODES = ("manual", "ai_assisted")
DRAFT_STATES = (
    "editing", "submitted", "changes_requested", "rejected", "approved", "instantiated",
)
REVIEW_DECISIONS = ("approve", "request_changes", "reject")


def _timestamp(value: datetime) -> str:
    require(isinstance(value, datetime) and value.tzinfo is not None,
            "Clock must return a timezone-aware datetime")
    return value.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


def _text(value: object, *, name: str, maximum: int) -> str:
    require(isinstance(value, str) and 1 <= len(value.strip()) <= maximum,
            f"Invalid {name}")
    return value.strip()


def _optional_text(value: object, *, name: str, maximum: int) -> str | None:
    if value is None or (isinstance(value, str) and not value.strip()):
        return None
    return _text(value, name=name, maximum=maximum)


def _revision(value: object) -> int:
    require(type(value) is int and value > 0, "Invalid draft revision")
    return value


@dataclass(frozen=True)
class GovernanceActor:
    organization_id: str
    principal_id: str
    membership_id: str
    is_organization_owner: bool = False

    def __post_init__(self):
        identifier(self.organization_id)
        identifier(self.principal_id)
        identifier(self.membership_id)
        require(type(self.is_organization_owner) is bool, "Invalid owner authority")


@dataclass(frozen=True)
class WorkflowDraft:
    draft_id: str
    organization_id: str
    unit_id: str
    created_by_membership_id: str
    project_lead_membership_id: str
    title: str
    objective: str
    first_task_title: str
    expected_result: str
    first_assignee_membership_id: str
    mode: str
    state: str
    revision: int
    review_note: str | None
    reviewed_by_membership_id: str | None
    workflow_id: str | None
    created_at: str
    updated_at: str
    parent_workflow_id: str | None = None
    nodes: tuple[dict, ...] = ()
    edit_diff: dict | None = None

    def to_public_dict(self) -> dict:
        data = self.__dict__.copy()
        data["nodes"] = [dict(node) for node in self.nodes]
        return data


def _serialize_nodes(nodes: list[dict]) -> str:
    serializable = [
        {**node, "depends_on": list(node.get("depends_on", ()))}
        for node in nodes
    ]
    return json.dumps(serializable, ensure_ascii=False, sort_keys=True,
                      separators=(",", ":"))


def _compute_edit_diff(baseline: list[dict] | None, current: list[dict], *,
                       mode: str) -> dict:
    """Summarize human edits against an AI baseline, or mark a from-scratch build."""
    if not baseline:
        return {
            "mode": mode,
            "is_from_scratch": mode == "manual",
            "node_count": len(current),
            "added_nodes": [node["node_id"] for node in current],
            "removed_nodes": [],
            "modified_nodes": [],
            "executor_changes": [],
        }
    base_map = {node["node_id"]: node for node in baseline}
    curr_map = {node["node_id"]: node for node in current}
    added = [nid for nid in curr_map if nid not in base_map]
    removed = [nid for nid in base_map if nid not in curr_map]
    modified = []
    executor_changes = []
    for nid, curr in curr_map.items():
        if nid not in base_map:
            continue
        prev = base_map[nid]
        if (prev.get("title") != curr.get("title")
                or prev.get("expected_result") != curr.get("expected_result")
                or list(prev.get("depends_on", ())) != list(curr.get("depends_on", ()))
                or prev.get("verification_criteria") != curr.get("verification_criteria")):
            modified.append(nid)
        if prev.get("executor_type", "human") != curr.get("executor_type", "human"):
            executor_changes.append({
                "node_id": nid,
                "from": prev.get("executor_type", "human"),
                "to": curr.get("executor_type", "human"),
            })
    return {
        "mode": mode,
        "is_from_scratch": False,
        "node_count": len(current),
        "added_nodes": added,
        "removed_nodes": removed,
        "modified_nodes": modified,
        "executor_changes": executor_changes,
    }


def _draft_from_row(row: sqlite3.Row) -> WorkflowDraft:
    keys = set(row.keys())
    raw_nodes = row["nodes_json"] if "nodes_json" in keys and row["nodes_json"] else None
    if raw_nodes:
        nodes = tuple(json.loads(raw_nodes))
    else:
        nodes = ({
            "node_id": "step_1",
            "title": row["first_task_title"],
            "expected_result": row["expected_result"],
            "assignee_membership_id": row["first_assignee_membership_id"],
            "executor_type": "human",
            "depends_on": [],
            "verification_criteria": None,
        },)
    raw_diff = row["edit_diff_json"] if "edit_diff_json" in keys and row["edit_diff_json"] else None
    edit_diff = json.loads(raw_diff) if raw_diff else None
    return WorkflowDraft(
        row["draft_id"], row["organization_id"], row["unit_id"],
        row["created_by_membership_id"], row["project_lead_membership_id"],
        row["title"], row["objective"], row["first_task_title"],
        row["expected_result"], row["first_assignee_membership_id"], row["mode"],
        row["state"], row["revision"], row["review_note"],
        row["reviewed_by_membership_id"], row["workflow_id"], row["created_at"],
        row["updated_at"], row["parent_workflow_id"], nodes, edit_diff,
    )


class WorkflowGovernanceStore:
    """Reference adapter for organization units and Workflow draft decisions."""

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
            CREATE TABLE IF NOT EXISTS workflow_units (
                unit_id TEXT PRIMARY KEY,
                organization_id TEXT NOT NULL,
                name TEXT NOT NULL,
                parent_unit_id TEXT REFERENCES workflow_units(unit_id),
                state TEXT NOT NULL,
                revision INTEGER NOT NULL,
                created_by_membership_id TEXT NOT NULL,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                UNIQUE(organization_id,name)
            );
            CREATE INDEX IF NOT EXISTS workflow_units_organization
                ON workflow_units(organization_id,state,name);
            CREATE TABLE IF NOT EXISTS workflow_unit_assignments (
                assignment_id TEXT PRIMARY KEY,
                organization_id TEXT NOT NULL,
                unit_id TEXT NOT NULL REFERENCES workflow_units(unit_id),
                membership_id TEXT NOT NULL,
                role TEXT NOT NULL,
                state TEXT NOT NULL,
                revision INTEGER NOT NULL,
                created_at TEXT NOT NULL,
                UNIQUE(unit_id,membership_id,role)
            );
            CREATE INDEX IF NOT EXISTS workflow_unit_assignment_member
                ON workflow_unit_assignments(organization_id,membership_id,state);
            CREATE TABLE IF NOT EXISTS workflow_drafts (
                draft_id TEXT PRIMARY KEY,
                organization_id TEXT NOT NULL,
                unit_id TEXT NOT NULL REFERENCES workflow_units(unit_id),
                created_by_membership_id TEXT NOT NULL,
                project_lead_membership_id TEXT NOT NULL,
                title TEXT NOT NULL,
                objective TEXT NOT NULL,
                first_task_title TEXT NOT NULL,
                expected_result TEXT NOT NULL,
                first_assignee_membership_id TEXT NOT NULL,
                mode TEXT NOT NULL,
                state TEXT NOT NULL,
                revision INTEGER NOT NULL,
                review_note TEXT,
                reviewed_by_membership_id TEXT,
                workflow_id TEXT,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            );
            CREATE INDEX IF NOT EXISTS workflow_drafts_owner
                ON workflow_drafts(organization_id,created_by_membership_id,state,updated_at);
            CREATE INDEX IF NOT EXISTS workflow_drafts_review
                ON workflow_drafts(organization_id,unit_id,state,updated_at);
            CREATE TABLE IF NOT EXISTS workflow_project_leads (
                workflow_id TEXT PRIMARY KEY,
                organization_id TEXT NOT NULL,
                unit_id TEXT NOT NULL,
                membership_id TEXT NOT NULL,
                source_draft_id TEXT NOT NULL UNIQUE,
                state TEXT NOT NULL,
                created_at TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS workflow_governance_events (
                event_id TEXT PRIMARY KEY,
                organization_id TEXT NOT NULL,
                stream_type TEXT NOT NULL,
                stream_id TEXT NOT NULL,
                sequence INTEGER NOT NULL,
                event_type TEXT NOT NULL,
                actor_membership_id TEXT NOT NULL,
                occurred_at TEXT NOT NULL,
                details_json TEXT NOT NULL,
                UNIQUE(stream_type,stream_id,sequence)
            );
        """)
        draft_columns = {
            row["name"] for row in self._db.execute("PRAGMA table_info(workflow_drafts)")
        }
        for column in ("parent_workflow_id", "nodes_json", "ai_baseline_nodes_json",
                       "edit_diff_json"):
            if column not in draft_columns:
                self._db.execute(f"ALTER TABLE workflow_drafts ADD COLUMN {column} TEXT")

    def close(self) -> None:
        self._db.close()

    @contextmanager
    def _transaction(self):
        with self._lock:
            self._db.execute("BEGIN IMMEDIATE")
            try:
                yield
            except BaseException:
                self._db.execute("ROLLBACK")
                raise
            else:
                self._db.execute("COMMIT")

    def _active_member(self, organization_id: str, membership_id: str) -> bool:
        if self._membership_resolver is None:
            raise DuomitError("DEPENDENCY_UNAVAILABLE", "Membership capability is unavailable")
        return self._membership_resolver(organization_id, membership_id)

    def _member_reference(self, organization_id: str, membership_id: str) -> dict | None:
        if self._membership_projector is None:
            raise DuomitError("DEPENDENCY_UNAVAILABLE",
                              "Membership projection capability is unavailable")
        return self._membership_projector(organization_id, membership_id)

    def _event(self, actor: GovernanceActor, stream_type: str, stream_id: str,
               event_type: str, *, details: dict | None = None, occurred_at: str) -> None:
        sequence = self._db.execute("""SELECT COALESCE(MAX(sequence),0)+1
            FROM workflow_governance_events WHERE stream_type=? AND stream_id=?""",
            (stream_type, stream_id)).fetchone()[0]
        self._db.execute("INSERT INTO workflow_governance_events VALUES (?,?,?,?,?,?,?,?,?)", (
            uuid.uuid4().hex, actor.organization_id, stream_type, stream_id, sequence,
            event_type, actor.membership_id, occurred_at,
            json.dumps(details or {}, ensure_ascii=False, sort_keys=True,
                       separators=(",", ":")),
        ))

    def _load_unit(self, actor: GovernanceActor, unit_id: str) -> sqlite3.Row:
        identifier(unit_id)
        row = self._db.execute("""SELECT * FROM workflow_units
            WHERE organization_id=? AND unit_id=? AND state='active'""",
            (actor.organization_id, unit_id)).fetchone()
        if row is None:
            raise DuomitError("NOT_FOUND", "Organization unit is not available")
        return row

    def _assignment_roles(self, organization_id: str, unit_id: str,
                          membership_id: str) -> tuple[str, ...]:
        rows = self._db.execute("""SELECT role FROM workflow_unit_assignments
            WHERE organization_id=? AND unit_id=? AND membership_id=? AND state='active'
            ORDER BY role""", (organization_id, unit_id, membership_id)).fetchall()
        return tuple(row["role"] for row in rows)

    def _can_review(self, actor: GovernanceActor, unit_id: str) -> bool:
        return actor.is_organization_owner or "unit_lead" in self._assignment_roles(
            actor.organization_id, unit_id, actor.membership_id
        )

    def create_unit(self, actor: GovernanceActor, *, name: str,
                    lead_membership_id: str,
                    member_membership_ids: tuple[str, ...] = (),
                    parent_unit_id: str | None = None) -> dict:
        require(isinstance(actor, GovernanceActor), "Invalid governance actor")
        if not actor.is_organization_owner:
            raise DuomitError("FORBIDDEN", "Organization ownership is required to create a unit")
        name = _text(name, name="unit name", maximum=128)
        identifier(lead_membership_id)
        require(type(member_membership_ids) is tuple,
                "Unit members must be an immutable tuple")
        for membership_id in member_membership_ids:
            identifier(membership_id)
        require(len(set(member_membership_ids)) == len(member_membership_ids),
                "Duplicate unit member")
        if parent_unit_id is not None:
            identifier(parent_unit_id)
        assigned = tuple(dict.fromkeys((lead_membership_id, *member_membership_ids)))
        if not all(self._active_member(actor.organization_id, item) for item in assigned):
            raise DuomitError("INVALID_ASSIGNMENT", "Unit members must be active")
        unit_id = uuid.uuid4().hex
        now = _timestamp(self._clock())
        with self._transaction():
            if parent_unit_id is not None:
                self._load_unit(actor, parent_unit_id)
            try:
                self._db.execute("""INSERT INTO workflow_units VALUES
                    (?,?,?,?, 'active',1,?,?,?)""", (
                    unit_id, actor.organization_id, name, parent_unit_id,
                    actor.membership_id, now, now,
                ))
            except sqlite3.IntegrityError as exc:
                raise DuomitError("CONFLICT", "An organization unit with this name exists") from exc
            for membership_id in assigned:
                roles = ("unit_lead", "unit_member") if membership_id == lead_membership_id \
                    else ("unit_member",)
                for role in roles:
                    self._db.execute("INSERT INTO workflow_unit_assignments VALUES (?,?,?,?,?,'active',1,?)", (
                        uuid.uuid4().hex, actor.organization_id, unit_id, membership_id, role, now,
                    ))
            self._event(actor, "unit", unit_id, "workflow.unit_created",
                        details={"name": name, "lead_membership_id": lead_membership_id,
                                 "member_membership_ids": list(assigned)}, occurred_at=now)
        return {"unit_id": unit_id, "organization_id": actor.organization_id,
                "name": name, "parent_unit_id": parent_unit_id, "state": "active",
                "revision": 1}

    def _require_draft_author(self, actor: GovernanceActor, row: sqlite3.Row) -> None:
        if row["created_by_membership_id"] != actor.membership_id:
            raise DuomitError("FORBIDDEN", "Only the draft author can change this draft")

    def _load_draft(self, actor: GovernanceActor, draft_id: str) -> sqlite3.Row:
        identifier(draft_id)
        row = self._db.execute("""SELECT * FROM workflow_drafts
            WHERE organization_id=? AND draft_id=?""",
            (actor.organization_id, draft_id)).fetchone()
        if row is None:
            raise DuomitError("NOT_FOUND", "Workflow draft is not available")
        return row

    def _validate_draft_assignment(self, actor: GovernanceActor, unit_id: str,
                                   assignee_membership_id: str) -> None:
        if not self._active_member(actor.organization_id, assignee_membership_id):
            raise DuomitError("INVALID_ASSIGNMENT", "Task assignee must be active")
        if not self._assignment_roles(actor.organization_id, unit_id,
                                      assignee_membership_id):
            raise DuomitError("INVALID_ASSIGNMENT", "Task assignee must belong to the unit")

    def _normalize_draft_nodes(self, actor: GovernanceActor, unit_id: str, *,
                               nodes: list[dict] | None,
                               first_task_title: str, expected_result: str,
                               first_assignee_membership_id: str) -> list[dict]:
        if nodes is None:
            first_task_title = _text(first_task_title, name="task title", maximum=160)
            expected_result = _text(expected_result, name="expected result", maximum=2000)
            identifier(first_assignee_membership_id)
            normalized = [{
                "node_id": "step_1",
                "title": first_task_title,
                "expected_result": expected_result,
                "assignee_membership_id": first_assignee_membership_id,
                "executor_type": "human",
                "depends_on": (),
                "verification_criteria": None,
            }]
        else:
            normalized = validate_dag_nodes(nodes)
        for node in normalized:
            self._validate_draft_assignment(actor, unit_id, node["assignee_membership_id"])
        return normalized

    def create_draft(self, actor: GovernanceActor, *, unit_id: str, title: str,
                     objective: str, first_task_title: str = "",
                     expected_result: str = "",
                     first_assignee_membership_id: str = "", mode: str,
                     parent_workflow_id: str | None = None,
                     nodes: list[dict] | None = None,
                     ai_baseline_nodes: list[dict] | None = None) -> WorkflowDraft:
        require(isinstance(actor, GovernanceActor), "Invalid governance actor")
        self._load_unit(actor, unit_id)
        if (not actor.is_organization_owner
                and not self._assignment_roles(actor.organization_id, unit_id,
                                               actor.membership_id)):
            raise DuomitError("FORBIDDEN", "Unit membership is required to create a draft")
        title = _text(title, name="draft title", maximum=160)
        objective = _text(objective, name="draft objective", maximum=2000)
        require(mode in DRAFT_MODES, "Invalid draft mode")
        if parent_workflow_id is not None:
            identifier(parent_workflow_id)
        normalized = self._normalize_draft_nodes(
            actor, unit_id, nodes=nodes, first_task_title=first_task_title,
            expected_result=expected_result,
            first_assignee_membership_id=first_assignee_membership_id,
        )
        baseline = validate_dag_nodes(ai_baseline_nodes) if ai_baseline_nodes is not None else None
        edit_diff = _compute_edit_diff(baseline, normalized, mode=mode)
        first = normalized[0]
        draft_id = uuid.uuid4().hex
        now = _timestamp(self._clock())
        with self._transaction():
            self._db.execute("""INSERT INTO workflow_drafts
                (draft_id,organization_id,unit_id,created_by_membership_id,
                 project_lead_membership_id,title,objective,first_task_title,
                 expected_result,first_assignee_membership_id,mode,state,revision,
                 review_note,reviewed_by_membership_id,workflow_id,created_at,updated_at,
                 parent_workflow_id,nodes_json,ai_baseline_nodes_json,edit_diff_json)
                VALUES (?,?,?,?,?,?,?,?,?,?,?,'editing',1,NULL,NULL,NULL,?,?,?,?,?,?)""", (
                draft_id, actor.organization_id, unit_id, actor.membership_id,
                actor.membership_id, title, objective, first["title"],
                first["expected_result"], first["assignee_membership_id"], mode, now, now,
                parent_workflow_id, _serialize_nodes(normalized),
                _serialize_nodes(baseline) if baseline is not None else None,
                json.dumps(edit_diff, ensure_ascii=False, sort_keys=True,
                           separators=(",", ":")),
            ))
            self._event(actor, "draft", draft_id, "workflow.draft_created",
                        details={"unit_id": unit_id, "mode": mode,
                                 "parent_workflow_id": parent_workflow_id,
                                 "node_count": len(normalized), "edit_diff": edit_diff},
                        occurred_at=now)
            row = self._load_draft(actor, draft_id)
        return _draft_from_row(row)

    def update_draft(self, actor: GovernanceActor, *, draft_id: str,
                     expected_revision: int, title: str, objective: str,
                     first_task_title: str = "", expected_result: str = "",
                     first_assignee_membership_id: str = "", mode: str,
                     parent_workflow_id: str | None = None,
                     nodes: list[dict] | None = None) -> WorkflowDraft:
        expected_revision = _revision(expected_revision)
        title = _text(title, name="draft title", maximum=160)
        objective = _text(objective, name="draft objective", maximum=2000)
        require(mode in DRAFT_MODES, "Invalid draft mode")
        if parent_workflow_id is not None:
            identifier(parent_workflow_id)
        now = _timestamp(self._clock())
        with self._transaction():
            row = self._load_draft(actor, draft_id)
            self._require_draft_author(actor, row)
            if row["revision"] != expected_revision:
                raise DuomitError("CONFLICT", "Workflow draft revision has changed")
            if row["state"] not in ("editing", "changes_requested"):
                raise DuomitError("CONFLICT", "Workflow draft cannot be edited now")
            normalized = self._normalize_draft_nodes(
                actor, row["unit_id"], nodes=nodes, first_task_title=first_task_title,
                expected_result=expected_result,
                first_assignee_membership_id=first_assignee_membership_id,
            )
            baseline = (json.loads(row["ai_baseline_nodes_json"])
                        if row["ai_baseline_nodes_json"] else None)
            edit_diff = _compute_edit_diff(baseline, normalized, mode=mode)
            first = normalized[0]
            revision = row["revision"] + 1
            self._db.execute("""UPDATE workflow_drafts SET title=?,objective=?,
                first_task_title=?,expected_result=?,first_assignee_membership_id=?,mode=?,
                parent_workflow_id=?,nodes_json=?,edit_diff_json=?,state='editing',
                revision=?,review_note=NULL,reviewed_by_membership_id=NULL,updated_at=?
                WHERE draft_id=?""", (
                title, objective, first["title"], first["expected_result"],
                first["assignee_membership_id"], mode, parent_workflow_id,
                _serialize_nodes(normalized),
                json.dumps(edit_diff, ensure_ascii=False, sort_keys=True,
                           separators=(",", ":")),
                revision, now, draft_id,
            ))
            self._event(actor, "draft", draft_id, "workflow.draft_revised",
                        details={"revision": revision,
                                 "parent_workflow_id": parent_workflow_id,
                                 "node_count": len(normalized), "edit_diff": edit_diff},
                        occurred_at=now)
            updated = self._load_draft(actor, draft_id)
        return _draft_from_row(updated)

    def advise_draft_nodes(self, actor: GovernanceActor, *, unit_id: str,
                           title: str, objective: str, mode: str,
                           nodes: list[dict] | None = None) -> dict:
        """Advisory-only node design helper; never mutates state or grants authority."""
        require(isinstance(actor, GovernanceActor), "Invalid governance actor")
        self._load_unit(actor, unit_id)
        if (not actor.is_organization_owner
                and not self._assignment_roles(actor.organization_id, unit_id,
                                               actor.membership_id)):
            raise DuomitError("FORBIDDEN", "Unit membership is required for draft advice")
        title = _text(title, name="draft title", maximum=160)
        objective = _text(objective, name="draft objective", maximum=2000)
        require(mode in DRAFT_MODES, "Invalid draft mode")
        if not nodes:
            proposed = [
                {
                    "node_id": "step_1",
                    "title": f"{title} · 需求与材料确认",
                    "expected_result": "确认业务约束、输入材料与验收口径",
                    "assignee_membership_id": actor.membership_id,
                    "executor_type": "human",
                    "depends_on": [],
                    "verification_criteria": "明确输入材料清单与目标边界",
                },
                {
                    "node_id": "step_2",
                    "title": f"{title} · 方案构建与执行",
                    "expected_result": f"围绕目标「{objective[:48]}」形成可验证交付物",
                    "assignee_membership_id": actor.membership_id,
                    "executor_type": "agent" if mode == "ai_assisted" else "human",
                    "depends_on": ["step_1"],
                    "verification_criteria": "交付物完整且附带自检证据",
                },
                {
                    "node_id": "step_3",
                    "title": f"{title} · 人工复核与汇总交付",
                    "expected_result": "完成最终复核并向上级汇总交付结论",
                    "assignee_membership_id": actor.membership_id,
                    "executor_type": "human",
                    "depends_on": ["step_2"],
                    "verification_criteria": "独立验收人确认通过",
                },
            ]
            return {
                "advisory_only": True,
                "suggested_nodes": proposed,
                "suggestions": [{
                    "severity": "info",
                    "node_id": None,
                    "message": "已生成 3 阶段建议骨架，你可以自由增删节点、修改执行者或调整依赖后再提交审核。",
                }],
            }
        normalized = validate_dag_nodes(nodes)
        suggestions: list[dict] = []
        dependents = {node["node_id"]: 0 for node in normalized}
        for node in normalized:
            for dep in node["depends_on"]:
                dependents[dep] += 1
        high_risk_terms = ("生产", "发布", "支付", "合同", "权限", "删除", "production", "deploy")
        for node in normalized:
            nid = node["node_id"]
            if not node["verification_criteria"]:
                suggestions.append({
                    "severity": "warning",
                    "node_id": nid,
                    "message": f"节点「{node['title']}」缺少明确验收标准（verification_criteria），建议补充可核对的通过条件。",
                })
            if node["executor_type"] in ("agent", "tool") and dependents[nid] == 0:
                suggestions.append({
                    "severity": "warning",
                    "node_id": nid,
                    "message": f"节点「{node['title']}」由 {node['executor_type']} 执行且处于末端，建议增加人工复核或确认独立验收人。",
                })
            combined = f"{node['title']} {node['expected_result']}".lower()
            if any(term in combined for term in high_risk_terms):
                suggestions.append({
                    "severity": "risk",
                    "node_id": nid,
                    "message": f"节点「{node['title']}」涉及高风险关键词，建议明确回滚方案与授权边界。",
                })
        if not suggestions:
            suggestions.append({
                "severity": "info",
                "node_id": None,
                "message": "节点依赖无环、验收条件与人机分工完整，可以提交上级审核。",
            })
        return {
            "advisory_only": True,
            "suggested_nodes": [
                {**node, "depends_on": list(node["depends_on"])} for node in normalized
            ],
            "suggestions": suggestions,
        }

    def list_experience_signals(self, actor: GovernanceActor) -> list[dict]:
        """Export structured human-edit diffs and from-scratch builds from instantiated drafts."""
        require(isinstance(actor, GovernanceActor), "Invalid governance actor")
        if not actor.is_organization_owner:
            raise DuomitError("FORBIDDEN", "Organization ownership is required to inspect experience signals")
        with self._lock:
            rows = self._db.execute("""SELECT * FROM workflow_drafts
                WHERE organization_id=? AND state='instantiated'
                ORDER BY updated_at DESC,draft_id""",
                (actor.organization_id,)).fetchall()
        signals = []
        for row in rows:
            draft = _draft_from_row(row)
            signals.append({
                "draft_id": draft.draft_id,
                "workflow_id": draft.workflow_id,
                "unit_id": draft.unit_id,
                "mode": draft.mode,
                "node_count": len(draft.nodes),
                "edit_diff": draft.edit_diff,
                "review_note": draft.review_note,
                "updated_at": draft.updated_at,
            })
        return signals

    def submit_draft(self, actor: GovernanceActor, *, draft_id: str,
                     expected_revision: int) -> WorkflowDraft:
        expected_revision = _revision(expected_revision)
        now = _timestamp(self._clock())
        with self._transaction():
            row = self._load_draft(actor, draft_id)
            self._require_draft_author(actor, row)
            if row["revision"] != expected_revision:
                raise DuomitError("CONFLICT", "Workflow draft revision has changed")
            if row["state"] != "editing":
                raise DuomitError("CONFLICT", "Only an editable draft can be submitted")
            for node in _draft_from_row(row).nodes:
                self._validate_draft_assignment(actor, row["unit_id"],
                                                node["assignee_membership_id"])
            revision = row["revision"] + 1
            self._db.execute("""UPDATE workflow_drafts SET state='submitted',revision=?,
                updated_at=? WHERE draft_id=?""", (revision, now, draft_id))
            self._event(actor, "draft", draft_id, "workflow.draft_submitted",
                        details={"revision": revision}, occurred_at=now)
            updated = self._load_draft(actor, draft_id)
        return _draft_from_row(updated)

    def review_draft(self, actor: GovernanceActor, *, draft_id: str,
                     expected_revision: int, decision: str, note: str | None,
                     instantiate: Callable[[WorkflowDraft], str] | None = None) -> WorkflowDraft:
        require(isinstance(actor, GovernanceActor), "Invalid governance actor")
        expected_revision = _revision(expected_revision)
        require(decision in REVIEW_DECISIONS, "Invalid review decision")
        if decision in ("request_changes", "reject"):
            note = _text(note, name="review note", maximum=1000)
        else:
            note = _optional_text(note, name="review note", maximum=1000)
            if instantiate is None:
                raise DuomitError("DEPENDENCY_UNAVAILABLE",
                                  "Workflow instantiation capability is unavailable")
        now = _timestamp(self._clock())
        with self._transaction():
            row = self._load_draft(actor, draft_id)
            if not self._can_review(actor, row["unit_id"]):
                raise DuomitError("FORBIDDEN", "Unit review permission is required")
            if row["created_by_membership_id"] == actor.membership_id:
                raise DuomitError("FORBIDDEN", "A draft cannot be reviewed by its author")
            if row["revision"] != expected_revision:
                raise DuomitError("CONFLICT", "Workflow draft revision has changed")
            if row["state"] == "approved" and decision == "approve":
                approved = _draft_from_row(row)
            else:
                if row["state"] != "submitted":
                    raise DuomitError("CONFLICT", "Only a submitted draft can be reviewed")
                target = {"approve": "approved", "request_changes": "changes_requested",
                          "reject": "rejected"}[decision]
                if decision == "approve":
                    for node in _draft_from_row(row).nodes:
                        self._validate_draft_assignment(
                            actor, row["unit_id"], node["assignee_membership_id"]
                        )
                revision = row["revision"] + 1
                self._db.execute("""UPDATE workflow_drafts SET state=?,revision=?,
                    review_note=?,reviewed_by_membership_id=?,updated_at=? WHERE draft_id=?""", (
                    target, revision, note, actor.membership_id, now, draft_id,
                ))
                self._event(actor, "draft", draft_id, f"workflow.draft_{target}",
                            details={"revision": revision, "note": note}, occurred_at=now)
                approved = _draft_from_row(self._load_draft(actor, draft_id))
        if decision != "approve":
            return approved
        workflow_id = instantiate(approved)
        identifier(workflow_id)
        completed_at = _timestamp(self._clock())
        with self._transaction():
            row = self._load_draft(actor, draft_id)
            if row["state"] == "instantiated":
                if row["workflow_id"] != workflow_id:
                    raise DuomitError("CONFLICT", "Draft is linked to another Workflow")
                return _draft_from_row(row)
            if row["state"] != "approved":
                raise DuomitError("CONFLICT", "Draft is no longer approved")
            revision = row["revision"] + 1
            self._db.execute("""UPDATE workflow_drafts SET state='instantiated',workflow_id=?,
                revision=?,updated_at=? WHERE draft_id=?""",
                (workflow_id, revision, completed_at, draft_id))
            self._db.execute("""INSERT OR IGNORE INTO workflow_project_leads VALUES
                (?,?,?,?,?,'active',?)""", (
                workflow_id, actor.organization_id, row["unit_id"],
                row["project_lead_membership_id"], draft_id, completed_at,
            ))
            self._event(actor, "draft", draft_id, "workflow.draft_instantiated",
                        details={"workflow_id": workflow_id, "revision": revision},
                        occurred_at=completed_at)
            result = self._load_draft(actor, draft_id)
        return _draft_from_row(result)

    def dashboard(self, actor: GovernanceActor) -> dict:
        require(isinstance(actor, GovernanceActor), "Invalid governance actor")
        with self._lock:
            unit_rows = self._db.execute("""SELECT * FROM workflow_units
                WHERE organization_id=? AND state='active' ORDER BY name,unit_id""",
                (actor.organization_id,)).fetchall()
            assignment_rows = self._db.execute("""SELECT * FROM workflow_unit_assignments
                WHERE organization_id=? AND state='active' ORDER BY unit_id,membership_id,role""",
                (actor.organization_id,)).fetchall()
            draft_rows = self._db.execute("""SELECT * FROM workflow_drafts
                WHERE organization_id=? ORDER BY updated_at DESC,draft_id""",
                (actor.organization_id,)).fetchall()
        actor_units = {row["unit_id"] for row in assignment_rows
                       if row["membership_id"] == actor.membership_id}
        visible_units = unit_rows if actor.is_organization_owner else [
            row for row in unit_rows if row["unit_id"] in actor_units
        ]
        unit_ids = {row["unit_id"] for row in visible_units}
        members_by_unit: dict[str, dict[str, set[str]]] = {}
        for row in assignment_rows:
            if row["unit_id"] not in unit_ids:
                continue
            members_by_unit.setdefault(row["unit_id"], {}).setdefault(
                row["membership_id"], set()
            ).add(row["role"])
        units = []
        for row in visible_units:
            members = []
            for membership_id, roles in members_by_unit.get(row["unit_id"], {}).items():
                reference = self._member_reference(actor.organization_id, membership_id)
                if reference is None:
                    continue
                members.append({"membership_id": membership_id,
                                "display_name": reference["display_name"],
                                "is_active": reference["is_active"],
                                "roles": sorted(roles)})
            units.append({"unit_id": row["unit_id"], "name": row["name"],
                          "parent_unit_id": row["parent_unit_id"],
                          "revision": row["revision"], "members": members})
        my_drafts = []
        reviews = []
        unit_names = {row["unit_id"]: row["name"] for row in unit_rows}
        for row in draft_rows:
            draft = _draft_from_row(row).to_public_dict()
            draft["unit_name"] = unit_names.get(row["unit_id"], "Unknown unit")
            author = self._member_reference(actor.organization_id,
                                            row["created_by_membership_id"])
            draft["author_display_name"] = author["display_name"] if author else None
            if row["created_by_membership_id"] == actor.membership_id:
                my_drafts.append(draft)
            if (row["state"] in ("submitted", "approved")
                    and row["created_by_membership_id"] != actor.membership_id
                    and self._can_review(actor, row["unit_id"])):
                reviews.append(draft)
        return {
            "summary": {
                "my_drafts": len(my_drafts),
                "awaiting_my_review": sum(item["state"] == "submitted" for item in reviews),
                "active_units": len(units),
            },
            "capabilities": {
                "can_create_unit": actor.is_organization_owner,
                "can_create_draft": bool(units) or actor.is_organization_owner,
            },
            "units": units,
            "my_drafts": my_drafts,
            "reviews": reviews,
        }

    def actor_scope(self, actor: GovernanceActor) -> dict:
        """Public scope port used by project/workflow views without reading governance tables."""
        require(isinstance(actor, GovernanceActor), "Invalid governance actor")
        with self._lock:
            unit_rows = self._db.execute("""SELECT unit_id,name FROM workflow_units
                WHERE organization_id=? AND state='active' ORDER BY name,unit_id""",
                (actor.organization_id,)).fetchall()
            role_rows = self._db.execute("""SELECT unit_id,role FROM workflow_unit_assignments
                WHERE organization_id=? AND membership_id=? AND state='active'
                ORDER BY unit_id,role""",
                (actor.organization_id, actor.membership_id)).fetchall()
            pending_rows = self._db.execute("""SELECT unit_id,COUNT(*) AS count
                FROM workflow_drafts
                WHERE organization_id=? AND state='submitted'
                AND created_by_membership_id!=?
                GROUP BY unit_id""",
                (actor.organization_id, actor.membership_id)).fetchall()
        lead_units = tuple(sorted({row["unit_id"] for row in role_rows if row["role"] == "unit_lead"}))
        member_units = tuple(sorted({row["unit_id"] for row in role_rows}))
        return {
            "lead_unit_ids": lead_units,
            "member_unit_ids": member_units,
            "unit_names": {row["unit_id"]: row["name"] for row in unit_rows},
            "pending_reviews_by_unit": {row["unit_id"]: row["count"] for row in pending_rows},
        }

    def list_events(self, actor: GovernanceActor, *, stream_type: str,
                    stream_id: str) -> list[dict]:
        require(stream_type in ("unit", "draft"), "Invalid governance stream")
        identifier(stream_id)
        with self._lock:
            if stream_type == "draft":
                row = self._load_draft(actor, stream_id)
                allowed = (actor.is_organization_owner
                           or row["created_by_membership_id"] == actor.membership_id
                           or self._can_review(actor, row["unit_id"]))
            else:
                self._load_unit(actor, stream_id)
                allowed = actor.is_organization_owner or bool(self._assignment_roles(
                    actor.organization_id, stream_id, actor.membership_id
                ))
            if not allowed:
                raise DuomitError("NOT_FOUND", "Governance stream is not available")
            rows = self._db.execute("""SELECT * FROM workflow_governance_events
                WHERE organization_id=? AND stream_type=? AND stream_id=?
                ORDER BY sequence""", (actor.organization_id, stream_type, stream_id)).fetchall()
        return [{"event_id": row["event_id"], "stream_type": row["stream_type"],
                 "stream_id": row["stream_id"], "sequence": row["sequence"],
                 "event_type": row["event_type"],
                 "actor_membership_id": row["actor_membership_id"],
                 "occurred_at": row["occurred_at"],
                 "details": json.loads(row["details_json"])} for row in rows]
