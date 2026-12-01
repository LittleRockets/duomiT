"""P4 Four-Domain Capability Federation (Need, Workflow, Builder, Run).

Key architectural invariants enforced by this module:
* ``Need``, ``Workflow``, ``Builder`` (renamed from Build), and ``Run`` are four
  independent capability domains with isolated private state, evidence logs,
  benchmark evaluators, and per-domain ``ExperiencePort`` namespaces.
* Workflows declare required capability contracts (``<domain>/<action>@<major>``),
  never hardcoded module names.
* Execution is NOT a fixed central ``Need -> Workflow -> Builder -> Run`` pipe:
  ``CrossDomainCoordinator`` natively supports re-entry, parallel stages,
  contractual omission, safe recoverable pause on missing capabilities, and
  provider replacement without changing Workflow semantics.
* ``EnterpriseBuilderView`` is explicitly distinct from ``BuilderDomain``: it
  aggregates public strength vectors and cross-domain evidence without reading
  any domain's private state.
"""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from datetime import datetime, timezone
from threading import RLock
from typing import Any, Callable
import uuid

from .contracts import digest, identifier
from .errors import DuomitError, require
from .experience_port import ExperiencePort, ReferenceExperienceStore


CAPABILITY_DOMAINS = ("need", "workflow", "builder", "run")


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


@dataclass(frozen=True)
class CapabilityContract:
    domain: str
    capability_id: str
    version: str
    description: str
    requires_approval: bool = False

    def __post_init__(self):
        require(self.domain in CAPABILITY_DOMAINS, "Invalid capability domain")
        require(isinstance(self.capability_id, str)
                and self.capability_id.startswith(f"{self.domain}/")
                and "@" in self.capability_id,
                "capability_id must match <domain>/<action>@<major>")
        identifier(self.version)
        require(isinstance(self.description, str) and 1 <= len(self.description.strip()) <= 300,
                "Invalid capability description")
        require(type(self.requires_approval) is bool, "Invalid requires_approval flag")


@dataclass(frozen=True)
class CapabilityInvocation:
    organization_id: str
    workflow_id: str
    step_id: str
    capability_id: str
    payload: dict[str, Any]
    attempt: int = 1
    parent_run_id: str | None = None


@dataclass(frozen=True)
class CapabilityResult:
    domain: str
    capability_id: str
    provider_id: str
    status: str  # "succeeded" | "needs_clarification" | "failed"
    output: dict[str, Any]
    evidence: dict[str, Any]
    experience_candidate_id: str | None = None
    needs_reentry: bool = False
    reentry_capability_id: str | None = None


class BaseCapabilityDomain:
    """Isolated shell for one capability domain; private state is never shared."""

    object_kind = "capability_domain"

    def __init__(self, *, domain: str, provider_id: str, contract: CapabilityContract,
                 experience_port: ExperiencePort | None = None):
        require(domain in CAPABILITY_DOMAINS, "Invalid domain")
        identifier(provider_id)
        require(contract.domain == domain, "Contract domain mismatch")
        self.domain = domain
        self.provider_id = provider_id
        self.contract = contract
        self._experience = experience_port or ReferenceExperienceStore()
        self._lock = RLock()
        self._private_evidence: list[dict] = []
        self._metrics_by_organization: dict[str, dict[str, int]] = {}
        self._candidate_deltas: dict[str, dict] = {}
        self._verified_evidence_ids: set[str] = set()

    def invoke(self, invocation: CapabilityInvocation) -> CapabilityResult:
        require(invocation.capability_id == self.contract.capability_id,
                "Capability contract mismatch")
        run = self._experience.start_run(
            invocation.organization_id, self.domain, self.contract.capability_id,
            f"{invocation.workflow_id}:{invocation.step_id}",
            parent_run_id=invocation.parent_run_id,
        )
        advice = self._experience.select_advice(run)
        if not advice.abstained:
            self._experience.observe(run, "experience.advice_offered",
                                     {"count": len(advice.items)})
        status, output, delta, needs_reentry = self._execute(invocation, advice.items)
        evidence_id = uuid.uuid4().hex
        evidence = {
            "evidence_id": evidence_id,
            "organization_id": invocation.organization_id,
            "domain": self.domain,
            "provider_id": self.provider_id,
            "capability_id": self.contract.capability_id,
            "workflow_id": invocation.workflow_id,
            "step_id": invocation.step_id,
            "attempt": invocation.attempt,
            "status": status,
            "output_digest": digest(output),
            "occurred_at": _now_iso(),
        }
        completion = self._experience.complete_run(
            run, verified_success=False,
            result_summary=f"Provider reported {self.domain}:{status}; independent verification pending",
            baseline_version=self.contract.version,
            candidate_delta=None,
            evidence_refs=(evidence_id,),
        )
        with self._lock:
            metrics = self._metrics_by_organization.setdefault(
                invocation.organization_id, {"invocations": 0, "verified_outcomes": 0}
            )
            metrics["invocations"] += 1
            if status == "succeeded" and delta:
                self._candidate_deltas[evidence_id] = dict(delta)
            self._private_evidence.append(evidence)
        return CapabilityResult(
            domain=self.domain,
            capability_id=self.contract.capability_id,
            provider_id=self.provider_id,
            status=status,
            output=output,
            evidence=evidence,
            experience_candidate_id=completion["candidate_experience_id"],
            needs_reentry=needs_reentry,
            reentry_capability_id=self.contract.capability_id if needs_reentry else None,
        )

    def verify_outcome(
        self, result: CapabilityResult, *, organization_id: str,
        verifier_id: str, passed: bool, note: str = "",
        verification_refs: tuple[str, ...] = (),
    ) -> dict:
        """Record an independent decision; provider success alone is never verification."""
        identifier(organization_id)
        identifier(verifier_id)
        require(type(passed) is bool, "Verification decision must be boolean")
        require(result.domain == self.domain and result.provider_id == self.provider_id,
                "Verification result does not belong to this provider")
        evidence_id = result.evidence.get("evidence_id")
        identifier(evidence_id)
        require(result.evidence.get("organization_id") == organization_id,
                "Verification organization does not match evidence ownership")
        require(result.evidence.get("output_digest") == digest(result.output),
                "Capability output no longer matches its evidence digest")
        with self._lock:
            known = any(item["evidence_id"] == evidence_id for item in self._private_evidence)
            require(known, "Capability evidence is not owned by this provider")
            if evidence_id in self._verified_evidence_ids:
                raise DuomitError("CONFLICT", "Capability evidence already has a verification decision")
            delta = self._candidate_deltas.get(evidence_id)
            if passed:
                require(result.status == "succeeded" and delta is not None,
                        "Only a successful result with a concrete delta can be verified")
            self._verified_evidence_ids.add(evidence_id)

        verification_run = self._experience.start_run(
            organization_id, self.domain, self.contract.capability_id,
            f"verify:{evidence_id}",
        )
        self._experience.observe(verification_run, "capability.outcome_verified", {
            "evidence_id": evidence_id,
            "verifier_id": verifier_id,
            "passed": passed,
            "note": note,
        })
        if not passed:
            self._experience.record_feedback(
                verification_run, accepted=False,
                note=note or "Independent verification failed",
            )
        completion = self._experience.complete_run(
            verification_run,
            verified_success=passed,
            result_summary=note or (
                "Independent verification passed" if passed
                else "Independent verification failed"
            ),
            baseline_version=self.contract.version,
            candidate_delta=delta if passed else None,
            evidence_refs=tuple(dict.fromkeys((evidence_id, *verification_refs))),
        )
        if passed:
            with self._lock:
                metrics = self._metrics_by_organization.setdefault(
                    organization_id, {"invocations": 0, "verified_outcomes": 0}
                )
                metrics["verified_outcomes"] += 1
        return {
            "evidence_id": evidence_id,
            "passed": passed,
            "verifier_id": verifier_id,
            "candidate_experience_id": completion["candidate_experience_id"],
        }

    def _execute(self, invocation: CapabilityInvocation,
                 advice_items: tuple[dict, ...]) -> tuple[str, dict, dict | None, bool]:
        raise NotImplementedError

    def public_evidence(self, workflow_id: str | None = None) -> list[dict]:
        with self._lock:
            items = list(self._private_evidence)
        if workflow_id is not None:
            items = [item for item in items if item["workflow_id"] == workflow_id]
        return items

    def strength_vector(self, organization_id: str) -> dict:
        identifier(organization_id)
        with self._lock:
            metrics = self._metrics_by_organization.get(
                organization_id, {"invocations": 0, "verified_outcomes": 0}
            )
            total = metrics["invocations"]
            ok = metrics["verified_outcomes"]
        active = self._experience.list_experiences(organization_id, self.domain, state="active")
        candidates = self._experience.list_experiences(organization_id, self.domain, state="candidate")
        return {
            "domain": self.domain,
            "provider_id": self.provider_id,
            "capability_id": self.contract.capability_id,
            "version": self.contract.version,
            "invocations": total,
            "verified_outcomes": ok,
            "verified_pass_rate": round(ok / total, 4) if total else 0.0,
            "active_experiences": len(active),
            "candidate_experiences": len(candidates),
        }

    def evaluate(self, organization_id: str, fixtures: list[dict]) -> dict:
        """Independent domain benchmark evaluator."""
        passed = 0
        for idx, case in enumerate(fixtures, start=1):
            result = self.invoke(CapabilityInvocation(
                organization_id=organization_id,
                workflow_id=f"eval-{self.domain}",
                step_id=f"case-{idx}",
                capability_id=self.contract.capability_id,
                payload=case["payload"],
            ))
            expected_output = case.get("expected_output", {})
            matched = (
                result.status == case.get("expected_status", "succeeded")
                and all(result.output.get(key) == value
                        for key, value in expected_output.items())
            )
            if matched:
                passed += 1
                if result.status == "succeeded":
                    self.verify_outcome(
                        result,
                        organization_id=organization_id,
                        verifier_id=f"benchmark-{self.domain}",
                        passed=True,
                        note=f"Benchmark fixture {idx} matched expected status and output",
                        verification_refs=(f"fixture-{idx}",),
                    )
        return {
            "domain": self.domain,
            "provider_id": self.provider_id,
            "total": len(fixtures),
            "passed": passed,
            "pass_rate": round(passed / len(fixtures), 4) if fixtures else 0.0,
        }


class NeedDomain(BaseCapabilityDomain):
    """Clarifies business goals into structured Need specifications; supports re-entry."""

    def __init__(self, *, provider_id: str = "need-reference-v1", version: str = "1.0.0",
                 experience_port: ExperiencePort | None = None):
        super().__init__(
            domain="need",
            provider_id=provider_id,
            contract=CapabilityContract(
                domain="need", capability_id="need/clarify@1", version=version,
                description="Clarify goal, constraints, deliverables and acceptance criteria",
            ),
            experience_port=experience_port,
        )

    def _execute(self, invocation: CapabilityInvocation,
                 advice_items: tuple[dict, ...]) -> tuple[str, dict, dict | None, bool]:
        goal = str(invocation.payload.get("goal", "")).strip()
        constraints = list(invocation.payload.get("constraints", []))
        if not goal or not constraints:
            return (
                "needs_clarification",
                {"goal": goal, "missing": ["constraints"] if not constraints else ["goal"]},
                None,
                True,
            )
        output = {
            "need_id": f"need-{uuid.uuid4().hex[:12]}",
            "goal": goal,
            "constraints": constraints,
            "acceptance_criteria": list(
                invocation.payload.get("acceptance_criteria", ["独立验收通过"])
            ),
            "applied_advice": len(advice_items),
        }
        delta = {"pattern": "require_explicit_constraints", "constraint_count": len(constraints)}
        return "succeeded", output, delta, False


class WorkflowDomain(BaseCapabilityDomain):
    """Designs capability-addressed execution stages (non-fixed DAG)."""

    def __init__(self, *, provider_id: str = "workflow-reference-v1", version: str = "1.0.0",
                 experience_port: ExperiencePort | None = None):
        super().__init__(
            domain="workflow",
            provider_id=provider_id,
            contract=CapabilityContract(
                domain="workflow", capability_id="workflow/design@1", version=version,
                description="Design non-fixed capability stages, handoffs and recovery gates",
            ),
            experience_port=experience_port,
        )

    def _execute(self, invocation: CapabilityInvocation,
                 advice_items: tuple[dict, ...]) -> tuple[str, dict, dict | None, bool]:
        goal = str(invocation.payload.get("goal", "unnamed-goal"))
        omit_builder = bool(invocation.payload.get("omit_builder", False))
        stages = []
        if not omit_builder:
            stages.append(["builder/assemble@1"])
        stages.append(["run/execute@1"])
        output = {
            "design_id": f"wfdesign-{uuid.uuid4().hex[:12]}",
            "goal": goal,
            "stages": stages,
            "omit_builder": omit_builder,
            "applied_advice": len(advice_items),
        }
        delta = {"omit_builder": omit_builder, "stage_count": len(stages)}
        return "succeeded", output, delta, False


class BuilderDomain(BaseCapabilityDomain):
    """Builder capability domain (renamed from Build); assembles deliverable specs."""

    def __init__(self, *, provider_id: str = "builder-reference-v1", version: str = "1.0.0",
                 experience_port: ExperiencePort | None = None):
        super().__init__(
            domain="builder",
            provider_id=provider_id,
            contract=CapabilityContract(
                domain="builder", capability_id="builder/assemble@1", version=version,
                description="Assemble verifiable module composition and deliverable structure",
            ),
            experience_port=experience_port,
        )

    def _execute(self, invocation: CapabilityInvocation,
                 advice_items: tuple[dict, ...]) -> tuple[str, dict, dict | None, bool]:
        goal = str(invocation.payload.get("goal", ""))
        deliverables = list(invocation.payload.get("deliverables", ["交付规格包"]))
        output = {
            "builder_spec_id": f"bld-{uuid.uuid4().hex[:12]}",
            "goal": goal,
            "deliverables": deliverables,
            "verification_gates": ["contract_check", "independent_verification"],
            "assembled_by": self.provider_id,
            "applied_advice": len(advice_items),
        }
        delta = {"deliverable_count": len(deliverables), "provider_version": self.contract.version}
        return "succeeded", output, delta, False


class RunDomain(BaseCapabilityDomain):
    """Simulated deterministic Run domain for P4 (no real dangerous external side effects)."""

    def __init__(self, *, provider_id: str = "run-simulated-v1", version: str = "1.0.0",
                 experience_port: ExperiencePort | None = None):
        super().__init__(
            domain="run",
            provider_id=provider_id,
            contract=CapabilityContract(
                domain="run", capability_id="run/execute@1", version=version,
                description="Execute simulated deterministic run and emit auditable receipt",
            ),
            experience_port=experience_port,
        )

    def _execute(self, invocation: CapabilityInvocation,
                 advice_items: tuple[dict, ...]) -> tuple[str, dict, dict | None, bool]:
        output = {
            "receipt_id": f"rcpt-{uuid.uuid4().hex[:12]}",
            "simulated": True,
            "side_effects": [],
            "goal": str(invocation.payload.get("goal", "")),
            "executed_by": self.provider_id,
            "applied_advice": len(advice_items),
        }
        delta = {"simulated": True, "zero_side_effects": True}
        return "succeeded", output, delta, False


class CapabilityFederation:
    """Contract-based capability discovery; Workflows never hardcode module names."""

    def __init__(self):
        self._lock = RLock()
        self._providers: dict[str, BaseCapabilityDomain] = {}

    def register(self, provider: BaseCapabilityDomain) -> None:
        with self._lock:
            cap_id = provider.contract.capability_id
            if cap_id in self._providers:
                raise DuomitError("CONFLICT", f"Capability {cap_id} already registered")
            self._providers[cap_id] = provider

    def replace(self, provider: BaseCapabilityDomain) -> None:
        """Replace a compatible capability unit without altering Workflow core semantics."""
        with self._lock:
            self._providers[provider.contract.capability_id] = provider

    def unregister(self, capability_id: str) -> None:
        with self._lock:
            self._providers.pop(capability_id, None)

    def resolve(self, capability_id: str) -> BaseCapabilityDomain | None:
        with self._lock:
            return self._providers.get(capability_id)

    def registered_capabilities(self) -> set[str]:
        with self._lock:
            return set(self._providers)

    def list_contracts(self) -> list[dict]:
        with self._lock:
            return [{
                "domain": p.domain,
                "capability_id": p.contract.capability_id,
                "provider_id": p.provider_id,
                "version": p.contract.version,
                "description": p.contract.description,
                "requires_approval": p.contract.requires_approval,
            } for p in self._providers.values()]


@dataclass
class CrossDomainExecution:
    execution_id: str
    organization_id: str
    workflow_id: str
    stages: list[list[dict]]
    state: str = "running"  # "running" | "paused" | "completed" | "failed"
    next_stage_index: int = 0
    pause_reason: str | None = None
    missing_capability_id: str | None = None
    completed_steps: list[dict] = field(default_factory=list)
    outputs_by_step: dict[str, dict] = field(default_factory=dict)
    enterprise_experience_candidate_id: str | None = None


class CrossDomainCoordinator:
    """Non-fixed capability coordinator supporting re-entry, parallel, omission, and pause/resume."""

    def __init__(self, federation: CapabilityFederation, *,
                 enterprise_experience: ExperiencePort | None = None):
        self._federation = federation
        self._enterprise_experience = enterprise_experience or ReferenceExperienceStore()
        self._lock = RLock()
        self._executions: dict[str, CrossDomainExecution] = {}

    def start(self, *, organization_id: str, workflow_id: str,
              stages: list[list[dict]],
              clarification_resolver: Callable[[dict, int], dict | None] | None = None,
              max_reentries: int = 3) -> CrossDomainExecution:
        """Run a multi-stage capability graph; each stage may contain parallel steps."""
        identifier(organization_id)
        identifier(workflow_id)
        require(isinstance(stages, list) and len(stages) >= 1,
                "Execution plan must contain at least one stage")
        execution = CrossDomainExecution(
            execution_id=uuid.uuid4().hex,
            organization_id=organization_id,
            workflow_id=workflow_id,
            stages=stages,
        )
        with self._lock:
            self._executions[execution.execution_id] = execution
        return self._run_from_checkpoint(
            execution, clarification_resolver=clarification_resolver,
            max_reentries=max_reentries,
        )

    def resume(self, execution_id: str, *,
               clarification_resolver: Callable[[dict, int], dict | None] | None = None,
               max_reentries: int = 3) -> CrossDomainExecution:
        with self._lock:
            execution = self._executions.get(execution_id)
        if execution is None:
            raise DuomitError("NOT_FOUND", "Cross-domain execution is not available")
        if execution.state != "paused":
            raise DuomitError("CONFLICT", "Only a paused execution can be resumed")
        execution.state = "running"
        execution.pause_reason = None
        execution.missing_capability_id = None
        return self._run_from_checkpoint(
            execution, clarification_resolver=clarification_resolver,
            max_reentries=max_reentries,
        )

    def verify_execution(self, execution_id: str, *, verifier_id: str,
                         passed: bool, note: str = "") -> dict:
        """Turn a completed cross-domain result into enterprise experience only after review."""
        identifier(verifier_id)
        require(type(passed) is bool, "Verification decision must be boolean")
        with self._lock:
            execution = self._executions.get(execution_id)
        if execution is None:
            raise DuomitError("NOT_FOUND", "Cross-domain execution is not available")
        if execution.state != "completed":
            raise DuomitError("CONFLICT", "Only a completed execution can be verified")
        if execution.enterprise_experience_candidate_id is not None:
            raise DuomitError("CONFLICT", "Cross-domain execution is already verified")
        run = self._enterprise_experience.start_run(
            execution.organization_id, "enterprise", "workflow/cross_domain@1",
            f"verify:{execution.workflow_id}",
        )
        self._enterprise_experience.observe(run, "enterprise.execution_verified", {
            "execution_id": execution.execution_id,
            "verifier_id": verifier_id,
            "passed": passed,
            "note": note,
        })
        completion = self._enterprise_experience.complete_run(
            run,
            verified_success=passed,
            result_summary=note or (
                "Cross-domain execution independently verified"
                if passed else "Cross-domain execution verification failed"
            ),
            candidate_delta={
                "domains_used": sorted({s["domain"] for s in execution.completed_steps}),
                "stage_count": len(execution.stages),
                "providers": sorted({s["provider_id"] for s in execution.completed_steps}),
            } if passed else None,
            evidence_refs=tuple(s["evidence_id"] for s in execution.completed_steps),
        )
        execution.enterprise_experience_candidate_id = completion["candidate_experience_id"]
        return {
            "execution_id": execution.execution_id,
            "passed": passed,
            "candidate_experience_id": completion["candidate_experience_id"],
        }

    def _execute_step(self, execution: CrossDomainExecution, step: dict,
                      provider: BaseCapabilityDomain,
                      clarification_resolver: Callable[[dict, int], dict | None] | None,
                      max_reentries: int) -> list[CapabilityResult]:
        step_id = identifier(step["step_id"])
        cap_id = step["capability_id"]
        payload = dict(step.get("payload", {}))
        # Inject read-only summary of prior outputs without leaking private domain state.
        if execution.outputs_by_step:
            payload.setdefault("prior_outputs", dict(execution.outputs_by_step))
        history: list[CapabilityResult] = []
        attempt = 1
        while True:
            res = provider.invoke(CapabilityInvocation(
                organization_id=execution.organization_id,
                workflow_id=execution.workflow_id,
                step_id=step_id,
                capability_id=cap_id,
                payload=payload,
                attempt=attempt,
            ))
            history.append(res)
            if not res.needs_reentry:
                return history
            if clarification_resolver is None or attempt >= max_reentries:
                return history
            supplement = clarification_resolver(res.output, attempt)
            if not supplement:
                return history
            payload.update(supplement)
            attempt += 1

    def _run_from_checkpoint(
        self, execution: CrossDomainExecution, *,
        clarification_resolver: Callable[[dict, int], dict | None] | None,
        max_reentries: int,
    ) -> CrossDomainExecution:
        while execution.next_stage_index < len(execution.stages):
            stage = execution.stages[execution.next_stage_index]
            resolved: list[tuple[dict, BaseCapabilityDomain]] = []
            for step in stage:
                cap_id = step["capability_id"]
                provider = self._federation.resolve(cap_id)
                if provider is None:
                    # Safe recoverable pause: NEVER fake success when a capability is missing.
                    execution.state = "paused"
                    execution.pause_reason = "MISSING_CAPABILITY"
                    execution.missing_capability_id = cap_id
                    return execution
                resolved.append((step, provider))

            if len(resolved) == 1:
                step, provider = resolved[0]
                stage_histories = [(step, self._execute_step(
                    execution, step, provider, clarification_resolver, max_reentries
                ))]
            else:
                with ThreadPoolExecutor(max_workers=len(resolved)) as pool:
                    futures = [
                        (step, pool.submit(
                            self._execute_step, execution, step, provider,
                            clarification_resolver, max_reentries,
                        ))
                        for step, provider in resolved
                    ]
                    stage_histories = [(step, fut.result()) for step, fut in futures]

            for step, history in stage_histories:
                for res in history:
                    execution.completed_steps.append({
                        "stage_index": execution.next_stage_index,
                        "step_id": step["step_id"],
                        "domain": res.domain,
                        "capability_id": res.capability_id,
                        "provider_id": res.provider_id,
                        "status": res.status,
                        "attempt": res.evidence["attempt"],
                        "evidence_id": res.evidence["evidence_id"],
                        "experience_candidate_id": res.experience_candidate_id,
                    })
                final = history[-1]
                if final.status != "succeeded":
                    execution.state = "paused"
                    execution.pause_reason = final.status.upper()
                    return execution
                execution.outputs_by_step[step["step_id"]] = final.output

            execution.next_stage_index += 1

        execution.state = "completed"
        # Completion is evidence, not independent verification. It must not self-create
        # enterprise experience merely because every provider reported success.
        run = self._enterprise_experience.start_run(
            execution.organization_id, "enterprise", "workflow/cross_domain@1",
            execution.workflow_id,
        )
        self._enterprise_experience.complete_run(
            run, verified_success=False,
            result_summary=f"Completed {len(execution.completed_steps)} cross-domain invocations",
            candidate_delta=None,
            evidence_refs=tuple(s["evidence_id"] for s in execution.completed_steps),
        )
        return execution


class EnterpriseBuilderView:
    """Organization-level capability aggregator; explicitly distinct from BuilderDomain."""

    object_kind = "enterprise_builder"

    def __init__(self, federation: CapabilityFederation,
                 enterprise_experience: ExperiencePort):
        self._federation = federation
        self._enterprise_experience = enterprise_experience

    def snapshot(self, organization_id: str) -> dict:
        domains = {}
        for contract in self._federation.list_contracts():
            provider = self._federation.resolve(contract["capability_id"])
            if provider is not None:
                domains[contract["capability_id"]] = provider.strength_vector(organization_id)
        return {
            "object_kind": self.object_kind,
            "organization_id": organization_id,
            "capability_domains": domains,
            "enterprise_experiences": self._enterprise_experience.list_experiences(
                organization_id, "enterprise"
            ),
        }
