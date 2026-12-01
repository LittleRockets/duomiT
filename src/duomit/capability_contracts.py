"""Language-neutral capability contract schemas, conformance suite, and alternate providers.

Proves the P4 exit gate:
* Every capability unit is encapsulated behind versioned public contracts
  (matching ``protos/duomit/capability/v1/capability.proto``).
* ``run_provider_conformance_suite`` verifies any provider (Python or proxied Go
  service) emits digest-verified evidence, passes evaluation fixtures, and
  isolates organization experience.
* A second independent set of compatible providers (``NeedDomainStrictV1``,
  ``WorkflowDomainParallelV1``, ``BuilderDomainModularV1``, ``RunDomainAuditedV1``)
  completes the exact same enterprise goal without changing Workflow semantics.
"""

from __future__ import annotations

import uuid

from .capability_domains import (
    BaseCapabilityDomain,
    CapabilityContract,
    CapabilityInvocation,
    CapabilityResult,
)
from .contracts import digest
from .errors import DuomitError, require
from .experience_port import ExperiencePort


CAPABILITY_IO_CONTRACTS: dict[str, dict] = {
    "need/clarify@1": {
        "required_input_keys": {"goal"},
        "succeeded_output_keys": {"need_id", "goal", "constraints", "acceptance_criteria"},
    },
    "workflow/design@1": {
        "required_input_keys": {"goal"},
        "succeeded_output_keys": {"design_id", "goal", "stages"},
    },
    "builder/assemble@1": {
        "required_input_keys": {"goal"},
        "succeeded_output_keys": {"builder_spec_id", "goal", "deliverables", "verification_gates"},
    },
    "run/execute@1": {
        "required_input_keys": {"goal"},
        "succeeded_output_keys": {"receipt_id", "simulated", "side_effects", "goal"},
    },
}


def validate_capability_io(capability_id: str, payload: dict,
                           result: CapabilityResult) -> None:
    """Validate that an invocation and its output satisfy the public capability contract."""
    spec = CAPABILITY_IO_CONTRACTS.get(capability_id)
    if spec is None:
        raise DuomitError("UNKNOWN_CAPABILITY", f"No contract schema for {capability_id}")
    require(isinstance(payload, dict), "Capability payload must be an object")
    missing_in = spec["required_input_keys"] - set(payload)
    if missing_in:
        raise DuomitError("INVALID_CONTRACT", f"Missing required input keys: {sorted(missing_in)}")
    require(result.capability_id == capability_id, "Result capability_id mismatch")
    require(result.evidence.get("output_digest") == digest(result.output),
            "Capability evidence digest mismatch")
    if result.status == "succeeded":
        missing_out = spec["succeeded_output_keys"] - set(result.output)
        if missing_out:
            raise DuomitError(
                "INVALID_CONTRACT",
                f"Provider {result.provider_id} missing output keys: {sorted(missing_out)}",
            )


def run_provider_conformance_suite(provider: BaseCapabilityDomain) -> dict:
    """Run standardized contract, digest, and org-isolation checks on a capability unit."""
    require(provider.object_kind == "capability_domain",
            "Provider must declare capability_domain object_kind")
    cap_id = provider.contract.capability_id
    require(cap_id in CAPABILITY_IO_CONTRACTS, f"Unrecognized capability contract: {cap_id}")
    sample_payload = {"goal": "契约一致性基准目标", "constraints": ["零停机", "可审计"],
                      "deliverables": ["验收报告"]}
    res_a = provider.invoke(CapabilityInvocation(
        organization_id="conformance-org-a",
        workflow_id="wf-conformance-a",
        step_id="step-conformance",
        capability_id=cap_id,
        payload=sample_payload,
    ))
    validate_capability_io(cap_id, sample_payload, res_a)
    require(res_a.status == "succeeded", "Conformance baseline invocation must succeed")
    verification = provider.verify_outcome(
        res_a,
        organization_id="conformance-org-a",
        verifier_id="conformance-suite",
        passed=True,
        note="Public contract, output digest and baseline fixture verified",
        verification_refs=("public-contract", "baseline-fixture"),
    )
    require(verification["candidate_experience_id"] is not None,
            "Independent conformance verification did not create a candidate")

    # Verify organization isolation in strength/experience accounting.
    vec_a = provider.strength_vector("conformance-org-a")
    vec_b = provider.strength_vector("conformance-org-b")
    require(vec_b["invocations"] == 0 and vec_b["verified_outcomes"] == 0
            and vec_b["candidate_experiences"] == 0
            and vec_b["active_experiences"] == 0,
            "Provider leaked metrics or experience across organizations")

    eval_report = provider.evaluate("conformance-org-a", [
        {"payload": sample_payload, "expected_status": "succeeded"},
    ])
    require(eval_report["pass_rate"] == 1.0, "Provider failed conformance benchmark")
    return {
        "provider_id": provider.provider_id,
        "domain": provider.domain,
        "capability_id": cap_id,
        "conformance_passed": True,
        "verified_candidates_org_a": vec_a["candidate_experiences"],
    }


# ---------------------------------------------------------------------------
# Second compatible provider family (proves multi-combination replaceability)
# ---------------------------------------------------------------------------

class NeedDomainStrictV1(BaseCapabilityDomain):
    """Alternate Need unit enforcing explicit risk tier tagging."""

    def __init__(self, *, experience_port: ExperiencePort | None = None):
        super().__init__(
            domain="need",
            provider_id="need-strict-v1",
            contract=CapabilityContract(
                domain="need", capability_id="need/clarify@1", version="1.1.0",
                description="Clarify goal with explicit risk classification",
            ),
            experience_port=experience_port,
        )

    def _execute(self, invocation: CapabilityInvocation,
                 advice_items: tuple[dict, ...]) -> tuple[str, dict, dict | None, bool]:
        goal = str(invocation.payload.get("goal", "")).strip()
        constraints = list(invocation.payload.get("constraints", []))
        if not goal or not constraints:
            return "needs_clarification", {"goal": goal, "missing": ["constraints"]}, None, True
        output = {
            "need_id": f"need-strict-{uuid.uuid4().hex[:10]}",
            "goal": goal,
            "constraints": constraints,
            "acceptance_criteria": ["合规基线核验", "独立验收签字"],
            "risk_tier": "controlled",
        }
        return "succeeded", output, {"policy": "strict_risk_tier"}, False


class WorkflowDomainParallelV1(BaseCapabilityDomain):
    """Alternate Workflow unit emitting parallel verification-ready stage plans."""

    def __init__(self, *, experience_port: ExperiencePort | None = None):
        super().__init__(
            domain="workflow",
            provider_id="workflow-parallel-v1",
            contract=CapabilityContract(
                domain="workflow", capability_id="workflow/design@1", version="1.2.0",
                description="Design capability stages with checkpoint annotations",
            ),
            experience_port=experience_port,
        )

    def _execute(self, invocation: CapabilityInvocation,
                 advice_items: tuple[dict, ...]) -> tuple[str, dict, dict | None, bool]:
        goal = str(invocation.payload.get("goal", ""))
        output = {
            "design_id": f"wf-par-{uuid.uuid4().hex[:10]}",
            "goal": goal,
            "stages": [["builder/assemble@1"], ["run/execute@1"]],
            "checkpoint_policy": "per_stage",
        }
        return "succeeded", output, {"checkpoint_policy": "per_stage"}, False


class BuilderDomainModularV1(BaseCapabilityDomain):
    """Alternate Builder unit producing modular manifest bundles."""

    def __init__(self, *, experience_port: ExperiencePort | None = None):
        super().__init__(
            domain="builder",
            provider_id="builder-modular-v1",
            contract=CapabilityContract(
                domain="builder", capability_id="builder/assemble@1", version="1.3.0",
                description="Assemble modular deliverable bundle with hash manifest",
            ),
            experience_port=experience_port,
        )

    def _execute(self, invocation: CapabilityInvocation,
                 advice_items: tuple[dict, ...]) -> tuple[str, dict, dict | None, bool]:
        goal = str(invocation.payload.get("goal", ""))
        deliverables = list(invocation.payload.get("deliverables", ["模块化交付包"]))
        output = {
            "builder_spec_id": f"bld-mod-{uuid.uuid4().hex[:10]}",
            "goal": goal,
            "deliverables": deliverables,
            "verification_gates": ["schema_conformance", "digest_match", "human_signoff"],
            "assembled_by": self.provider_id,
        }
        return "succeeded", output, {"modular": True, "gates": 3}, False


class RunDomainAuditedV1(BaseCapabilityDomain):
    """Alternate simulated Run unit recording explicit sandbox dry-run trace."""

    def __init__(self, *, experience_port: ExperiencePort | None = None):
        super().__init__(
            domain="run",
            provider_id="run-audited-v1",
            contract=CapabilityContract(
                domain="run", capability_id="run/execute@1", version="1.1.0",
                description="Execute audited simulated run with zero external side effects",
            ),
            experience_port=experience_port,
        )

    def _execute(self, invocation: CapabilityInvocation,
                 advice_items: tuple[dict, ...]) -> tuple[str, dict, dict | None, bool]:
        output = {
            "receipt_id": f"rcpt-aud-{uuid.uuid4().hex[:10]}",
            "simulated": True,
            "side_effects": [],
            "goal": str(invocation.payload.get("goal", "")),
            "executed_by": self.provider_id,
            "isolation_mode": "simulated_dry_run",
        }
        return "succeeded", output, {"isolation_mode": "simulated_dry_run"}, False
