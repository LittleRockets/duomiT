"""Local visual adapter for the organization login module.

The HTTP adapter is intentionally thin: authentication, Membership checks and
role authorization remain in :mod:`duomit.access_control`.  Production
deployments must place it behind the configured TLS gateway.
"""

from __future__ import annotations

import argparse
from http import cookies
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import secrets
from urllib.parse import urlsplit

from .access_control import (
    OrganizationAccessStore,
    ROLE_IDENTITY_ADMINISTRATOR,
    ROLE_MEMBER,
    ROLE_ORGANIZATION_OWNER,
)
from .capability_domains import (
    BuilderDomain,
    CapabilityFederation,
    CrossDomainCoordinator,
    EnterpriseBuilderView,
    NeedDomain,
    RunDomain,
    WorkflowDomain,
)
from .contracts import fields, strict_json
from .errors import DuomitError, require
from .execution_sandbox import (
    DockerSandboxAdapter,
    ExecutionGrantStore,
    IsolatedDirectorySandboxAdapter,
    SandboxExecutionPlan,
    SimulatedSandboxAdapter,
)
from .experience_bridge import (
    record_verified_workflow_outcome,
    sync_draft_experience_signals,
)
from .experience_port import ExperiencePort, ReferenceExperienceStore
from .tool_catalog import ToolCatalog, create_default_tool_catalog
from .workflow_governance import GovernanceActor, WorkflowGovernanceStore
from .workflow_lifecycle import WorkflowActor, WorkflowLifecycleStore
from .workflow_orchestrator import (
    execute_task_with_capabilities,
    verify_and_handoff_downstream,
)


_COOKIE_NAME = "duomit_access"
_CSRF_COOKIE_NAME = "duomit_csrf"


class AccessApplication:
    def __init__(self, store: OrganizationAccessStore,
                 workflow_store: WorkflowLifecycleStore | None = None,
                 governance_store: WorkflowGovernanceStore | None = None,
                 experience_store: ExperiencePort | None = None,
                 federation: CapabilityFederation | None = None,
                 coordinator: CrossDomainCoordinator | None = None,
                 grant_store: ExecutionGrantStore | None = None,
                 sandbox_adapters: dict | None = None,
                 tool_catalog: ToolCatalog | None = None):
        self.store = store
        self.workflow_store = workflow_store
        self.governance_store = governance_store
        self.experience_store = experience_store
        self.federation = federation
        self.coordinator = coordinator
        self.grant_store = grant_store
        self.tool_catalog = tool_catalog or create_default_tool_catalog()
        self.sandbox_adapters = sandbox_adapters or {
            "simulated": SimulatedSandboxAdapter(),
            "isolated_dir": IsolatedDirectorySandboxAdapter(),
            "docker": DockerSandboxAdapter(),
        }
        self.enterprise_builder = (
            EnterpriseBuilderView(federation, experience_store)
            if federation is not None and experience_store is not None else None
        )

    @staticmethod
    def _require_owner(context) -> None:
        if ROLE_ORGANIZATION_OWNER not in context.roles:
            raise DuomitError("FORBIDDEN", "Organization ownership is required")

    def _actor_scope(self, context) -> dict:
        if self.governance_store is None:
            return {"lead_unit_ids": (), "member_unit_ids": (),
                    "unit_names": {}, "pending_reviews_by_unit": {}}
        return self.governance_store.actor_scope(self._governance_actor(context))

    def _workflow_actor(self, context) -> WorkflowActor:
        scope = self._actor_scope(context)
        return WorkflowActor(
            context.organization_id,
            context.principal_id,
            context.membership_id,
            ROLE_ORGANIZATION_OWNER in context.roles,
            scope["lead_unit_ids"],
        )

    @staticmethod
    def _governance_actor(context) -> GovernanceActor:
        return GovernanceActor(
            context.organization_id,
            context.principal_id,
            context.membership_id,
            ROLE_ORGANIZATION_OWNER in context.roles,
        )

    def _session_payload(self, context) -> dict:
        scope = self._actor_scope(context)
        is_owner = ROLE_ORGANIZATION_OWNER in context.roles
        payload = context.to_public_dict()
        payload["can_manage_identity"] = context.is_administrator
        payload["can_manage_workflows"] = is_owner
        payload["can_use_governance"] = True
        payload["view_level"] = (
            "executive" if is_owner else ("lead" if scope["lead_unit_ids"] else "member")
        )
        return payload

    def _workflow_command_context(self, access_token, csrf_token):
        """Workflow writes always need an authenticated, CSRF-verified session."""
        require(self.workflow_store is not None, "Workflow service is unavailable")
        return self.store.validate_csrf(access_token, csrf_token)

    def dispatch(self, method: str, path: str, data: dict | None = None, *,
                 access_token: str | None = None, csrf_token: str | None = None,
                 client_context: str = "browser") -> dict:
        data = data or {}
        if method == "GET" and path == "status":
            return self.store.deployment_status()
        if method == "POST" and path == "login":
            fields(data, {"organization_id", "login_name", "password"})
            grant = self.store.login(
                organization_id=data["organization_id"],
                login_name=data["login_name"],
                password=data["password"],
                client_context=client_context,
            )
            return {
                "access_token": grant.access_token,
                "csrf_token": grant.csrf_token,
                "session": self._session_payload(grant.context),
                "destination": "admin" if grant.context.is_administrator else "workbench",
            }
        if method == "GET" and path == "session":
            context = self.store.authenticate(access_token)
            return {"session": self._session_payload(context),
                    "destination": "admin" if context.is_administrator else "workbench"}
        if method == "POST" and path == "session/renew":
            self.store.validate_csrf(access_token, csrf_token)
            fields(data, set())
            grant = self.store.renew_session(access_token)
            return {
                "access_token": grant.access_token,
                "csrf_token": grant.csrf_token,
                "session": self._session_payload(grant.context),
                "renewed": True,
            }
        if method == "GET" and path == "workbench":
            context = self.store.authenticate(access_token)
            if self.workflow_store is not None:
                projection = self.workflow_store.workbench(self._workflow_actor(context))
                return {
                    "session": context.to_public_dict(),
                    **projection,
                    "message": ("尚无分配给你的 Workflow Task。"
                                if not projection["tasks"] else
                                "所有任务都属于 Workflow，并通过 Command 改变状态。"),
                }
            return {
                "session": context.to_public_dict(),
                "summary": {"active_tasks": 0, "pending_decisions": 0, "deliveries": 0},
                "message": "工作台投影将在 Workflow 与 Task 阶段接入。",
            }
        if method == "POST" and path == "workflows/start":
            require(self.workflow_store is not None, "Workflow service is unavailable")
            context = self.store.validate_csrf(access_token, csrf_token)
            if "tasks" in data:
                fields(data, {"title", "objective", "tasks"},
                       {"parent_workflow_id", "unit_id"})
                task = self.workflow_store.start_workflow(
                    self._workflow_actor(context),
                    title=data["title"], objective=data["objective"],
                    tasks=data["tasks"],
                    parent_workflow_id=data.get("parent_workflow_id") or None,
                    unit_id=data.get("unit_id") or None,
                )
            else:
                fields(data, {"title", "objective", "first_task_title",
                              "expected_result", "assignee_membership_id"},
                       {"parent_workflow_id", "unit_id"})
                task = self.workflow_store.start_workflow(
                    self._workflow_actor(context),
                    title=data["title"],
                    objective=data["objective"],
                    first_task_title=data["first_task_title"],
                    expected_result=data["expected_result"],
                    assignee_membership_id=data["assignee_membership_id"],
                    parent_workflow_id=data.get("parent_workflow_id") or None,
                    unit_id=data.get("unit_id") or None,
                )
            return {"workflow_task": task.to_public_dict()}
        if method == "POST" and path == "workflows/cancel":
            context = self._workflow_command_context(access_token, csrf_token)
            fields(data, {"workflow_id", "reason"})
            return self.workflow_store.cancel_workflow(
                self._workflow_actor(context),
                workflow_id=data["workflow_id"], reason=data["reason"],
            )
        if method == "GET" and path == "projects":
            require(self.workflow_store is not None, "Workflow service is unavailable")
            context = self.store.authenticate(access_token)
            scope = self._actor_scope(context)
            return self.workflow_store.project_view(
                self._workflow_actor(context),
                unit_names=scope["unit_names"],
                pending_reviews_by_unit=scope["pending_reviews_by_unit"],
            )
        if method == "POST" and path == "projects/rebuild":
            context = self._workflow_command_context(access_token, csrf_token)
            fields(data, set())
            stats = self.workflow_store.rebuild_projections(self._workflow_actor(context))
            return {"rebuilt": True, **stats}
        if method == "POST" and path == "tasks/accept":
            context = self._workflow_command_context(access_token, csrf_token)
            fields(data, {"task_id", "expected_revision"})
            task = self.workflow_store.accept_assignment(
                self._workflow_actor(context),
                task_id=data["task_id"],
                expected_revision=data["expected_revision"],
            )
            return {"workflow_task": task.to_public_dict()}
        if method == "POST" and path == "tasks/decline":
            context = self._workflow_command_context(access_token, csrf_token)
            fields(data, {"task_id", "expected_revision", "reason"})
            task = self.workflow_store.decline_assignment(
                self._workflow_actor(context),
                task_id=data["task_id"],
                expected_revision=data["expected_revision"],
                reason=data["reason"],
            )
            return {"workflow_task": task.to_public_dict()}
        if method == "POST" and path == "tasks/submit":
            context = self._workflow_command_context(access_token, csrf_token)
            fields(data, {"task_id", "expected_revision", "result_summary"})
            task = self.workflow_store.submit_task_result(
                self._workflow_actor(context),
                task_id=data["task_id"],
                expected_revision=data["expected_revision"],
                result_summary=data["result_summary"],
            )
            return {"workflow_task": task.to_public_dict()}
        if method == "POST" and path == "tasks/progress":
            context = self._workflow_command_context(access_token, csrf_token)
            fields(data, {"task_id", "expected_revision", "progress_percent", "note"})
            task = self.workflow_store.report_task_progress(
                self._workflow_actor(context),
                task_id=data["task_id"],
                expected_revision=data["expected_revision"],
                progress_percent=data["progress_percent"],
                note=data["note"],
            )
            return {"workflow_task": task.to_public_dict()}
        if method == "POST" and path == "tasks/support":
            context = self._workflow_command_context(access_token, csrf_token)
            fields(data, {"task_id", "expected_revision", "reason"})
            task = self.workflow_store.request_task_support(
                self._workflow_actor(context),
                task_id=data["task_id"],
                expected_revision=data["expected_revision"],
                reason=data["reason"],
            )
            return {"workflow_task": task.to_public_dict()}
        if method == "POST" and path == "tasks/artifacts":
            context = self._workflow_command_context(access_token, csrf_token)
            fields(data, {"task_id", "expected_revision", "title", "media_type", "content"})
            return self.workflow_store.submit_task_artifact(
                self._workflow_actor(context),
                task_id=data["task_id"],
                expected_revision=data["expected_revision"],
                title=data["title"],
                media_type=data["media_type"],
                content=data["content"],
            )
        if method == "GET" and path.startswith("tasks/artifacts/"):
            require(self.workflow_store is not None, "Workflow service is unavailable")
            context = self.store.authenticate(access_token)
            task_id = path[len("tasks/artifacts/"):]
            return {
                "artifacts": self.workflow_store.list_task_artifacts(
                    self._workflow_actor(context), task_id=task_id
                )
            }
        if method == "POST" and path == "tasks/handoff/request":
            context = self._workflow_command_context(access_token, csrf_token)
            fields(data, {"task_id", "expected_revision", "target_membership_id", "note"})
            task = self.workflow_store.request_task_handoff(
                self._workflow_actor(context),
                task_id=data["task_id"],
                expected_revision=data["expected_revision"],
                target_membership_id=data["target_membership_id"],
                note=data["note"],
            )
            return {"workflow_task": task.to_public_dict()}
        if method == "POST" and path == "tasks/handoff/respond":
            context = self._workflow_command_context(access_token, csrf_token)
            fields(data, {"task_id", "expected_revision", "decision"}, {"note"})
            task = self.workflow_store.respond_task_handoff(
                self._workflow_actor(context),
                task_id=data["task_id"],
                expected_revision=data["expected_revision"],
                decision=data["decision"],
                note=data.get("note"),
            )
            return {"workflow_task": task.to_public_dict()}
        if method == "GET" and path == "workflows":
            require(self.workflow_store is not None, "Workflow service is unavailable")
            context = self.store.authenticate(access_token)
            return self.workflow_store.workflow_overview(self._workflow_actor(context))
        if method == "GET" and path == "tools":
            self.store.authenticate(access_token)
            return {"tools": self.tool_catalog.list_tools()}
        if method == "POST" and path == "tasks/execute":
            context = self._workflow_command_context(access_token, csrf_token)
            require(self.grant_store is not None and self.experience_store is not None,
                    "Execution capability services are unavailable")
            fields(data, {"task_id", "expected_revision", "goal", "constraints", "tool_ids"},
                   {"adapter", "input_artifacts"})
            adapter_key = data.get("adapter", "isolated_dir")
            require(adapter_key in self.sandbox_adapters, "Unknown sandbox adapter")
            return execute_task_with_capabilities(
                workflow_store=self.workflow_store,
                grant_store=self.grant_store,
                tool_catalog=self.tool_catalog,
                sandbox_adapter=self.sandbox_adapters[adapter_key],
                experience_port=self.experience_store,
                issuer_membership_id=context.membership_id,
                actor=self._workflow_actor(context),
                task_id=data["task_id"],
                expected_revision=data["expected_revision"],
                goal=data["goal"],
                constraints=data["constraints"],
                tool_ids=data["tool_ids"],
                input_artifacts=data.get("input_artifacts"),
            )
        if method == "POST" and path == "workflows/tasks/verify":
            context = self._workflow_command_context(access_token, csrf_token)
            fields(data, {"task_id", "expected_revision", "decision"},
                   {"note", "downstream_handoff"})
            if self.experience_store is not None:
                return verify_and_handoff_downstream(
                    workflow_store=self.workflow_store,
                    experience_port=self.experience_store,
                    verifier_actor=self._workflow_actor(context),
                    task_id=data["task_id"],
                    expected_revision=data["expected_revision"],
                    decision=data["decision"],
                    note=data.get("note"),
                    downstream_handoff=data.get("downstream_handoff"),
                )
            task = self.workflow_store.verify_task_result(
                self._workflow_actor(context),
                task_id=data["task_id"],
                expected_revision=data["expected_revision"],
                decision=data["decision"],
                note=data.get("note"),
            )
            return {"workflow_task": task.to_public_dict()}
        if method == "POST" and path == "workflows/tasks/reassign":
            context = self._workflow_command_context(access_token, csrf_token)
            fields(data, {"task_id", "expected_revision", "assignee_membership_id"})
            task = self.workflow_store.reassign_task(
                self._workflow_actor(context),
                task_id=data["task_id"],
                expected_revision=data["expected_revision"],
                assignee_membership_id=data["assignee_membership_id"],
            )
            return {"workflow_task": task.to_public_dict()}
        if method == "GET" and path == "governance":
            require(self.governance_store is not None,
                    "Workflow governance service is unavailable")
            context = self.store.authenticate(access_token)
            return self.governance_store.dashboard(self._governance_actor(context))
        if method == "POST" and path == "governance/units":
            require(self.governance_store is not None,
                    "Workflow governance service is unavailable")
            context = self.store.validate_csrf(access_token, csrf_token)
            fields(data, {"name", "lead_membership_id", "member_membership_ids"},
                   {"parent_unit_id"})
            require(isinstance(data["member_membership_ids"], list),
                    "Unit members must be a list")
            unit = self.governance_store.create_unit(
                self._governance_actor(context), name=data["name"],
                lead_membership_id=data["lead_membership_id"],
                member_membership_ids=tuple(data["member_membership_ids"]),
                parent_unit_id=data.get("parent_unit_id"),
            )
            return {"unit": unit}
        if method == "POST" and path == "governance/drafts":
            require(self.governance_store is not None,
                    "Workflow governance service is unavailable")
            context = self.store.validate_csrf(access_token, csrf_token)
            if "nodes" in data:
                fields(data, {"unit_id", "title", "objective", "mode", "nodes"},
                       {"parent_workflow_id", "ai_baseline_nodes"})
                draft = self.governance_store.create_draft(
                    self._governance_actor(context),
                    unit_id=data["unit_id"], title=data["title"],
                    objective=data["objective"], mode=data["mode"],
                    nodes=data["nodes"],
                    ai_baseline_nodes=data.get("ai_baseline_nodes"),
                    parent_workflow_id=data.get("parent_workflow_id") or None,
                )
            else:
                fields(data, {"unit_id", "title", "objective", "first_task_title",
                              "expected_result", "first_assignee_membership_id", "mode"},
                       {"parent_workflow_id"})
                draft = self.governance_store.create_draft(
                    self._governance_actor(context),
                    unit_id=data["unit_id"], title=data["title"],
                    objective=data["objective"],
                    first_task_title=data["first_task_title"],
                    expected_result=data["expected_result"],
                    first_assignee_membership_id=data["first_assignee_membership_id"],
                    mode=data["mode"],
                    parent_workflow_id=data.get("parent_workflow_id") or None,
                )
            return {"draft": draft.to_public_dict()}
        if method == "POST" and path == "governance/drafts/update":
            require(self.governance_store is not None,
                    "Workflow governance service is unavailable")
            context = self.store.validate_csrf(access_token, csrf_token)
            if "nodes" in data:
                fields(data, {"draft_id", "expected_revision", "title", "objective",
                              "mode", "nodes"}, {"parent_workflow_id"})
                draft = self.governance_store.update_draft(
                    self._governance_actor(context),
                    draft_id=data["draft_id"],
                    expected_revision=data["expected_revision"],
                    title=data["title"], objective=data["objective"],
                    mode=data["mode"], nodes=data["nodes"],
                    parent_workflow_id=data.get("parent_workflow_id") or None,
                )
            else:
                fields(data, {"draft_id", "expected_revision", "title", "objective",
                              "first_task_title", "expected_result",
                              "first_assignee_membership_id", "mode"},
                       {"parent_workflow_id"})
                draft = self.governance_store.update_draft(
                    self._governance_actor(context),
                    draft_id=data["draft_id"],
                    expected_revision=data["expected_revision"],
                    title=data["title"], objective=data["objective"],
                    first_task_title=data["first_task_title"],
                    expected_result=data["expected_result"],
                    first_assignee_membership_id=data["first_assignee_membership_id"],
                    mode=data["mode"],
                    parent_workflow_id=data.get("parent_workflow_id") or None,
                )
            return {"draft": draft.to_public_dict()}
        if method == "POST" and path == "governance/drafts/advise":
            require(self.governance_store is not None,
                    "Workflow governance service is unavailable")
            context = self.store.validate_csrf(access_token, csrf_token)
            fields(data, {"unit_id", "title", "objective", "mode"}, {"nodes"})
            return self.governance_store.advise_draft_nodes(
                self._governance_actor(context),
                unit_id=data["unit_id"], title=data["title"],
                objective=data["objective"], mode=data["mode"],
                nodes=data.get("nodes"),
            )
        if method == "GET" and path == "governance/experience-signals":
            require(self.governance_store is not None,
                    "Workflow governance service is unavailable")
            context = self.store.authenticate(access_token)
            return {
                "signals": self.governance_store.list_experience_signals(
                    self._governance_actor(context)
                )
            }
        if method == "POST" and path == "governance/drafts/submit":
            require(self.governance_store is not None,
                    "Workflow governance service is unavailable")
            context = self.store.validate_csrf(access_token, csrf_token)
            fields(data, {"draft_id", "expected_revision"})
            draft = self.governance_store.submit_draft(
                self._governance_actor(context), **data
            )
            return {"draft": draft.to_public_dict()}
        if method == "POST" and path == "governance/drafts/review":
            require(self.governance_store is not None,
                    "Workflow governance service is unavailable")
            require(self.workflow_store is not None, "Workflow service is unavailable")
            context = self.store.validate_csrf(access_token, csrf_token)
            fields(data, {"draft_id", "expected_revision", "decision"}, {"note"})
            governance_actor = self._governance_actor(context)

            def instantiate(approved):
                task = self.workflow_store.start_workflow(
                    WorkflowActor(
                        context.organization_id, context.principal_id,
                        context.membership_id, True,
                    ),
                    title=approved.title,
                    objective=approved.objective,
                    tasks=list(approved.nodes) if approved.nodes else None,
                    first_task_title=approved.first_task_title,
                    expected_result=approved.expected_result,
                    assignee_membership_id=approved.first_assignee_membership_id,
                    source_draft_id=approved.draft_id,
                    parent_workflow_id=approved.parent_workflow_id,
                    unit_id=approved.unit_id,
                )
                return task.workflow_id

            draft = self.governance_store.review_draft(
                governance_actor, draft_id=data["draft_id"],
                expected_revision=data["expected_revision"],
                decision=data["decision"], note=data.get("note"),
                instantiate=instantiate if data["decision"] == "approve" else None,
            )
            return {"draft": draft.to_public_dict()}
        if method == "GET" and path == "account":
            return {"account": self.store.account_summary(access_token)}
        if method == "POST" and path == "account/password":
            self.store.validate_csrf(access_token, csrf_token)
            fields(data, {"current_password", "new_password"})
            self.store.change_password(
                access_token,
                current_password=data["current_password"],
                new_password=data["new_password"],
            )
            return {"password_changed": True, "reauthentication_required": True}
        if method == "GET" and path == "account/sessions":
            return {"sessions": self.store.list_sessions(access_token)}
        if method == "POST" and path == "account/sessions/revoke":
            self.store.validate_csrf(access_token, csrf_token)
            fields(data, {"session_id"})
            current = self.store.revoke_session(access_token, data["session_id"])
            return {"revoked": True, "current_session_revoked": current}
        if method == "GET" and path == "admin/members":
            return {"members": self.store.list_members(access_token)}
        if method == "GET" and path == "admin/invitations":
            return {"invitations": self.store.list_invitations(access_token)}
        if method == "POST" and path == "activate":
            fields(data, {"activation_token", "password"})
            member = self.store.accept_invitation(
                data["activation_token"], password=data["password"]
            )
            return {"activated": True, "account": {
                "organization_id": member.organization_id,
                "login_name": member.login_name,
                "display_name": member.display_name,
            }}
        if method == "POST" and path == "admin/invitations":
            self.store.validate_csrf(access_token, csrf_token)
            fields(data, {"login_name", "display_name", "account_type"})
            require(data["account_type"] in ("member", "administrator"),
                    "Invalid account type")
            roles = ((ROLE_IDENTITY_ADMINISTRATOR, ROLE_MEMBER)
                     if data["account_type"] == "administrator" else (ROLE_MEMBER,))
            invitation = self.store.create_invitation(
                access_token,
                login_name=data["login_name"],
                display_name=data["display_name"],
                roles=roles,
            )
            return {"invitation": {
                "invitation_id": invitation.invitation_id,
                "organization_id": invitation.organization_id,
                "login_name": invitation.login_name,
                "display_name": invitation.display_name,
                "roles": list(invitation.roles),
                "activation_token": invitation.activation_token,
                "expires_at": invitation.expires_at,
            }}
        if method == "POST" and path == "admin/invitations/revoke":
            self.store.validate_csrf(access_token, csrf_token)
            fields(data, {"invitation_id"})
            self.store.revoke_invitation(access_token, data["invitation_id"])
            return {"revoked": True}
        if method == "POST" and path == "admin/invitations/reissue":
            self.store.validate_csrf(access_token, csrf_token)
            fields(data, {"invitation_id"})
            invitation = self.store.reissue_invitation(
                access_token, data["invitation_id"]
            )
            return {"invitation": {
                "invitation_id": invitation.invitation_id,
                "organization_id": invitation.organization_id,
                "login_name": invitation.login_name,
                "display_name": invitation.display_name,
                "roles": list(invitation.roles),
                "activation_token": invitation.activation_token,
                "expires_at": invitation.expires_at,
            }}
        if method == "POST" and path == "admin/members":
            self.store.validate_csrf(access_token, csrf_token)
            fields(data, {"login_name", "display_name", "password", "account_type"})
            require(data["account_type"] in ("member", "administrator"),
                    "Invalid account type")
            roles = ((ROLE_IDENTITY_ADMINISTRATOR, ROLE_MEMBER)
                     if data["account_type"] == "administrator" else (ROLE_MEMBER,))
            member = self.store.create_member(
                access_token,
                login_name=data["login_name"],
                display_name=data["display_name"],
                password=data["password"],
                roles=roles,
            )
            return {"member": {
                "principal_id": member.principal_id,
                "membership_id": member.membership_id,
                "organization_id": member.organization_id,
                "login_name": member.login_name,
                "display_name": member.display_name,
                "roles": list(member.roles),
            }}
        if method == "POST" and path == "admin/membership-state":
            self.store.validate_csrf(access_token, csrf_token)
            fields(data, {"membership_id", "state"})
            self.store.set_membership_state(access_token, data["membership_id"], data["state"])
            return {"updated": True}
        if method == "GET" and path == "federation":
            require(self.federation is not None and self.enterprise_builder is not None,
                    "Capability federation service is unavailable")
            context = self.store.authenticate(access_token)
            self._require_owner(context)
            return {
                "contracts": self.federation.list_contracts(),
                "enterprise_builder": self.enterprise_builder.snapshot(context.organization_id),
            }
        if method == "POST" and path == "federation/execute":
            require(self.coordinator is not None,
                    "Capability federation service is unavailable")
            context = self.store.validate_csrf(access_token, csrf_token)
            self._require_owner(context)
            fields(data, {"workflow_id", "stages"})
            execution = self.coordinator.start(
                organization_id=context.organization_id,
                workflow_id=data["workflow_id"],
                stages=data["stages"],
            )
            return {
                "execution": {
                    "execution_id": execution.execution_id,
                    "workflow_id": execution.workflow_id,
                    "state": execution.state,
                    "pause_reason": execution.pause_reason,
                    "missing_capability_id": execution.missing_capability_id,
                    "completed_steps": execution.completed_steps,
                    "outputs_by_step": execution.outputs_by_step,
                }
            }
        if method == "POST" and path == "experiences/sync-signals":
            require(self.experience_store is not None and self.governance_store is not None,
                    "Experience service is unavailable")
            context = self.store.validate_csrf(access_token, csrf_token)
            self._require_owner(context)
            fields(data, set())
            signals = self.governance_store.list_experience_signals(
                self._governance_actor(context)
            )
            return sync_draft_experience_signals(
                self.experience_store,
                organization_id=context.organization_id,
                signals=signals,
            )
        if method == "GET" and path.startswith("experiences/"):
            require(self.experience_store is not None, "Experience service is unavailable")
            context = self.store.authenticate(access_token)
            self._require_owner(context)
            domain = path[len("experiences/"):]
            return {
                "domain": domain,
                "experiences": self.experience_store.list_experiences(
                    context.organization_id, domain
                ),
            }
        if method == "POST" and path == "experiences/validate":
            require(self.experience_store is not None, "Experience service is unavailable")
            context = self.store.validate_csrf(access_token, csrf_token)
            self._require_owner(context)
            fields(data, {"domain", "experience_id", "passed"}, {"note"})
            record = self.experience_store.validate_candidate(
                context.organization_id, data["domain"], data["experience_id"],
                passed=data["passed"], note=data.get("note", ""),
            )
            return {"experience": record.to_public_dict()}
        if method == "POST" and path == "experiences/activate":
            require(self.experience_store is not None, "Experience service is unavailable")
            context = self.store.validate_csrf(access_token, csrf_token)
            self._require_owner(context)
            fields(data, {"domain", "experience_id"})
            record = self.experience_store.activate_experience(
                context.organization_id, data["domain"], data["experience_id"]
            )
            return {"experience": record.to_public_dict()}
        if method == "POST" and path == "experiences/quarantine":
            require(self.experience_store is not None, "Experience service is unavailable")
            context = self.store.validate_csrf(access_token, csrf_token)
            self._require_owner(context)
            fields(data, {"domain", "experience_id", "reason"})
            record = self.experience_store.quarantine_experience(
                context.organization_id, data["domain"], data["experience_id"],
                reason=data["reason"],
            )
            return {"experience": record.to_public_dict()}
        if method == "POST" and path == "experiences/export":
            require(self.experience_store is not None, "Experience service is unavailable")
            context = self.store.validate_csrf(access_token, csrf_token)
            self._require_owner(context)
            fields(data, {"domain", "name", "version", "publisher"})
            pkg = self.experience_store.export_package(
                context.organization_id, data["domain"],
                name=data["name"], version=data["version"], publisher=data["publisher"],
            )
            return {"package": pkg}
        if method == "POST" and path == "experiences/mount":
            require(self.experience_store is not None and self.federation is not None,
                    "Experience service is unavailable")
            context = self.store.validate_csrf(access_token, csrf_token)
            self._require_owner(context)
            fields(data, {"domain", "package"})
            report = self.experience_store.mount_package(
                context.organization_id, data["domain"], data["package"],
                registered_capabilities=self.federation.registered_capabilities(),
            )
            return {"mount_report": report}
        if method == "POST" and path == "runs/grants":
            require(self.grant_store is not None, "Execution grant service is unavailable")
            context = self.store.validate_csrf(access_token, csrf_token)
            self._require_owner(context)
            fields(data, {"workflow_id", "task_id", "subject_membership_id", "idempotency_key"},
                   {"allowed_artifact_ids", "allowed_network_hosts", "allowed_tools",
                    "allowed_secret_names", "max_side_effects", "max_duration_seconds",
                    "max_output_bytes", "valid_seconds"})
            grant = self.grant_store.issue_grant(
                organization_id=context.organization_id,
                workflow_id=data["workflow_id"],
                task_id=data["task_id"],
                issued_by_membership_id=context.membership_id,
                subject_membership_id=data["subject_membership_id"],
                idempotency_key=data["idempotency_key"],
                allowed_artifact_ids=tuple(data.get("allowed_artifact_ids", ())),
                allowed_network_hosts=tuple(data.get("allowed_network_hosts", ())),
                allowed_tools=tuple(data.get("allowed_tools", ())),
                allowed_secret_names=tuple(data.get("allowed_secret_names", ())),
                max_side_effects=data.get("max_side_effects", 1),
                max_duration_seconds=data.get("max_duration_seconds", 60),
                max_output_bytes=data.get("max_output_bytes", 65536),
                valid_seconds=data.get("valid_seconds", 300),
            )
            return {"grant": grant.to_public_dict()}
        if method == "POST" and path == "runs/grants/revoke":
            require(self.grant_store is not None, "Execution grant service is unavailable")
            context = self.store.validate_csrf(access_token, csrf_token)
            self._require_owner(context)
            fields(data, {"grant_id", "reason"})
            grant = self.grant_store.revoke_grant(
                context.organization_id, data["grant_id"], reason=data["reason"]
            )
            return {"grant": grant.to_public_dict()}
        if method == "POST" and path == "runs/execute":
            require(self.grant_store is not None, "Execution grant service is unavailable")
            context = self.store.validate_csrf(access_token, csrf_token)
            self._require_owner(context)
            fields(data, {"grant_id"},
                   {"adapter", "artifact_reads", "network_requests", "tool_calls",
                    "secret_requests", "side_effects", "output_files", "artifacts",
                    "simulated_duration_seconds", "simulated_receipt_lost"})
            adapter_key = data.get("adapter", "simulated")
            require(adapter_key in self.sandbox_adapters, "Unknown sandbox adapter")
            plan = SandboxExecutionPlan(
                artifact_reads=tuple(data.get("artifact_reads", ())),
                network_requests=tuple(data.get("network_requests", ())),
                tool_calls=tuple(data.get("tool_calls", ())),
                secret_requests=tuple(data.get("secret_requests", ())),
                side_effects=tuple(data.get("side_effects", ())),
                output_files=data.get("output_files"),
                simulated_duration_seconds=data.get("simulated_duration_seconds", 1),
                simulated_receipt_lost=bool(data.get("simulated_receipt_lost", False)),
            )
            receipt = self.grant_store.execute_grant(
                context.organization_id, data["grant_id"], plan,
                adapter=self.sandbox_adapters[adapter_key],
                artifacts=data.get("artifacts") or {},
            )
            return {"receipt": receipt.to_public_dict()}
        if method == "POST" and path == "runs/reconcile":
            require(self.grant_store is not None, "Execution grant service is unavailable")
            context = self.store.validate_csrf(access_token, csrf_token)
            self._require_owner(context)
            fields(data, {"grant_id", "external_committed", "note"})
            grant = self.grant_store.reconcile_grant(
                context.organization_id, data["grant_id"],
                external_committed=data["external_committed"], note=data["note"],
            )
            return {"grant": grant.to_public_dict()}
        if method == "GET" and path.startswith("runs/receipts/"):
            require(self.grant_store is not None, "Execution grant service is unavailable")
            context = self.store.authenticate(access_token)
            self._require_owner(context)
            grant_id = path[len("runs/receipts/"):]
            return self.grant_store.get_receipts_and_audit(context.organization_id, grant_id)
        if method == "POST" and path == "logout":
            self.store.validate_csrf(access_token, csrf_token)
            self.store.logout(access_token)
            return {"logged_out": True}
        raise DuomitError("NOT_FOUND", "Route is not available")


def _read_page() -> str:
    return (Path(__file__).with_name("web") / "access.html").read_text(encoding="utf-8")


def create_access_server(database: str | Path, *, host: str = "127.0.0.1", port: int = 8780,
                         public_origin: str | None = None, secure_cookie: bool = False):
    store = OrganizationAccessStore(database)
    workflow_store = WorkflowLifecycleStore(
        database,
        membership_resolver=store.is_active_membership,
        membership_projector=store.membership_reference,
    )
    governance_store = WorkflowGovernanceStore(
        database,
        membership_resolver=store.is_active_membership,
        membership_projector=store.membership_reference,
    )
    experience_store = ReferenceExperienceStore(database)
    grant_store = ExecutionGrantStore(
        database, membership_resolver=store.is_active_membership
    )
    federation = CapabilityFederation()
    for provider in (
        NeedDomain(experience_port=experience_store),
        WorkflowDomain(experience_port=experience_store),
        BuilderDomain(experience_port=experience_store),
        RunDomain(experience_port=experience_store),
    ):
        federation.register(provider)
    coordinator = CrossDomainCoordinator(
        federation, enterprise_experience=experience_store
    )
    application = AccessApplication(
        store, workflow_store, governance_store,
        experience_store=experience_store,
        federation=federation,
        coordinator=coordinator,
        grant_store=grant_store,
    )
    page = _read_page()

    class Handler(BaseHTTPRequestHandler):
        server_version = "duomiT-access"

        def log_message(self, *_):
            pass

        def _origin(self) -> str:
            return public_origin or f"http://{self.headers.get('Host', '')}"

        def _safe_request_source(self) -> bool:
            host_header = self.headers.get("Host", "")
            if public_origin:
                expected_host = urlsplit(public_origin).netloc
                if host_header != expected_host:
                    return False
            elif host_header not in {
                f"127.0.0.1:{self.server.server_port}", f"localhost:{self.server.server_port}"
            }:
                return False
            origin = self.headers.get("Origin")
            return origin is None or origin == self._origin()

        def _security_headers(self, *, nonce: str | None = None) -> None:
            policy = "default-src 'none'; base-uri 'none'; frame-ancestors 'none'; "
            if nonce:
                policy += f"script-src 'nonce-{nonce}'; style-src 'nonce-{nonce}'; "
            policy += "connect-src 'self'; img-src 'self'; form-action 'self'"
            self.send_header("Content-Security-Policy", policy)
            self.send_header("Referrer-Policy", "no-referrer")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Cache-Control", "no-store")

        def _json(self, status: int, body: dict, *, set_token: str | None = None,
                  set_csrf: str | None = None,
                  clear_cookie: bool = False) -> None:
            raw = json.dumps(body, ensure_ascii=False).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(raw)))
            if set_token is not None:
                attributes = "; Path=/; HttpOnly; SameSite=Strict; Max-Age=1800"
                if secure_cookie:
                    attributes += "; Secure"
                self.send_header("Set-Cookie", f"{_COOKIE_NAME}={set_token}{attributes}")
                csrf_attributes = "; Path=/; SameSite=Strict; Max-Age=1800"
                if secure_cookie:
                    csrf_attributes += "; Secure"
                self.send_header("Set-Cookie",
                                 f"{_CSRF_COOKIE_NAME}={set_csrf}{csrf_attributes}")
            elif clear_cookie:
                self.send_header("Set-Cookie",
                                 f"{_COOKIE_NAME}=; Path=/; HttpOnly; SameSite=Strict; Max-Age=0")
                self.send_header("Set-Cookie",
                                 f"{_CSRF_COOKIE_NAME}=; Path=/; SameSite=Strict; Max-Age=0")
            self._security_headers()
            self.end_headers()
            self.wfile.write(raw)

        def _access_token(self) -> str | None:
            parsed = cookies.SimpleCookie()
            try:
                parsed.load(self.headers.get("Cookie", ""))
            except cookies.CookieError:
                return None
            item = parsed.get(_COOKIE_NAME)
            return item.value if item is not None else None

        def _client_context(self) -> str:
            user_agent = self.headers.get("User-Agent", "")
            if "Mobile" in user_agent or "iPhone" in user_agent or "Android" in user_agent:
                return "移动端浏览器"
            if "Macintosh" in user_agent:
                return "Mac 浏览器"
            if "Windows" in user_agent:
                return "Windows 浏览器"
            if "Linux" in user_agent:
                return "Linux 浏览器"
            return "Web 浏览器"

        def _error(self, error: DuomitError, *, clear_cookie: bool = False) -> None:
            statuses = {
                "INVALID_CONTRACT": 400,
                "UNAUTHENTICATED": 401,
                "FORBIDDEN": 403,
                "NOT_FOUND": 404,
                "CONFLICT": 409,
                "BOOTSTRAP_CLOSED": 409,
                "INVITATION_INVALID": 400,
                "INVALID_ASSIGNMENT": 422,
                "INTEGRITY_ERROR": 422,
                "FORBIDDEN_CREDENTIAL_INJECTION": 403,
                "SANDBOX_POLICY_VIOLATION": 403,
                "GRANT_INVALID": 409,
                "REAUTHENTICATION_REQUIRED": 401,
                "DEPENDENCY_UNAVAILABLE": 503,
            }
            self._json(statuses.get(error.code, 400),
                       {"code": error.code, "message": error.message},
                       clear_cookie=clear_cookie)

        def do_GET(self):
            if not self._safe_request_source():
                self._json(403, {"code": "FORBIDDEN", "message": "Request source is not allowed"})
                return
            path = urlsplit(self.path).path
            if path == "/":
                nonce = secrets.token_urlsafe(18)
                raw = page.replace("__CSP_NONCE__", nonce).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(raw)))
                self._security_headers(nonce=nonce)
                self.end_headers()
                self.wfile.write(raw)
                return
            if not path.startswith("/api/"):
                self._json(404, {"code": "NOT_FOUND", "message": "Route is not available"})
                return
            try:
                result = application.dispatch(
                    "GET", path[5:], access_token=self._access_token(),
                    client_context=self._client_context(),
                )
                self._json(200, result)
            except DuomitError as error:
                self._error(error)

        def do_POST(self):
            if not self._safe_request_source():
                self._json(403, {"code": "FORBIDDEN", "message": "Request source is not allowed"})
                return
            path = urlsplit(self.path).path
            if not path.startswith("/api/"):
                self._json(404, {"code": "NOT_FOUND", "message": "Route is not available"})
                return
            try:
                require(self.headers.get("Content-Type", "").split(";", 1)[0] == "application/json",
                        "JSON request required")
                size = int(self.headers.get("Content-Length", "0"))
                require(0 < size <= 32768, "Request exceeds size limit")
                data = strict_json(self.rfile.read(size).decode("utf-8"))
                require(isinstance(data, dict), "Expected request object")
                result = application.dispatch(
                    "POST", path[5:], data,
                    access_token=self._access_token(),
                    csrf_token=self.headers.get("X-Duomit-CSRF"),
                    client_context=self._client_context(),
                )
                token = result.pop("access_token", None)
                self._json(200, result, set_token=token,
                           set_csrf=result.get("csrf_token") if token else None,
                           clear_cookie=(path in ("/api/logout", "/api/account/password")
                                         or result.get("current_session_revoked", False)))
            except DuomitError as error:
                self._error(
                    error,
                    clear_cookie=(path == "/api/session/renew"
                                  and error.code == "REAUTHENTICATION_REQUIRED"),
                )
            except (UnicodeError, ValueError):
                self._json(400, {"code": "INVALID_CONTRACT", "message": "Invalid request"})

    server = ThreadingHTTPServer((host, port), Handler)
    original_close = server.server_close

    def close():
        try:
            original_close()
        finally:
            for resource in (grant_store, experience_store, governance_store,
                             workflow_store, store):
                try:
                    resource.close()
                except Exception:
                    pass

    server.server_close = close
    return server


def main() -> None:
    parser = argparse.ArgumentParser(description="duomiT organization access test adapter")
    parser.add_argument("--database", default="build/access.sqlite3")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8780)
    parser.add_argument("--public-origin")
    parser.add_argument("--secure-cookie", action="store_true")
    parser.add_argument("--bootstrap-owner", action="store_true")
    parser.add_argument("--deployment-id", default="local-deployment")
    parser.add_argument("--organization-id", default="local-organization")
    parser.add_argument("--organization-name", default="duomiT Organization")
    parser.add_argument("--login-name")
    parser.add_argument("--display-name")
    args = parser.parse_args()
    database = Path(args.database)
    database.parent.mkdir(parents=True, exist_ok=True)
    if args.bootstrap_owner:
        password = os.environ.get("DUOMIT_BOOTSTRAP_PASSWORD")
        if not password or not args.login_name or not args.display_name:
            parser.error("bootstrap requires DUOMIT_BOOTSTRAP_PASSWORD, --login-name and --display-name")
        store = OrganizationAccessStore(database)
        try:
            owner = store.bootstrap_owner(
                deployment_id=args.deployment_id,
                organization_id=args.organization_id,
                organization_name=args.organization_name,
                login_name=args.login_name,
                display_name=args.display_name,
                password=password,
            )
            print(json.dumps({"organization_id": owner.organization_id,
                              "membership_id": owner.membership_id}, ensure_ascii=False))
        finally:
            store.close()
        return
    server = create_access_server(
        database, host=args.host, port=args.port,
        public_origin=args.public_origin, secure_cookie=args.secure_cookie,
    )
    print(f"duomiT access module: http://{args.host}:{server.server_port}", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()


if __name__ == "__main__":
    main()
