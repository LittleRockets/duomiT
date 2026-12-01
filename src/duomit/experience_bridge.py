"""Bridge P3 verified workflow outcomes and human edit-diffs into P4 ExperiencePort.

This module keeps P3 workflow/governance stores decoupled from P4 capability
domains: it consumes only public verification results and exported governance
signals, and writes exclusively through ``ExperiencePort``.
"""

from __future__ import annotations

from .errors import require
from .experience_port import ExperiencePort


def record_verified_workflow_outcome(
    experience_port: ExperiencePort, *,
    organization_id: str,
    workflow_id: str,
    task_id: str,
    decision: str,
    result_summary: str | None = None,
    note: str | None = None,
    edit_diff: dict | None = None,
) -> dict:
    """Record an independent Task verification decision into the workflow domain's ExperiencePort.

    Only ``approve`` yields ``verified_success=True`` and a candidate strategy delta.
    ``rework`` records negative feedback and never creates an activatable candidate.
    """
    require(decision in ("approve", "rework"), "Invalid verification decision")
    run = experience_port.start_run(
        organization_id, "workflow", "workflow/design@1",
        f"verify:{workflow_id}:{task_id}",
    )
    if decision == "rework":
        experience_port.record_feedback(
            run, accepted=False, note=note or "Returned for rework during verification",
        )
        return experience_port.complete_run(
            run, verified_success=False,
            result_summary=f"Task {task_id} returned for rework: {note or ''}".strip(),
            evidence_refs=(workflow_id, task_id),
        )

    experience_port.observe(run, "workflow.task_verified", {
        "workflow_id": workflow_id,
        "task_id": task_id,
        "has_edit_diff": bool(edit_diff),
    })
    experience_port.record_feedback(
        run, accepted=True, note=note or "Independently verified",
    )
    delta = {
        "source": "verified_workflow_task",
        "workflow_id": workflow_id,
        "task_id": task_id,
        "result_present": bool(result_summary),
    }
    if edit_diff:
        delta["edit_diff"] = edit_diff
    return experience_port.complete_run(
        run, verified_success=True,
        result_summary=result_summary or f"Verified task {task_id}",
        candidate_delta=delta,
        evidence_refs=(workflow_id, task_id),
    )


def sync_draft_experience_signals(
    experience_port: ExperiencePort, *,
    organization_id: str,
    signals: list[dict],
) -> dict:
    """Idempotently ingest human draft edit-diffs / from-scratch builds into domain candidates."""
    existing = experience_port.list_experiences(organization_id, "workflow")
    seen_drafts = {
        ref for record in existing for ref in record.get("evidence_refs", [])
    }
    ingested: list[str] = []
    skipped = 0
    for signal in signals:
        draft_id = signal.get("draft_id")
        if not draft_id or draft_id in seen_drafts:
            skipped += 1
            continue
        run = experience_port.start_run(
            organization_id, "workflow", "workflow/design@1",
            f"draft_signal:{draft_id}",
        )
        edit_diff = signal.get("edit_diff") or {}
        experience_port.observe(run, "workflow.draft_signal", {
            "draft_id": draft_id,
            "mode": signal.get("mode"),
            "is_from_scratch": bool(edit_diff.get("is_from_scratch")),
        })
        res = experience_port.complete_run(
            run, verified_success=True,
            result_summary=f"Approved & instantiated draft {draft_id}",
            candidate_delta={
                "source": "human_draft_signal",
                "mode": signal.get("mode"),
                "node_count": signal.get("node_count", 1),
                "edit_diff": edit_diff,
            },
            evidence_refs=(draft_id, *(
                (signal["workflow_id"],) if signal.get("workflow_id") else ()
            )),
        )
        if res["candidate_experience_id"]:
            ingested.append(res["candidate_experience_id"])
            seen_drafts.add(draft_id)
    return {"ingested_count": len(ingested), "skipped_count": skipped,
            "candidate_ids": ingested}
