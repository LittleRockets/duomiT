"""Replaceable ExperiencePort for per-domain experience loops and .exp packages.

Inspired by LittleRockets/AgentExperience (ADR-0002):
* Completion is never equated with success; only verified outcomes produce
  activatable candidates.
* Lifecycle is strictly ``candidate -> validated -> active`` with quarantine
  and deprecation; imported packages always enter ``quarantined`` first.
* Each capability domain owns its own isolated ``(organization_id, domain)``
  namespace; there is no central pool that swallows domain-private experience.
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
from typing import Any, Protocol
import uuid

from .contracts import identifier
from .errors import DuomitError, require


EXPERIENCE_STATES = ("candidate", "validated", "active", "quarantined", "deprecated")
EXPERIENCE_DOMAINS = ("need", "workflow", "builder", "run", "enterprise")


def _timestamp(value: datetime) -> str:
    require(isinstance(value, datetime) and value.tzinfo is not None,
            "Clock must return a timezone-aware datetime")
    return value.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


def _capability_id(value: str) -> str:
    require(isinstance(value, str) and 3 <= len(value) <= 128 and "/" in value and "@" in value,
            "Invalid capability_id (expected <domain>/<action>@<major>)")
    domain, rest = value.split("/", 1)
    action, major = rest.rsplit("@", 1)
    identifier(domain)
    identifier(action)
    require(major.isdigit() and int(major) > 0, "Invalid capability major version")
    return value


def _canonical_sha256(payload: Any) -> str:
    encoded = json.dumps(payload, ensure_ascii=False, sort_keys=True,
                         separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


@dataclass(frozen=True)
class ExperienceRunHandle:
    run_id: str
    organization_id: str
    domain: str
    capability_id: str
    task_summary: str
    parent_run_id: str | None = None


@dataclass(frozen=True)
class ExperienceAdvice:
    abstained: bool
    items: tuple[dict, ...]
    reason: str

    def to_public_dict(self) -> dict:
        return {
            "abstained": self.abstained,
            "items": [dict(item) for item in self.items],
            "reason": self.reason,
        }


@dataclass(frozen=True)
class ExperienceCandidate:
    experience_id: str
    organization_id: str
    domain: str
    capability_id: str
    baseline_version: str
    delta: dict
    state: str
    evidence_refs: tuple[str, ...]
    revision: int
    created_at: str
    updated_at: str

    def to_public_dict(self) -> dict:
        return {
            "experience_id": self.experience_id,
            "organization_id": self.organization_id,
            "domain": self.domain,
            "capability_id": self.capability_id,
            "baseline_version": self.baseline_version,
            "delta": dict(self.delta),
            "state": self.state,
            "evidence_refs": list(self.evidence_refs),
            "revision": self.revision,
            "created_at": self.created_at,
            "updated_at": self.updated_at,
        }


class ExperiencePort(Protocol):
    """Domain-neutral port; implementations can be swapped without changing Workflows."""

    def start_run(self, organization_id: str, domain: str, capability_id: str,
                  task_summary: str, *,
                  parent_run_id: str | None = None) -> ExperienceRunHandle: ...

    def select_advice(self, run: ExperienceRunHandle, *,
                      max_items: int = 3) -> ExperienceAdvice: ...

    def observe(self, run: ExperienceRunHandle, event_type: str,
                details: dict | None = None) -> None: ...

    def record_feedback(self, run: ExperienceRunHandle, *,
                        experience_id: str | None = None,
                        accepted: bool, note: str = "") -> None: ...

    def complete_run(self, run: ExperienceRunHandle, *, verified_success: bool,
                     result_summary: str, baseline_version: str = "1",
                     candidate_delta: dict | None = None,
                     evidence_refs: tuple[str, ...] = ()) -> dict: ...

    def validate_candidate(self, organization_id: str, domain: str,
                           experience_id: str, *, passed: bool,
                           note: str = "") -> ExperienceCandidate: ...

    def activate_experience(self, organization_id: str, domain: str,
                            experience_id: str) -> ExperienceCandidate: ...

    def quarantine_experience(self, organization_id: str, domain: str,
                              experience_id: str, *, reason: str) -> ExperienceCandidate: ...

    def list_experiences(self, organization_id: str, domain: str, *,
                         state: str | None = None) -> list[dict]: ...

    def export_package(self, organization_id: str, domain: str, *,
                       name: str, version: str, publisher: str) -> dict: ...

    def mount_package(self, organization_id: str, domain: str, package: dict, *,
                      registered_capabilities: set[str]) -> dict: ...


class ReferenceExperienceStore:
    """Zero-dependency SQLite reference implementation of ExperiencePort."""

    def __init__(self, database: str | Path = ":memory:", *, clock=None):
        self._clock = clock or (lambda: datetime.now(timezone.utc))
        self._lock = RLock()
        self._db = sqlite3.connect(str(database), isolation_level=None, timeout=5,
                                   check_same_thread=False)
        self._db.row_factory = sqlite3.Row
        self._db.executescript("""
            CREATE TABLE IF NOT EXISTS experience_runs (
                run_id TEXT PRIMARY KEY,
                organization_id TEXT NOT NULL,
                domain TEXT NOT NULL,
                capability_id TEXT NOT NULL,
                parent_run_id TEXT,
                task_summary TEXT NOT NULL,
                status TEXT NOT NULL,
                verified_success INTEGER,
                result_summary TEXT,
                started_at TEXT NOT NULL,
                completed_at TEXT
            );
            CREATE TABLE IF NOT EXISTS experience_events (
                event_id TEXT PRIMARY KEY,
                run_id TEXT NOT NULL,
                organization_id TEXT NOT NULL,
                domain TEXT NOT NULL,
                event_type TEXT NOT NULL,
                details_json TEXT NOT NULL,
                occurred_at TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS experience_records (
                experience_id TEXT PRIMARY KEY,
                organization_id TEXT NOT NULL,
                domain TEXT NOT NULL,
                capability_id TEXT NOT NULL,
                baseline_version TEXT NOT NULL,
                delta_json TEXT NOT NULL,
                state TEXT NOT NULL,
                evidence_refs_json TEXT NOT NULL,
                revision INTEGER NOT NULL,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            );
            CREATE INDEX IF NOT EXISTS experience_records_scope
                ON experience_records(organization_id,domain,capability_id,state);
        """)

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

    @staticmethod
    def _row_to_candidate(row: sqlite3.Row) -> ExperienceCandidate:
        return ExperienceCandidate(
            row["experience_id"], row["organization_id"], row["domain"],
            row["capability_id"], row["baseline_version"],
            json.loads(row["delta_json"]), row["state"],
            tuple(json.loads(row["evidence_refs_json"])),
            row["revision"], row["created_at"], row["updated_at"],
        )

    def start_run(self, organization_id: str, domain: str, capability_id: str,
                  task_summary: str, *,
                  parent_run_id: str | None = None) -> ExperienceRunHandle:
        identifier(organization_id)
        require(domain in EXPERIENCE_DOMAINS, "Invalid experience domain")
        _capability_id(capability_id)
        require(isinstance(task_summary, str) and 1 <= len(task_summary.strip()) <= 1000,
                "Invalid task summary")
        if parent_run_id is not None:
            identifier(parent_run_id)
        run_id = uuid.uuid4().hex
        now = _timestamp(self._clock())
        with self._transaction():
            self._db.execute("""INSERT INTO experience_runs VALUES
                (?,?,?,?,?,?,'running',NULL,NULL,?,NULL)""", (
                run_id, organization_id, domain, capability_id, parent_run_id,
                task_summary.strip(), now,
            ))
        return ExperienceRunHandle(run_id, organization_id, domain, capability_id,
                                   task_summary.strip(), parent_run_id)

    def select_advice(self, run: ExperienceRunHandle, *,
                      max_items: int = 3) -> ExperienceAdvice:
        require(type(max_items) is int and 1 <= max_items <= 20, "Invalid max_items")
        with self._lock:
            rows = self._db.execute("""SELECT * FROM experience_records
                WHERE organization_id=? AND domain=? AND capability_id=? AND state='active'
                ORDER BY updated_at DESC,experience_id LIMIT ?""",
                (run.organization_id, run.domain, run.capability_id, max_items)).fetchall()
        if not rows:
            return ExperienceAdvice(
                abstained=True, items=(),
                reason="No active verified experience matches this domain capability",
            )
        items = tuple(
            {"experience_id": row["experience_id"],
             "baseline_version": row["baseline_version"],
             "delta": json.loads(row["delta_json"]),
             "revision": row["revision"]}
            for row in rows
        )
        return ExperienceAdvice(abstained=False, items=items,
                                reason="Matched active domain-scoped experience")

    def observe(self, run: ExperienceRunHandle, event_type: str,
                details: dict | None = None) -> None:
        require(isinstance(event_type, str) and 1 <= len(event_type) <= 128,
                "Invalid observation event type")
        now = _timestamp(self._clock())
        with self._transaction():
            self._db.execute("INSERT INTO experience_events VALUES (?,?,?,?,?,?,?)", (
                uuid.uuid4().hex, run.run_id, run.organization_id, run.domain,
                event_type, json.dumps(details or {}, ensure_ascii=False, sort_keys=True,
                                       separators=(",", ":")), now,
            ))

    def record_feedback(self, run: ExperienceRunHandle, *,
                        experience_id: str | None = None,
                        accepted: bool, note: str = "") -> None:
        require(type(accepted) is bool, "Feedback accepted must be boolean")
        if experience_id is not None:
            identifier(experience_id)
        self.observe(run, "experience.feedback", {
            "experience_id": experience_id, "accepted": accepted, "note": note,
        })

    def complete_run(self, run: ExperienceRunHandle, *, verified_success: bool,
                     result_summary: str, baseline_version: str = "1",
                     candidate_delta: dict | None = None,
                     evidence_refs: tuple[str, ...] = ()) -> dict:
        require(type(verified_success) is bool, "verified_success must be boolean")
        require(isinstance(result_summary, str) and 1 <= len(result_summary.strip()) <= 2000,
                "Invalid result summary")
        identifier(baseline_version)
        now = _timestamp(self._clock())
        candidate_id: str | None = None
        with self._transaction():
            self._db.execute("""UPDATE experience_runs SET status='completed',
                verified_success=?,result_summary=?,completed_at=? WHERE run_id=?""", (
                1 if verified_success else 0, result_summary.strip(), now, run.run_id,
            ))
            # Only verified outcomes with a concrete strategy delta create a candidate.
            if verified_success and candidate_delta:
                require(isinstance(candidate_delta, dict), "candidate_delta must be an object")
                candidate_id = uuid.uuid4().hex
                refs = list(dict.fromkeys((run.run_id, *evidence_refs)))
                self._db.execute("""INSERT INTO experience_records VALUES
                    (?,?,?,?,?,?,'candidate',?,1,?,?)""", (
                    candidate_id, run.organization_id, run.domain, run.capability_id,
                    baseline_version,
                    json.dumps(candidate_delta, ensure_ascii=False, sort_keys=True,
                               separators=(",", ":")),
                    json.dumps(refs, ensure_ascii=False, separators=(",", ":")),
                    now, now,
                ))
        return {"run_id": run.run_id, "verified_success": verified_success,
                "candidate_experience_id": candidate_id}

    def _transition_record(self, organization_id: str, domain: str,
                           experience_id: str, *, allowed_from: tuple[str, ...],
                           target: str) -> ExperienceCandidate:
        identifier(organization_id)
        require(domain in EXPERIENCE_DOMAINS, "Invalid experience domain")
        identifier(experience_id)
        now = _timestamp(self._clock())
        with self._transaction():
            row = self._db.execute("""SELECT * FROM experience_records
                WHERE organization_id=? AND domain=? AND experience_id=?""",
                (organization_id, domain, experience_id)).fetchone()
            if row is None:
                raise DuomitError("NOT_FOUND", "Experience record is not available in this domain")
            if row["state"] not in allowed_from:
                raise DuomitError("CONFLICT",
                                  f"Cannot transition experience from {row['state']} to {target}")
            self._db.execute("""UPDATE experience_records SET state=?,revision=revision+1,
                updated_at=? WHERE experience_id=?""", (target, now, experience_id))
            updated = self._db.execute(
                "SELECT * FROM experience_records WHERE experience_id=?", (experience_id,)
            ).fetchone()
        return self._row_to_candidate(updated)

    def validate_candidate(self, organization_id: str, domain: str,
                           experience_id: str, *, passed: bool,
                           note: str = "") -> ExperienceCandidate:
        require(type(passed) is bool, "passed must be boolean")
        target = "validated" if passed else "quarantined"
        return self._transition_record(
            organization_id, domain, experience_id,
            allowed_from=("candidate", "quarantined"), target=target,
        )

    def activate_experience(self, organization_id: str, domain: str,
                            experience_id: str) -> ExperienceCandidate:
        return self._transition_record(
            organization_id, domain, experience_id,
            allowed_from=("validated",), target="active",
        )

    def quarantine_experience(self, organization_id: str, domain: str,
                              experience_id: str, *, reason: str) -> ExperienceCandidate:
        require(isinstance(reason, str) and len(reason.strip()) > 0,
                "Quarantine reason is required")
        return self._transition_record(
            organization_id, domain, experience_id,
            allowed_from=("candidate", "validated", "active"), target="quarantined",
        )

    def list_experiences(self, organization_id: str, domain: str, *,
                         state: str | None = None) -> list[dict]:
        identifier(organization_id)
        require(domain in EXPERIENCE_DOMAINS, "Invalid experience domain")
        if state is not None:
            require(state in EXPERIENCE_STATES, "Invalid experience state")
        with self._lock:
            if state is None:
                rows = self._db.execute("""SELECT * FROM experience_records
                    WHERE organization_id=? AND domain=?
                    ORDER BY updated_at DESC,experience_id""",
                    (organization_id, domain)).fetchall()
            else:
                rows = self._db.execute("""SELECT * FROM experience_records
                    WHERE organization_id=? AND domain=? AND state=?
                    ORDER BY updated_at DESC,experience_id""",
                    (organization_id, domain, state)).fetchall()
        return [self._row_to_candidate(row).to_public_dict() for row in rows]

    def export_package(self, organization_id: str, domain: str, *,
                       name: str, version: str, publisher: str) -> dict:
        """Export only validated or active domain experience as a checksummed .exp payload."""
        identifier(organization_id)
        require(domain in EXPERIENCE_DOMAINS, "Invalid experience domain")
        identifier(name)
        identifier(version)
        require(isinstance(publisher, str) and 1 <= len(publisher.strip()) <= 128,
                "Invalid publisher")
        with self._lock:
            rows = self._db.execute("""SELECT * FROM experience_records
                WHERE organization_id=? AND domain=? AND state IN ('validated','active')
                ORDER BY experience_id""", (organization_id, domain)).fetchall()
        entries = [{
            "source_experience_id": row["experience_id"],
            "capability_id": row["capability_id"],
            "baseline_version": row["baseline_version"],
            "delta": json.loads(row["delta_json"]),
            "evidence_refs": json.loads(row["evidence_refs_json"]),
        } for row in rows]
        body = {
            "format": "duomit.exp/1",
            "name": name,
            "version": version,
            "publisher": publisher.strip(),
            "source_organization_id": organization_id,
            "domain": domain,
            "entries": entries,
        }
        return {**body, "sha256": _canonical_sha256(body)}

    def mount_package(self, organization_id: str, domain: str, package: dict, *,
                      registered_capabilities: set[str]) -> dict:
        """Verify checksum and capability bindings; imported entries always start quarantined."""
        identifier(organization_id)
        require(domain in EXPERIENCE_DOMAINS, "Invalid experience domain")
        require(isinstance(package, dict) and package.get("format") == "duomit.exp/1",
                "Unsupported experience package format")
        expected_sha = package.get("sha256")
        body = {k: v for k, v in package.items() if k != "sha256"}
        if not expected_sha or _canonical_sha256(body) != expected_sha:
            raise DuomitError("INTEGRITY_ERROR", "Experience package checksum mismatch")
        if body.get("domain") != domain:
            raise DuomitError("INVALID_CONTRACT",
                              "Package domain does not match target capability domain")
        now = _timestamp(self._clock())
        mounted = 0
        bindings: list[dict] = []
        with self._transaction():
            for entry in body.get("entries", []):
                cap = _capability_id(entry["capability_id"])
                compatible = cap in registered_capabilities
                bindings.append({"required": cap, "bound": compatible})
                if not compatible:
                    continue
                new_id = uuid.uuid4().hex
                self._db.execute("""INSERT INTO experience_records VALUES
                    (?,?,?,?,?,?,'quarantined',?,1,?,?)""", (
                    new_id, organization_id, domain, cap, entry["baseline_version"],
                    json.dumps(entry["delta"], ensure_ascii=False, sort_keys=True,
                               separators=(",", ":")),
                    json.dumps(entry.get("evidence_refs", []), ensure_ascii=False,
                               separators=(",", ":")),
                    now, now,
                ))
                mounted += 1
        return {
            "mounted_count": mounted,
            "initial_state": "quarantined",
            "bindings": bindings,
        }


class AgentExperienceAdapter:
    """Optional bridge to LittleRockets/AgentExperience (v0.3+ Harness/Loop protocol).

    Keeps one isolated ``agent_experience`` runtime per ``(organization_id, domain)``
    directory so capability domains never share a global memory store.
    """

    def __init__(self, root_dir: str | Path):
        try:
            import agent_experience as ae  # type: ignore[import-not-found]
        except ImportError as exc:
            raise DuomitError(
                "DEPENDENCY_UNAVAILABLE",
                "Optional package 'agent-experience>=0.3' is not installed",
            ) from exc
        self._ae = ae
        self._root = Path(root_dir)
        self._runtimes: dict[tuple[str, str], Any] = {}
        self._runs: dict[str, Any] = {}

    def _runtime(self, organization_id: str, domain: str):
        key = (organization_id, domain)
        if key not in self._runtimes:
            target = self._root / organization_id / domain
            target.mkdir(parents=True, exist_ok=True)
            self._runtimes[key] = self._ae.agent_experience(str(target))
        return self._runtimes[key]

    def close(self) -> None:
        for rt in self._runtimes.values():
            rt.close()
        self._runtimes.clear()
        self._runs.clear()

    def start_run(self, organization_id: str, domain: str, capability_id: str,
                  task_summary: str, *,
                  parent_run_id: str | None = None) -> ExperienceRunHandle:
        rt = self._runtime(organization_id, domain)
        if parent_run_id and parent_run_id in self._runs:
            run = self._runs[parent_run_id].start_child(task_summary, harness=f"duomit:{domain}")
        else:
            run = rt.start(task_summary, harness=f"duomit:{domain}")
        run_id = getattr(run, "run_id", uuid.uuid4().hex)
        self._runs[run_id] = run
        return ExperienceRunHandle(run_id, organization_id, domain, capability_id,
                                   task_summary, parent_run_id)

    def select_advice(self, run: ExperienceRunHandle, *,
                      max_items: int = 3) -> ExperienceAdvice:
        session = self._runs[run.run_id]
        result = session.select(self._ae.HarnessState(task=run.task_summary))
        steps = tuple(
            {"step": str(step)} for step in list(getattr(result, "steps", ()))[:max_items]
        )
        return ExperienceAdvice(
            abstained=not bool(steps), items=steps,
            reason=str(getattr(result, "reason", "agent_experience selection")),
        )

    def observe(self, run: ExperienceRunHandle, event_type: str,
                details: dict | None = None) -> None:
        self._runs[run.run_id].observe(event_type, details or {})

    def record_feedback(self, run: ExperienceRunHandle, *,
                        experience_id: str | None = None,
                        accepted: bool, note: str = "") -> None:
        self._runs[run.run_id].feedback(
            note or ("accepted" if accepted else "rejected"),
            experience_id=experience_id, accepted=accepted,
        )

    def complete_run(self, run: ExperienceRunHandle, *, verified_success: bool,
                     result_summary: str, baseline_version: str = "1",
                     candidate_delta: dict | None = None,
                     evidence_refs: tuple[str, ...] = ()) -> dict:
        session = self._runs.pop(run.run_id)
        outcome = self._ae.Outcome.SUCCESS if verified_success else self._ae.Outcome.FAILURE
        session.complete(self._ae.RunOutcome(
            outcome, result={"summary": result_summary, "delta": candidate_delta or {},
                             "baseline_version": baseline_version,
                             "evidence_refs": list(evidence_refs)},
        ))
        return {"run_id": run.run_id, "verified_success": verified_success,
                "candidate_experience_id": None}
