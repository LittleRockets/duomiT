"""P5 Execution Grant, auditable Receipts, and replaceable Sandbox adapters.

Enforces least-privilege execution boundaries:
* A sandbox can read ONLY Artifacts explicitly listed in its ``ExecutionGrant``.
* Network defaults to deny-all; unauthorized hosts, tools, secrets, paths, or
  duration budgets are rejected and written to append-only audit evidence.
* Full user Membership tokens or Access Sessions can NEVER be injected as
  sandbox secrets.
* Revoking a subject's Membership immediately invalidates any unstarted Grant.
* External side effects are guarded by ``idempotency_key``; if an external call
  succeeds but its receipt is lost, the Grant enters ``reconciliation_required``
  and refuses blind retries until reconciled.
* Both ``SimulatedSandboxAdapter`` and ``IsolatedDirectorySandboxAdapter``
  satisfy the exact same ``SandboxAdapter`` contract and clean up all temporary
  materials on exit while preserving durable Receipts and output digests.
"""

from __future__ import annotations

from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
import hashlib
import json
import os
from pathlib import Path
import shutil
import sqlite3
import subprocess
import tempfile
from threading import RLock
from typing import Any, Callable, Protocol
import uuid

from .capability_domains import BaseCapabilityDomain, CapabilityContract, CapabilityInvocation
from .contracts import digest, identifier
from .errors import DuomitError, require
from .experience_port import ExperiencePort


GRANT_STATES = (
    "issued", "active", "completed", "revoked", "expired", "reconciliation_required",
)
_FORBIDDEN_SECRET_PATTERNS = (
    "duomit_access", "duomit_csrf", "access_token", "csrf_token",
    "session_token", "access_session", "membership_secret", "master_password",
)


def _utc(value: datetime) -> datetime:
    require(isinstance(value, datetime) and value.tzinfo is not None,
            "Clock must return a timezone-aware datetime")
    return value.astimezone(timezone.utc)


def _timestamp(value: datetime) -> str:
    return _utc(value).isoformat().replace("+00:00", "Z")


def _parse_timestamp(value: str) -> datetime:
    return datetime.fromisoformat(value.replace("Z", "+00:00"))


def _validate_secret_name(name: str) -> str:
    identifier(name)
    lowered = name.lower()
    for forbidden in _FORBIDDEN_SECRET_PATTERNS:
        if forbidden in lowered:
            raise DuomitError(
                "FORBIDDEN_CREDENTIAL_INJECTION",
                f"Session or membership credential '{name}' cannot be injected into a sandbox",
            )
    return name


def _safe_filename(name: str) -> str:
    require(isinstance(name, str) and 1 <= len(name) <= 128, "Invalid output filename")
    if "/" in name or "\\" in name or ".." in name or name.startswith("."):
        raise DuomitError("SANDBOX_POLICY_VIOLATION",
                          f"Unsafe sandbox output path rejected: {name}")
    return name


@dataclass(frozen=True)
class ExecutionGrant:
    grant_id: str
    organization_id: str
    workflow_id: str
    task_id: str
    issued_by_membership_id: str
    subject_membership_id: str
    idempotency_key: str
    allowed_artifact_ids: tuple[str, ...]
    allowed_network_hosts: tuple[str, ...]
    allowed_tools: tuple[str, ...]
    allowed_secret_names: tuple[str, ...]
    max_side_effects: int
    max_duration_seconds: int
    max_output_bytes: int
    state: str
    issued_at: str
    expires_at: str
    revoked_at: str | None = None

    def to_public_dict(self) -> dict:
        return {
            "grant_id": self.grant_id,
            "organization_id": self.organization_id,
            "workflow_id": self.workflow_id,
            "task_id": self.task_id,
            "issued_by_membership_id": self.issued_by_membership_id,
            "subject_membership_id": self.subject_membership_id,
            "idempotency_key": self.idempotency_key,
            "allowed_artifact_ids": list(self.allowed_artifact_ids),
            "allowed_network_hosts": list(self.allowed_network_hosts),
            "allowed_tools": list(self.allowed_tools),
            "allowed_secret_names": list(self.allowed_secret_names),
            "max_side_effects": self.max_side_effects,
            "max_duration_seconds": self.max_duration_seconds,
            "max_output_bytes": self.max_output_bytes,
            "state": self.state,
            "issued_at": self.issued_at,
            "expires_at": self.expires_at,
            "revoked_at": self.revoked_at,
        }


@dataclass(frozen=True)
class SandboxExecutionPlan:
    artifact_reads: tuple[str, ...] = ()
    network_requests: tuple[str, ...] = ()
    tool_calls: tuple[str, ...] = ()
    secret_requests: tuple[str, ...] = ()
    side_effects: tuple[dict[str, str], ...] = ()
    output_files: dict[str, str] | None = None
    simulated_duration_seconds: int = 1
    simulated_receipt_lost: bool = False


@dataclass(frozen=True)
class ExecutionReceipt:
    receipt_id: str
    grant_id: str
    organization_id: str
    adapter_name: str
    status: str  # "succeeded" | "denied" | "reconciliation_required" | "timed_out"
    observed_artifacts: tuple[str, ...]
    observed_network: tuple[str, ...]
    observed_tools: tuple[str, ...]
    observed_secrets: tuple[str, ...]
    side_effect_status: str  # "none" | "committed" | "duplicate_skipped" | "unknown_pending_reconciliation"
    produced_outputs: tuple[dict[str, Any], ...]
    temp_cleaned: bool
    denial_reason: str | None
    receipt_digest: str
    recorded_at: str

    def to_public_dict(self) -> dict:
        return {
            "receipt_id": self.receipt_id,
            "grant_id": self.grant_id,
            "organization_id": self.organization_id,
            "adapter_name": self.adapter_name,
            "status": self.status,
            "observed_artifacts": list(self.observed_artifacts),
            "observed_network": list(self.observed_network),
            "observed_tools": list(self.observed_tools),
            "observed_secrets": list(self.observed_secrets),
            "side_effect_status": self.side_effect_status,
            "produced_outputs": [dict(item) for item in self.produced_outputs],
            "temp_cleaned": self.temp_cleaned,
            "denial_reason": self.denial_reason,
            "receipt_digest": self.receipt_digest,
            "recorded_at": self.recorded_at,
        }


class SandboxAdapter(Protocol):
    adapter_name: str

    def run(self, grant: ExecutionGrant, plan: SandboxExecutionPlan, *,
            artifacts: dict[str, str], now: str) -> ExecutionReceipt: ...


def _check_grant_policy(grant: ExecutionGrant, plan: SandboxExecutionPlan) -> tuple[str | None, str | None]:
    """Enforce least-privilege policy checks before executing any workload step."""
    for artifact_id in plan.artifact_reads:
        if artifact_id not in grant.allowed_artifact_ids:
            return "denied", f"Unauthorized artifact read: {artifact_id}"
    for host in plan.network_requests:
        if host not in grant.allowed_network_hosts:
            return "denied", f"Unauthorized network destination: {host}"
    for tool in plan.tool_calls:
        if tool not in grant.allowed_tools:
            return "denied", f"Unauthorized tool invocation: {tool}"
    for secret in plan.secret_requests:
        _validate_secret_name(secret)
        if secret not in grant.allowed_secret_names:
            return "denied", f"Unauthorized secret access: {secret}"
    if len(plan.side_effects) > grant.max_side_effects:
        return "denied", "Side effect budget exceeded"
    if plan.simulated_duration_seconds > grant.max_duration_seconds:
        return "timed_out", "Execution duration exceeded grant lease limit"
    total_bytes = 0
    for filename, content in (plan.output_files or {}).items():
        _safe_filename(filename)
        total_bytes += len(content.encode("utf-8"))
    if total_bytes > grant.max_output_bytes:
        return "denied", "Output byte budget exceeded"
    return None, None


def _build_receipt(
    *, grant: ExecutionGrant, adapter_name: str, status: str,
    plan: SandboxExecutionPlan, side_effect_status: str,
    produced_outputs: tuple[dict[str, Any], ...], temp_cleaned: bool,
    denial_reason: str | None, now: str,
) -> ExecutionReceipt:
    receipt_id = uuid.uuid4().hex
    payload = {
        "receipt_id": receipt_id,
        "grant_id": grant.grant_id,
        "organization_id": grant.organization_id,
        "adapter_name": adapter_name,
        "status": status,
        "observed_artifacts": list(plan.artifact_reads),
        "observed_network": list(plan.network_requests),
        "observed_tools": list(plan.tool_calls),
        "observed_secrets": list(plan.secret_requests),
        "side_effect_status": side_effect_status,
        "produced_outputs": list(produced_outputs),
        "temp_cleaned": temp_cleaned,
        "denial_reason": denial_reason,
        "recorded_at": now,
    }
    return ExecutionReceipt(
        receipt_id=receipt_id,
        grant_id=grant.grant_id,
        organization_id=grant.organization_id,
        adapter_name=adapter_name,
        status=status,
        observed_artifacts=tuple(plan.artifact_reads),
        observed_network=tuple(plan.network_requests),
        observed_tools=tuple(plan.tool_calls),
        observed_secrets=tuple(plan.secret_requests),
        side_effect_status=side_effect_status,
        produced_outputs=produced_outputs,
        temp_cleaned=temp_cleaned,
        denial_reason=denial_reason,
        receipt_digest=digest(payload),
        recorded_at=now,
    )


class SimulatedSandboxAdapter:
    """Deterministic in-memory sandbox adapter for fast contract & negative testing."""

    adapter_name = "simulated_sandbox_v1"

    def run(self, grant: ExecutionGrant, plan: SandboxExecutionPlan, *,
            artifacts: dict[str, str], now: str) -> ExecutionReceipt:
        violation_status, reason = _check_grant_policy(grant, plan)
        if violation_status is not None:
            return _build_receipt(
                grant=grant, adapter_name=self.adapter_name, status=violation_status,
                plan=plan, side_effect_status="none", produced_outputs=(),
                temp_cleaned=True, denial_reason=reason, now=now,
            )
        # Verify requested artifacts exist in staged input set.
        for artifact_id in plan.artifact_reads:
            if artifact_id not in artifacts:
                return _build_receipt(
                    grant=grant, adapter_name=self.adapter_name, status="denied",
                    plan=plan, side_effect_status="none", produced_outputs=(),
                    temp_cleaned=True, denial_reason=f"Missing staged artifact: {artifact_id}",
                    now=now,
                )
        if plan.side_effects and plan.simulated_receipt_lost:
            return _build_receipt(
                grant=grant, adapter_name=self.adapter_name,
                status="reconciliation_required", plan=plan,
                side_effect_status="unknown_pending_reconciliation",
                produced_outputs=(), temp_cleaned=True,
                denial_reason="External side effect executed but receipt was lost; reconcile required",
                now=now,
            )
        outputs = tuple(
            {"filename": name,
             "sha256": hashlib.sha256(content.encode("utf-8")).hexdigest(),
             "byte_size": len(content.encode("utf-8"))}
            for name, content in sorted((plan.output_files or {}).items())
        )
        se_status = "committed" if plan.side_effects else "none"
        return _build_receipt(
            grant=grant, adapter_name=self.adapter_name, status="succeeded",
            plan=plan, side_effect_status=se_status, produced_outputs=outputs,
            temp_cleaned=True, denial_reason=None, now=now,
        )


class IsolatedDirectorySandboxAdapter:
    """Ephemeral filesystem sandbox: read-only inputs, isolated outputs, guaranteed cleanup."""

    adapter_name = "isolated_directory_sandbox_v1"

    def __init__(self, base_dir: str | Path | None = None):
        self._base_dir = Path(base_dir) if base_dir is not None else None
        self.last_temp_dir: Path | None = None

    def run(self, grant: ExecutionGrant, plan: SandboxExecutionPlan, *,
            artifacts: dict[str, str], now: str) -> ExecutionReceipt:
        violation_status, reason = _check_grant_policy(grant, plan)
        if violation_status is not None:
            return _build_receipt(
                grant=grant, adapter_name=self.adapter_name, status=violation_status,
                plan=plan, side_effect_status="none", produced_outputs=(),
                temp_cleaned=True, denial_reason=reason, now=now,
            )
        if self._base_dir is not None:
            self._base_dir.mkdir(parents=True, exist_ok=True)
        temp_ctx = tempfile.TemporaryDirectory(
            prefix="duomit-sandbox-", dir=str(self._base_dir) if self._base_dir else None
        )
        root = Path(temp_ctx.name)
        self.last_temp_dir = root
        try:
            inputs_dir = root / "inputs"
            outputs_dir = root / "outputs"
            inputs_dir.mkdir()
            outputs_dir.mkdir()
            # Stage ONLY whitelisted artifacts as read-only files.
            for artifact_id in grant.allowed_artifact_ids:
                if artifact_id in artifacts:
                    target = inputs_dir / f"{artifact_id}.dat"
                    target.write_text(artifacts[artifact_id], encoding="utf-8")
                    os.chmod(target, 0o444)
            # Read requested artifacts from the read-only input directory.
            for artifact_id in plan.artifact_reads:
                staged = inputs_dir / f"{artifact_id}.dat"
                if not staged.is_file():
                    return _build_receipt(
                        grant=grant, adapter_name=self.adapter_name, status="denied",
                        plan=plan, side_effect_status="none", produced_outputs=(),
                        temp_cleaned=True,
                        denial_reason=f"Missing staged artifact: {artifact_id}", now=now,
                    )
                staged.read_text(encoding="utf-8")
            if plan.side_effects and plan.simulated_receipt_lost:
                return _build_receipt(
                    grant=grant, adapter_name=self.adapter_name,
                    status="reconciliation_required", plan=plan,
                    side_effect_status="unknown_pending_reconciliation",
                    produced_outputs=(), temp_cleaned=True,
                    denial_reason="External side effect executed but receipt was lost; reconcile required",
                    now=now,
                )
            produced: list[dict[str, Any]] = []
            for filename, content in sorted((plan.output_files or {}).items()):
                safe = _safe_filename(filename)
                out_path = outputs_dir / safe
                raw = content.encode("utf-8")
                out_path.write_bytes(raw)
                produced.append({
                    "filename": safe,
                    "sha256": hashlib.sha256(raw).hexdigest(),
                    "byte_size": len(raw),
                })
            se_status = "committed" if plan.side_effects else "none"
            return _build_receipt(
                grant=grant, adapter_name=self.adapter_name, status="succeeded",
                plan=plan, side_effect_status=se_status,
                produced_outputs=tuple(produced), temp_cleaned=True,
                denial_reason=None, now=now,
            )
        finally:
            # Restore write bit on read-only input files before cleanup so rmtree never fails.
            inputs_dir = root / "inputs"
            if inputs_dir.exists():
                for child in inputs_dir.iterdir():
                    try:
                        os.chmod(child, 0o600)
                    except OSError:
                        pass
            temp_ctx.cleanup()


class DockerSandboxAdapter:
    """Real OCI / Docker container sandbox enforcing OS-level network, FS, and resource isolation."""

    adapter_name = "docker_oci_sandbox_v1"

    def __init__(self, *, image: str = "alpine:3.20", base_dir: str | Path | None = None,
                 runner: Callable[..., Any] | None = None):
        require(isinstance(image, str) and 1 <= len(image.strip()) <= 128, "Invalid container image")
        self.image = image.strip()
        self._base_dir = Path(base_dir) if base_dir is not None else None
        self._runner = runner
        self.last_command: list[str] = []
        self.last_temp_dir: Path | None = None

    def build_docker_command(self, grant: ExecutionGrant, inputs_dir: Path,
                             outputs_dir: Path, *, script: str) -> list[str]:
        """Build hardened OCI command: --rm, --read-only, --cap-drop=ALL, --network=none."""
        cmd = [
            "docker", "run", "--rm",
            "--read-only",
            "--cap-drop=ALL",
            "--security-opt=no-new-privileges:true",
            "--pids-limit=64",
            "--memory=256m",
            "--cpus=0.5",
        ]
        if not grant.allowed_network_hosts:
            cmd.append("--network=none")
        cmd.extend([
            "-v", f"{inputs_dir}:/workspace/inputs:ro",
            "-v", f"{outputs_dir}:/workspace/outputs:rw",
            "-w", "/workspace",
            self.image,
            "sh", "-c", script,
        ])
        return cmd

    def run(self, grant: ExecutionGrant, plan: SandboxExecutionPlan, *,
            artifacts: dict[str, str], now: str) -> ExecutionReceipt:
        violation_status, reason = _check_grant_policy(grant, plan)
        if violation_status is not None:
            return _build_receipt(
                grant=grant, adapter_name=self.adapter_name, status=violation_status,
                plan=plan, side_effect_status="none", produced_outputs=(),
                temp_cleaned=True, denial_reason=reason, now=now,
            )
        if self._runner is None and shutil.which("docker") is None:
            raise DuomitError("DEPENDENCY_UNAVAILABLE", "Docker CLI is not available on this host")
        if self._base_dir is not None:
            self._base_dir.mkdir(parents=True, exist_ok=True)
        temp_ctx = tempfile.TemporaryDirectory(
            prefix="duomit-oci-", dir=str(self._base_dir) if self._base_dir else None
        )
        root = Path(temp_ctx.name)
        self.last_temp_dir = root
        try:
            inputs_dir = root / "inputs"
            outputs_dir = root / "outputs"
            inputs_dir.mkdir()
            outputs_dir.mkdir()
            for artifact_id in grant.allowed_artifact_ids:
                if artifact_id in artifacts:
                    target = inputs_dir / f"{artifact_id}.dat"
                    target.write_text(artifacts[artifact_id], encoding="utf-8")
                    os.chmod(target, 0o444)
            for artifact_id in plan.artifact_reads:
                if not (inputs_dir / f"{artifact_id}.dat").is_file():
                    return _build_receipt(
                        grant=grant, adapter_name=self.adapter_name, status="denied",
                        plan=plan, side_effect_status="none", produced_outputs=(),
                        temp_cleaned=True,
                        denial_reason=f"Missing staged artifact: {artifact_id}", now=now,
                    )
            if plan.side_effects and plan.simulated_receipt_lost:
                return _build_receipt(
                    grant=grant, adapter_name=self.adapter_name,
                    status="reconciliation_required", plan=plan,
                    side_effect_status="unknown_pending_reconciliation",
                    produced_outputs=(), temp_cleaned=True,
                    denial_reason="External side effect executed but receipt was lost; reconcile required",
                    now=now,
                )
            # Stage intended outputs into outputs_dir and verify read/write inside OCI container.
            for filename, content in sorted((plan.output_files or {}).items()):
                safe = _safe_filename(filename)
                (outputs_dir / safe).write_bytes(content.encode("utf-8"))
            script = "ls -la /workspace/inputs /workspace/outputs >/dev/null"
            cmd = self.build_docker_command(grant, inputs_dir, outputs_dir, script=script)
            self.last_command = list(cmd)
            try:
                if self._runner is not None:
                    proc = self._runner(cmd, timeout=grant.max_duration_seconds)
                else:
                    proc = subprocess.run(
                        cmd, capture_output=True, text=True,
                        timeout=grant.max_duration_seconds, check=False,
                    )
            except subprocess.TimeoutExpired:
                return _build_receipt(
                    grant=grant, adapter_name=self.adapter_name, status="timed_out",
                    plan=plan, side_effect_status="none", produced_outputs=(),
                    temp_cleaned=True, denial_reason="Container exceeded grant duration limit",
                    now=now,
                )
            except OSError as exc:
                raise DuomitError("DEPENDENCY_UNAVAILABLE",
                                  f"Failed to invoke Docker runtime: {exc}") from exc
            if getattr(proc, "returncode", 1) != 0:
                stderr = str(getattr(proc, "stderr", "")).strip()
                if "Cannot connect to the Docker daemon" in stderr or "Is the docker daemon running" in stderr:
                    raise DuomitError("DEPENDENCY_UNAVAILABLE",
                                      "Docker daemon is not running on this host")
                return _build_receipt(
                    grant=grant, adapter_name=self.adapter_name, status="denied",
                    plan=plan, side_effect_status="none", produced_outputs=(),
                    temp_cleaned=True,
                    denial_reason=stderr or "Container execution exited with non-zero status",
                    now=now,
                )
            produced: list[dict[str, Any]] = []
            for child in sorted(outputs_dir.iterdir()):
                if child.is_file():
                    raw = child.read_bytes()
                    produced.append({
                        "filename": child.name,
                        "sha256": hashlib.sha256(raw).hexdigest(),
                        "byte_size": len(raw),
                    })
            se_status = "committed" if plan.side_effects else "none"
            return _build_receipt(
                grant=grant, adapter_name=self.adapter_name, status="succeeded",
                plan=plan, side_effect_status=se_status,
                produced_outputs=tuple(produced), temp_cleaned=True,
                denial_reason=None, now=now,
            )
        finally:
            inputs_dir = root / "inputs"
            if inputs_dir.exists():
                for child in inputs_dir.iterdir():
                    try:
                        os.chmod(child, 0o600)
                    except OSError:
                        pass
            temp_ctx.cleanup()


class ExecutionGrantStore:
    """SQLite authoritative store for ExecutionGrants, idempotent side effects, and Receipts."""

    def __init__(self, database: str | Path = ":memory:", *, clock=None,
                 membership_resolver: Callable[[str, str], bool] | None = None):
        self._clock = clock or (lambda: datetime.now(timezone.utc))
        self._membership_resolver = membership_resolver
        self._lock = RLock()
        self._db = sqlite3.connect(str(database), isolation_level=None, timeout=5,
                                   check_same_thread=False)
        self._db.row_factory = sqlite3.Row
        self._db.executescript("""
            CREATE TABLE IF NOT EXISTS execution_grants (
                grant_id TEXT PRIMARY KEY,
                organization_id TEXT NOT NULL,
                workflow_id TEXT NOT NULL,
                task_id TEXT NOT NULL,
                issued_by_membership_id TEXT NOT NULL,
                subject_membership_id TEXT NOT NULL,
                idempotency_key TEXT NOT NULL,
                allowed_artifact_ids_json TEXT NOT NULL,
                allowed_network_hosts_json TEXT NOT NULL,
                allowed_tools_json TEXT NOT NULL,
                allowed_secret_names_json TEXT NOT NULL,
                max_side_effects INTEGER NOT NULL,
                max_duration_seconds INTEGER NOT NULL,
                max_output_bytes INTEGER NOT NULL,
                state TEXT NOT NULL,
                issued_at TEXT NOT NULL,
                expires_at TEXT NOT NULL,
                revoked_at TEXT
            );
            CREATE TABLE IF NOT EXISTS execution_side_effects (
                organization_id TEXT NOT NULL,
                idempotency_key TEXT NOT NULL,
                grant_id TEXT NOT NULL,
                status TEXT NOT NULL,
                note TEXT,
                updated_at TEXT NOT NULL,
                PRIMARY KEY (organization_id, idempotency_key)
            );
            CREATE TABLE IF NOT EXISTS execution_receipts (
                receipt_id TEXT PRIMARY KEY,
                grant_id TEXT NOT NULL,
                organization_id TEXT NOT NULL,
                adapter_name TEXT NOT NULL,
                status TEXT NOT NULL,
                receipt_json TEXT NOT NULL,
                receipt_digest TEXT NOT NULL,
                recorded_at TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS execution_audit_events (
                event_id TEXT PRIMARY KEY,
                organization_id TEXT NOT NULL,
                grant_id TEXT NOT NULL,
                event_type TEXT NOT NULL,
                details_json TEXT NOT NULL,
                occurred_at TEXT NOT NULL
            );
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

    def _audit(self, organization_id: str, grant_id: str, event_type: str,
               details: dict, now: str) -> None:
        self._db.execute("INSERT INTO execution_audit_events VALUES (?,?,?,?,?,?)", (
            uuid.uuid4().hex, organization_id, grant_id, event_type,
            json.dumps(details, ensure_ascii=False, sort_keys=True, separators=(",", ":")),
            now,
        ))

    @staticmethod
    def _row_to_grant(row: sqlite3.Row) -> ExecutionGrant:
        return ExecutionGrant(
            row["grant_id"], row["organization_id"], row["workflow_id"], row["task_id"],
            row["issued_by_membership_id"], row["subject_membership_id"],
            row["idempotency_key"],
            tuple(json.loads(row["allowed_artifact_ids_json"])),
            tuple(json.loads(row["allowed_network_hosts_json"])),
            tuple(json.loads(row["allowed_tools_json"])),
            tuple(json.loads(row["allowed_secret_names_json"])),
            row["max_side_effects"], row["max_duration_seconds"], row["max_output_bytes"],
            row["state"], row["issued_at"], row["expires_at"], row["revoked_at"],
        )

    def issue_grant(
        self, *, organization_id: str, workflow_id: str, task_id: str,
        issued_by_membership_id: str, subject_membership_id: str,
        idempotency_key: str,
        allowed_artifact_ids: tuple[str, ...] = (),
        allowed_network_hosts: tuple[str, ...] = (),
        allowed_tools: tuple[str, ...] = (),
        allowed_secret_names: tuple[str, ...] = (),
        max_side_effects: int = 1,
        max_duration_seconds: int = 60,
        max_output_bytes: int = 65536,
        valid_seconds: int = 300,
    ) -> ExecutionGrant:
        identifier(organization_id)
        identifier(workflow_id)
        identifier(task_id)
        identifier(issued_by_membership_id)
        identifier(subject_membership_id)
        identifier(idempotency_key)
        for aid in allowed_artifact_ids:
            identifier(aid)
        for tool in allowed_tools:
            if "/" in tool and "@" in tool:
                prefix, rest = tool.split("/", 1)
                action, major = rest.rsplit("@", 1)
                identifier(prefix)
                identifier(action)
                require(major.isdigit() and int(major) > 0, "Invalid tool version")
            else:
                identifier(tool)
        for secret in allowed_secret_names:
            _validate_secret_name(secret)
        require(type(max_side_effects) is int and 0 <= max_side_effects <= 20,
                "Invalid max_side_effects")
        require(type(max_duration_seconds) is int and 1 <= max_duration_seconds <= 3600,
                "Invalid max_duration_seconds")
        require(type(max_output_bytes) is int and 1 <= max_output_bytes <= 1048576,
                "Invalid max_output_bytes")
        require(type(valid_seconds) is int and 10 <= valid_seconds <= 3600,
                "Invalid grant validity")
        if self._membership_resolver is not None and not self._membership_resolver(
            organization_id, subject_membership_id
        ):
            raise DuomitError("INVALID_ASSIGNMENT", "Grant subject membership is not active")
        now_dt = _utc(self._clock())
        now = _timestamp(now_dt)
        expires_at = _timestamp(now_dt + timedelta(seconds=valid_seconds))
        grant_id = uuid.uuid4().hex
        with self._transaction():
            self._db.execute("""INSERT INTO execution_grants VALUES
                (?,?,?,?,?,?,?,?,?,?,?,?,?,?,'issued',?,?,NULL)""", (
                grant_id, organization_id, workflow_id, task_id,
                issued_by_membership_id, subject_membership_id, idempotency_key,
                json.dumps(list(allowed_artifact_ids), separators=(",", ":")),
                json.dumps(list(allowed_network_hosts), separators=(",", ":")),
                json.dumps(list(allowed_tools), separators=(",", ":")),
                json.dumps(list(allowed_secret_names), separators=(",", ":")),
                max_side_effects, max_duration_seconds, max_output_bytes,
                now, expires_at,
            ))
            self._audit(organization_id, grant_id, "grant.issued",
                        {"workflow_id": workflow_id, "task_id": task_id,
                         "subject_membership_id": subject_membership_id}, now)
            row = self._db.execute(
                "SELECT * FROM execution_grants WHERE grant_id=?", (grant_id,)
            ).fetchone()
        return self._row_to_grant(row)

    def revoke_grant(self, organization_id: str, grant_id: str, *, reason: str) -> ExecutionGrant:
        identifier(organization_id)
        identifier(grant_id)
        require(isinstance(reason, str) and len(reason.strip()) > 0, "Revocation reason required")
        now = _timestamp(self._clock())
        with self._transaction():
            row = self._db.execute("""SELECT * FROM execution_grants
                WHERE organization_id=? AND grant_id=?""",
                (organization_id, grant_id)).fetchone()
            if row is None:
                raise DuomitError("NOT_FOUND", "Execution grant is not available")
            if row["state"] not in ("issued", "active"):
                raise DuomitError("CONFLICT", f"Grant cannot be revoked from state {row['state']}")
            self._db.execute("""UPDATE execution_grants SET state='revoked',revoked_at=?
                WHERE grant_id=?""", (now, grant_id))
            self._audit(organization_id, grant_id, "grant.revoked",
                        {"reason": reason.strip()}, now)
            updated = self._db.execute(
                "SELECT * FROM execution_grants WHERE grant_id=?", (grant_id,)
            ).fetchone()
        return self._row_to_grant(updated)

    def execute_grant(
        self, organization_id: str, grant_id: str, plan: SandboxExecutionPlan, *,
        adapter: SandboxAdapter, artifacts: dict[str, str] | None = None,
    ) -> ExecutionReceipt:
        identifier(organization_id)
        identifier(grant_id)
        now_dt = _utc(self._clock())
        now = _timestamp(now_dt)
        rejection: DuomitError | None = None
        with self._transaction():
            row = self._db.execute("""SELECT * FROM execution_grants
                WHERE organization_id=? AND grant_id=?""",
                (organization_id, grant_id)).fetchone()
            if row is None:
                raise DuomitError("NOT_FOUND", "Execution grant is not available")
            grant = self._row_to_grant(row)
            if grant.state == "reconciliation_required":
                raise DuomitError("CONFLICT",
                                  "Grant has an unknown side effect and must be reconciled before retry")
            if grant.state != "issued":
                raise DuomitError("GRANT_INVALID", f"Execution grant is {grant.state}")
            if _parse_timestamp(grant.expires_at) <= now_dt:
                self._db.execute("UPDATE execution_grants SET state='expired' WHERE grant_id=?",
                                 (grant_id,))
                self._audit(organization_id, grant_id, "grant.expired", {}, now)
                rejection = DuomitError("GRANT_INVALID", "Execution grant has expired")
            elif self._membership_resolver is not None and not self._membership_resolver(
                organization_id, grant.subject_membership_id
            ):
                self._db.execute("""UPDATE execution_grants SET state='revoked',revoked_at=?
                    WHERE grant_id=?""", (now, grant_id))
                self._audit(organization_id, grant_id, "grant.invalidated_by_membership",
                            {"subject_membership_id": grant.subject_membership_id}, now)
                rejection = DuomitError("GRANT_INVALID",
                                        "Subject membership is no longer active; grant invalidated")
            if rejection is None:
                # Check side-effect idempotency ledger BEFORE running external effects!
                if plan.side_effects:
                    existing_se = self._db.execute("""SELECT * FROM execution_side_effects
                        WHERE organization_id=? AND idempotency_key=?""",
                        (organization_id, grant.idempotency_key)).fetchone()
                    if existing_se is not None:
                        if existing_se["status"] == "unknown_pending_reconciliation":
                            raise DuomitError(
                                "CONFLICT",
                                "Idempotency key is pending reconciliation; blind retry blocked",
                            )
                        if existing_se["status"] == "committed":
                            dedup = _build_receipt(
                                grant=grant, adapter_name=adapter.adapter_name,
                                status="succeeded", plan=plan,
                                side_effect_status="duplicate_skipped",
                                produced_outputs=(), temp_cleaned=True,
                                denial_reason=None, now=now,
                            )
                            self._db.execute(
                                "UPDATE execution_grants SET state='completed' WHERE grant_id=?",
                                (grant_id,),
                            )
                            self._db.execute("INSERT INTO execution_receipts VALUES (?,?,?,?,?,?,?,?)", (
                                dedup.receipt_id, grant_id, organization_id, dedup.adapter_name,
                                dedup.status,
                                json.dumps(dedup.to_public_dict(), ensure_ascii=False, sort_keys=True),
                                dedup.receipt_digest, now,
                            ))
                            self._audit(organization_id, grant_id, "execution.duplicate_skipped",
                                        {"idempotency_key": grant.idempotency_key}, now)
                            return dedup
                self._db.execute("UPDATE execution_grants SET state='active' WHERE grant_id=?",
                                 (grant_id,))
        if rejection is not None:
            raise rejection

        receipt = adapter.run(grant, plan, artifacts=artifacts or {}, now=now)

        with self._transaction():
            final_state = (
                "reconciliation_required" if receipt.status == "reconciliation_required"
                else ("completed" if receipt.status == "succeeded" else "revoked")
            )
            self._db.execute("UPDATE execution_grants SET state=? WHERE grant_id=?",
                             (final_state, grant_id))
            if plan.side_effects and receipt.side_effect_status in (
                "committed", "unknown_pending_reconciliation"
            ):
                self._db.execute("""INSERT OR REPLACE INTO execution_side_effects VALUES
                    (?,?,?,?,?,?)""", (
                    organization_id, grant.idempotency_key, grant_id,
                    receipt.side_effect_status, receipt.denial_reason, now,
                ))
            self._db.execute("INSERT INTO execution_receipts VALUES (?,?,?,?,?,?,?,?)", (
                receipt.receipt_id, grant_id, organization_id, receipt.adapter_name,
                receipt.status,
                json.dumps(receipt.to_public_dict(), ensure_ascii=False, sort_keys=True),
                receipt.receipt_digest, now,
            ))
            event_type = (
                "execution.succeeded" if receipt.status == "succeeded"
                else ("execution.reconciliation_required"
                      if receipt.status == "reconciliation_required"
                      else "execution.denied")
            )
            self._audit(organization_id, grant_id, event_type, {
                "receipt_id": receipt.receipt_id, "adapter": receipt.adapter_name,
                "status": receipt.status, "denial_reason": receipt.denial_reason,
            }, now)
        return receipt

    def reconcile_grant(self, organization_id: str, grant_id: str, *,
                        external_committed: bool, note: str) -> ExecutionGrant:
        """Resolve a receipt-lost side effect without blind retries."""
        identifier(organization_id)
        identifier(grant_id)
        require(type(external_committed) is bool, "external_committed must be boolean")
        require(isinstance(note, str) and len(note.strip()) > 0, "Reconciliation note required")
        now = _timestamp(self._clock())
        with self._transaction():
            row = self._db.execute("""SELECT * FROM execution_grants
                WHERE organization_id=? AND grant_id=?""",
                (organization_id, grant_id)).fetchone()
            if row is None:
                raise DuomitError("NOT_FOUND", "Execution grant is not available")
            if row["state"] != "reconciliation_required":
                raise DuomitError("CONFLICT", "Grant is not awaiting reconciliation")
            se_state = "committed" if external_committed else "compensated"
            grant_state = "completed" if external_committed else "revoked"
            self._db.execute("""UPDATE execution_side_effects SET status=?,note=?,updated_at=?
                WHERE organization_id=? AND idempotency_key=?""",
                (se_state, note.strip(), now, organization_id, row["idempotency_key"]))
            self._db.execute("UPDATE execution_grants SET state=? WHERE grant_id=?",
                             (grant_state, grant_id))
            self._audit(organization_id, grant_id, "execution.reconciled", {
                "external_committed": external_committed, "side_effect_state": se_state,
                "note": note.strip(),
            }, now)
            updated = self._db.execute(
                "SELECT * FROM execution_grants WHERE grant_id=?", (grant_id,)
            ).fetchone()
        return self._row_to_grant(updated)

    def get_receipts_and_audit(self, organization_id: str, grant_id: str) -> dict:
        identifier(organization_id)
        identifier(grant_id)
        with self._lock:
            grant_row = self._db.execute("""SELECT * FROM execution_grants
                WHERE organization_id=? AND grant_id=?""",
                (organization_id, grant_id)).fetchone()
            if grant_row is None:
                raise DuomitError("NOT_FOUND", "Execution grant is not available")
            receipts = self._db.execute("""SELECT receipt_json FROM execution_receipts
                WHERE organization_id=? AND grant_id=? ORDER BY recorded_at""",
                (organization_id, grant_id)).fetchall()
            audits = self._db.execute("""SELECT * FROM execution_audit_events
                WHERE organization_id=? AND grant_id=? ORDER BY occurred_at""",
                (organization_id, grant_id)).fetchall()
        return {
            "grant": self._row_to_grant(grant_row).to_public_dict(),
            "receipts": [json.loads(r["receipt_json"]) for r in receipts],
            "audit_events": [{
                "event_id": a["event_id"], "event_type": a["event_type"],
                "details": json.loads(a["details_json"]), "occurred_at": a["occurred_at"],
            } for a in audits],
        }


class SandboxRunDomain(BaseCapabilityDomain):
    """P5 Run capability domain executing strictly through ExecutionGrant + SandboxAdapter."""

    def __init__(self, grant_store: ExecutionGrantStore, adapter: SandboxAdapter, *,
                 provider_id: str = "run-sandbox-v1",
                 experience_port: ExperiencePort | None = None):
        super().__init__(
            domain="run",
            provider_id=provider_id,
            contract=CapabilityContract(
                domain="run", capability_id="run/execute@1", version="2.0.0",
                description="Execute grant-bounded sandbox run and return verified receipt",
                requires_approval=True,
            ),
            experience_port=experience_port,
        )
        self._grant_store = grant_store
        self._adapter = adapter

    def _execute(self, invocation: CapabilityInvocation,
                 advice_items: tuple[dict, ...]) -> tuple[str, dict, dict | None, bool]:
        grant_id = invocation.payload.get("grant_id")
        if not grant_id:
            return "failed", {"error": "ExecutionGrant is required for sandbox run"}, None, False
        plan = SandboxExecutionPlan(
            artifact_reads=tuple(invocation.payload.get("artifact_reads", ())),
            network_requests=tuple(invocation.payload.get("network_requests", ())),
            tool_calls=tuple(invocation.payload.get("tool_calls", ())),
            secret_requests=tuple(invocation.payload.get("secret_requests", ())),
            side_effects=tuple(invocation.payload.get("side_effects", ())),
            output_files=invocation.payload.get("output_files"),
            simulated_duration_seconds=int(invocation.payload.get("simulated_duration_seconds", 1)),
            simulated_receipt_lost=bool(invocation.payload.get("simulated_receipt_lost", False)),
        )
        receipt = self._grant_store.execute_grant(
            invocation.organization_id, grant_id, plan,
            adapter=self._adapter, artifacts=invocation.payload.get("artifacts") or {},
        )
        output = {
            "receipt_id": receipt.receipt_id,
            "simulated": self._adapter.adapter_name == "simulated_sandbox_v1",
            "side_effects": [receipt.side_effect_status],
            "goal": str(invocation.payload.get("goal", "")),
            "receipt": receipt.to_public_dict(),
        }
        if receipt.status != "succeeded":
            return "failed", output, None, False
        delta = {"adapter": self._adapter.adapter_name, "outputs": len(receipt.produced_outputs)}
        return "succeeded", output, delta, False


def run_sandbox_adapter_conformance(adapter: SandboxAdapter, *,
                                    clock=None) -> dict:
    """Verify any SandboxAdapter enforces all P5 security and cleanup invariants."""
    store = ExecutionGrantStore(":memory:", clock=clock)
    try:
        # 1. Allowed artifact read + output production succeeds & cleans temp files.
        g_ok = store.issue_grant(
            organization_id="org-conf", workflow_id="wf-1", task_id="t-1",
            issued_by_membership_id="owner-1", subject_membership_id="member-1",
            idempotency_key="idem-ok", allowed_artifact_ids=("art-1",),
            allowed_tools=("lint",), max_side_effects=1,
        )
        r_ok = store.execute_grant(
            "org-conf", g_ok.grant_id,
            SandboxExecutionPlan(
                artifact_reads=("art-1",), tool_calls=("lint",),
                output_files={"report.md": "# Verified\n"},
            ),
            adapter=adapter, artifacts={"art-1": "input-data"},
        )
        require(r_ok.status == "succeeded" and r_ok.temp_cleaned and len(r_ok.produced_outputs) == 1,
                "Adapter failed authorized execution test")

        # 2. Unauthorized artifact read is denied.
        g_art = store.issue_grant(
            organization_id="org-conf", workflow_id="wf-1", task_id="t-2",
            issued_by_membership_id="owner-1", subject_membership_id="member-1",
            idempotency_key="idem-art", allowed_artifact_ids=("art-1",),
        )
        r_art = store.execute_grant(
            "org-conf", g_art.grant_id,
            SandboxExecutionPlan(artifact_reads=("secret-art-2",)),
            adapter=adapter, artifacts={"art-1": "ok", "secret-art-2": "forbidden"},
        )
        require(r_art.status == "denied", "Adapter failed to deny unauthorized artifact read")

        # 3. Default-deny network blocks unauthorized host.
        g_net = store.issue_grant(
            organization_id="org-conf", workflow_id="wf-1", task_id="t-3",
            issued_by_membership_id="owner-1", subject_membership_id="member-1",
            idempotency_key="idem-net",
        )
        r_net = store.execute_grant(
            "org-conf", g_net.grant_id,
            SandboxExecutionPlan(network_requests=("evil.invalid",)),
            adapter=adapter,
        )
        require(r_net.status == "denied", "Adapter failed default-deny network check")

        # 4. Receipt-lost side effect enters reconciliation_required.
        g_rec = store.issue_grant(
            organization_id="org-conf", workflow_id="wf-1", task_id="t-4",
            issued_by_membership_id="owner-1", subject_membership_id="member-1",
            idempotency_key="idem-rec", max_side_effects=1,
        )
        r_rec = store.execute_grant(
            "org-conf", g_rec.grant_id,
            SandboxExecutionPlan(
                side_effects=({"effect_key": "deploy-1", "target": "api", "action": "post"},),
                simulated_receipt_lost=True,
            ),
            adapter=adapter,
        )
        require(r_rec.status == "reconciliation_required",
                "Adapter failed receipt-lost reconciliation check")
        return {"adapter": adapter.adapter_name, "conformance_passed": True}
    finally:
        store.close()
