"""End-to-end R1 orchestrator connecting P3 Tasks -> P4 Domains/Tools -> P5 Sandbox -> Cross-Unit Handoff.

Implements the concrete enterprise scenario from ``docs/CORE_FRAMEWORK.zh-CN.md``:
1. A member (or agent task) invokes duomiT on a Workflow Task (e.g. "设计一个手柄").
2. NeedDomain validates/clarifies constraints.
3. ExecutionGrant is issued for ONLY the declared tools/MCPs/Skills and input artifacts.
4. Builder runs substantive tools (research Skill, CAD/SolidWorks MCP, doc packager)
   and stages real produced files through the configured SandboxAdapter.
5. Produced immutable Artifacts are attached to the P3 Task via ``submit_task_artifact``
   and submitted for independent human verification (never self-completed).
6. Upon independent approval, ``verify_and_handoff_downstream`` records verified
   experience into ``ExperiencePort`` and optionally triggers a downstream Workflow
   in another organization unit (e.g. Procurement -> vendor customization) carrying
   the verified artifact digests.
"""

from __future__ import annotations

import uuid

from .capability_domains import CapabilityInvocation, NeedDomain, WorkflowDomain
from .errors import DuomitError, require
from .execution_sandbox import ExecutionGrantStore, SandboxAdapter, SandboxExecutionPlan
from .experience_bridge import record_verified_workflow_outcome
from .experience_port import ExperiencePort
from .tool_catalog import ToolCatalog
from .workflow_lifecycle import WorkflowActor, WorkflowLifecycleStore


def execute_task_with_capabilities(
    *,
    workflow_store: WorkflowLifecycleStore,
    grant_store: ExecutionGrantStore,
    tool_catalog: ToolCatalog,
    sandbox_adapter: SandboxAdapter,
    experience_port: ExperiencePort,
    issuer_membership_id: str,
    actor: WorkflowActor,
    task_id: str,
    expected_revision: int,
    goal: str,
    constraints: list[str],
    tool_ids: list[str],
    input_artifacts: dict[str, str] | None = None,
) -> dict:
    """Run Need -> Workflow -> Grant -> substantive Builder tools -> Sandbox -> Task submission."""
    require(isinstance(tool_ids, list) and 1 <= len(tool_ids) <= 10,
            "At least one registered tool/MCP/skill is required")
    for tid in tool_ids:
        if tool_catalog.resolve(tid) is None:
            raise DuomitError("UNKNOWN_TOOL", f"Tool or MCP is not registered: {tid}")

    # 1. Need domain clarifies and validates constraints before any production begins.
    need = NeedDomain(experience_port=experience_port)
    need_res = need.invoke(CapabilityInvocation(
        organization_id=actor.organization_id,
        workflow_id=task_id,
        step_id="need_clarify",
        capability_id="need/clarify@1",
        payload={"goal": goal, "constraints": constraints},
    ))
    if need_res.status != "succeeded":
        return {
            "status": "needs_clarification",
            "need": need_res.output,
            "workflow_task": None,
        }

    # 2. Workflow domain records the tool/MCP/Skill execution plan.
    wf_domain = WorkflowDomain(experience_port=experience_port)
    wf_plan = wf_domain.invoke(CapabilityInvocation(
        organization_id=actor.organization_id,
        workflow_id=task_id,
        step_id="workflow_plan",
        capability_id="workflow/design@1",
        payload={"goal": goal, "tool_ids": tool_ids},
    ))

    # 3. Ensure task is accepted by the current assignee before substantive production.
    current_rev = expected_revision
    wb = workflow_store.workbench(actor)
    matching = [t for t in wb["tasks"] if t["task_id"] == task_id]
    if matching and matching[0]["state"] == "offered":
        accepted = workflow_store.accept_assignment(
            actor, task_id=task_id, expected_revision=current_rev
        )
        current_rev = accepted.revision

    # 4. Issue least-privilege ExecutionGrant for ONLY the declared tools & inputs.
    staged_inputs = dict(input_artifacts or {})
    grant = grant_store.issue_grant(
        organization_id=actor.organization_id,
        workflow_id=matching[0]["workflow_id"] if matching else task_id,
        task_id=task_id,
        issued_by_membership_id=issuer_membership_id,
        subject_membership_id=actor.membership_id,
        idempotency_key=f"exec-{task_id}-{uuid.uuid4().hex[:8]}",
        allowed_artifact_ids=tuple(staged_inputs.keys()),
        allowed_tools=tuple(tool_ids),
        max_side_effects=1,
        max_output_bytes=262144,
    )

    # 5. Substantive Builder execution: invoke each registered Tool/MCP/Skill.
    produced_artifacts = []
    summaries = []
    output_files: dict[str, str] = {}
    for tid in tool_ids:
        tool_res = tool_catalog.invoke(tid, {
            "goal": goal,
            "constraints": constraints,
            "upstream_files": [a.filename for a in produced_artifacts],
        })
        summaries.append(tool_res.summary)
        for art in tool_res.artifacts:
            produced_artifacts.append(art)
            output_files[art.filename] = art.content

    # 6. Execute & verify outputs inside the configured SandboxAdapter under Grant constraints.
    receipt = grant_store.execute_grant(
        actor.organization_id, grant.grant_id,
        SandboxExecutionPlan(
            artifact_reads=tuple(staged_inputs.keys()),
            tool_calls=tuple(tool_ids),
            output_files=output_files,
        ),
        adapter=sandbox_adapter,
        artifacts=staged_inputs,
    )
    if receipt.status != "succeeded":
        raise DuomitError("SANDBOX_POLICY_VIOLATION",
                          receipt.denial_reason or "Sandbox execution failed")

    # 7. Attach real immutable Artifacts to the P3 Workflow Task and submit for verification!
    attached_records = []
    for art in produced_artifacts:
        attached = workflow_store.submit_task_artifact(
            actor, task_id=task_id, expected_revision=current_rev,
            title=art.title, media_type=art.media_type, content=art.content,
        )
        attached_records.append(attached["artifact"])
        current_rev = attached["workflow_task"]["revision"]

    submitted = workflow_store.submit_task_result(
        actor, task_id=task_id, expected_revision=current_rev,
        result_summary="；".join(summaries),
    )
    return {
        "status": "submitted",
        "need": need_res.output,
        "workflow_plan": wf_plan.output,
        "grant": grant.to_public_dict(),
        "receipt": receipt.to_public_dict(),
        "artifacts": attached_records,
        "workflow_task": submitted.to_public_dict(),
    }


def verify_and_handoff_downstream(
    *,
    workflow_store: WorkflowLifecycleStore,
    experience_port: ExperiencePort,
    verifier_actor: WorkflowActor,
    task_id: str,
    expected_revision: int,
    decision: str,
    note: str | None = None,
    downstream_handoff: dict | None = None,
) -> dict:
    """Independently verify a Task, mint verified experience, and optionally trigger a downstream unit Workflow."""
    verified_task = workflow_store.verify_task_result(
        verifier_actor, task_id=task_id, expected_revision=expected_revision,
        decision=decision, note=note,
    )
    outcome = record_verified_workflow_outcome(
        experience_port,
        organization_id=verifier_actor.organization_id,
        workflow_id=verified_task.workflow_id,
        task_id=verified_task.task_id,
        decision=decision,
        result_summary=verified_task.result_summary,
        note=note,
    )
    downstream_task = None
    if decision == "approve" and downstream_handoff:
        artifacts = workflow_store.list_task_artifacts(verifier_actor, task_id=task_id)
        refs = ", ".join(f"{a['title']}({a['content_sha256'][:10]})" for a in artifacts)
        objective = downstream_handoff["objective"]
        if refs:
            objective = f"{objective} [已验收上游产物: {refs}]"
        downstream_task = workflow_store.start_workflow(
            verifier_actor,
            title=downstream_handoff["title"],
            objective=objective,
            first_task_title=downstream_handoff["first_task_title"],
            expected_result=downstream_handoff["expected_result"],
            assignee_membership_id=downstream_handoff["assignee_membership_id"],
            unit_id=downstream_handoff.get("unit_id"),
            parent_workflow_id=downstream_handoff.get("parent_workflow_id"),
        ).to_public_dict()
    return {
        "workflow_task": verified_task.to_public_dict(),
        "experience_candidate_id": outcome["candidate_experience_id"],
        "downstream_workflow_task": downstream_task,
    }
