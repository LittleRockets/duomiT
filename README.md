<div align="center">

<img src="./duomit-svg.svg" alt="duomiT" width="100%" />

# duomiT

### A local-first Builder for verifiable organizational work.

<p>
  <a href="./LICENSE"><img src="https://img.shields.io/badge/license-Apache--2.0-087E79.svg" alt="Apache-2.0 license" /></a>
  <a href="#requirements"><img src="https://img.shields.io/badge/python-3.14%2B-3776AB.svg?logo=python&logoColor=white" alt="Python 3.14+" /></a>
  <a href="./docs/DEVELOPMENT_STRATEGY.zh-CN.md#技术栈决策基线"><img src="https://img.shields.io/badge/target-controlled%20polyglot-6D5BD0.svg" alt="Controlled polyglot target" /></a>
  <a href="#project-status"><img src="https://img.shields.io/badge/status-early%20development-D99A2B.svg" alt="Early development" /></a>
</p>

<p><a href="./README.md"><strong>English</strong></a> · <a href="./README.zh-CN.md">简体中文</a></p>
<p><a href="./docs/CORE_FRAMEWORK.zh-CN.md"><strong>Architecture Charter 中文</strong></a> · <a href="./docs/DEVELOPMENT_STRATEGY.zh-CN.md"><strong>Development Plan 中文</strong></a></p>
<p><a href="#quickstart">Quickstart</a> · <a href="#principles">Principles</a> · <a href="#capabilities">Capabilities</a> · <a href="#model-connectivity">Model Connectivity</a> · <a href="#project-status">Status</a></p>

</div>

---

**duomiT** is a local-first Builder for organizational work. It turns a member’s goal into inspectable, versioned planning objects while keeping identity, resource access, human approval, and future execution boundaries explicit.

The repository is currently a Python 3.14+ reference implementation, not an all-Python production commitment. The target is a controlled polyglot architecture: TypeScript/React/Vite for the web experience, Go for the control plane and deterministic authority services, Python 3.14+ for Need, Builder, and experience intelligence, and Rust for the sandbox execution agent. PostgreSQL, S3-compatible artifact storage, replaceable transports, and OCI sandboxes are introduced by stage; see the technology-stack baseline in the Chinese development plan.

LLMs are advisory API integrations—not authority holders. A model may return a candidate; duomiT validates the candidate, fixes the relevant versions, and never grants permissions or changes runtime state merely because a model suggested it.

## Quickstart

### Requirements

- Python 3.14 or later
- No runtime third-party dependency for the current reference implementation

These requirements run the current reference implementation only; they are not a single-language mandate for the future web, control plane, sandbox, or data platform.

```powershell
git clone https://github.com/LittleRockets/duomiT.git
cd duomiT
$env:PYTHONPATH = "src"
python -m duomit --model sequential
```

The command uses a deterministic offline reference model and does not require an API key.

### Organization access module

The current P2 increment provides one-time Owner bootstrap, time-limited invitation creation/revocation/reissue, employee-established and self-managed passwords, one login entry point, role-aware routing, short-lived Access Sessions with dual-token rotation and an absolute reauthentication deadline, a self-only session inventory, individual sign-out of other devices, all-device session revocation after password changes, logout, membership suspension, and append-only identity audit evidence. Administrators and ordinary users share the same entry point and account-security page; authority comes from the active Organization Membership and Role Bindings—not from separate account systems.

```powershell
$env:PYTHONPATH = "src"
$env:DUOMIT_BOOTSTRAP_PASSWORD = "replace-with-an-initial-password-of-at-least-12-characters"
python -m duomit.access_server --database build/access.sqlite3 --bootstrap-owner `
  --deployment-id company-deployment --organization-id company-organization `
  --organization-name "Example Organization" --login-name owner@example.com --display-name "Organization Owner"

Remove-Item Env:DUOMIT_BOOTSTRAP_PASSWORD
python -m duomit.access_server --database build/access.sqlite3 --port 8780
```

Open `http://127.0.0.1:8780/`. This is the local visual-validation adapter. An enterprise deployment must place it behind a correctly configured TLS gateway and enable `--secure-cookie` with the correct `--public-origin`.

## Principles

| Principle | What it means |
| --- | --- |
| **Local-first organization boundary** | Projects, tasks, sessions, artifacts, and configuration remain organization-scoped. An ID is never treated as authorization. |
| **Version before action** | Task revisions, flow drafts, descriptors, grants, context, and proposals are pinned or revisioned before downstream use. |
| **Human-verifiable planning** | Need, Workflow, Build, and Run are distinct planning domains. A process sketch is not an executable run. |
| **Least-privilege materials** | Artifact versions cross boundaries only through exact grants and validated ContextPackages. Revocation is rechecked on use. |
| **Pluggable, not ungoverned** | Public contracts describe compatible nodes and adapters; untrusted extensions do not become executable workflow nodes. |

## Capabilities

| Area | Available reference capability |
| --- | --- |
| **Foundation** | Versioned organization context, immutable references, redacted events, schema compatibility checks, and persisted configuration snapshots. |
| **Organization identity** | One-time Owner bootstrap, time-limited one-use invitation creation/revocation/reissue, employee-established and self-managed passwords, unified administrator/member login, Membership and Role Binding authorization, short-lived Access Sessions with dual-token rotation and an absolute reauthentication deadline, a self-only session inventory with individual device sign-out, all-device revocation after password changes, immediate logout/revocation enforcement, login throttling, and append-only identity audit evidence. |
| **Workflow tasks and workbench** | Tasks are created only inside a Workflow and assignees are validated through the public active-Membership capability port. Administrators start Workflows, verify or return submitted results, and reassign declined or orphaned work from a dedicated Workflow page, while members accept, decline with a reason, and submit results from their scoped workbench. Every command is revision-checked, CSRF-protected, and appended as stream-ordered Workflow evidence; a result is never completed by its own author. |
| **Local workspace** | Organization-scoped local Project and Task entry path. |
| **Task planning input** | Immutable TaskRevision, deliverable and blocking-acceptance gates, and optimistic concurrency checks. |
| **Materials** | Immutable artifacts, exact-version ResourceGrant, revocation revalidation, and ContextPackage references. |
| **Flow intent** | Controlled FlowDraft templates, independent semantic/layout revisions, directed acyclic edges, and pinned ProcessIntent mapping. |
| **Node catalog and proposal review** | Immutable NodeDescriptor versions, Desktop creation of review-only Proposals from validated FlowDraft inputs, and append-only accept/reject decisions with rationale and optimistic concurrency. |
| **Need, Workflow, Build, and Run** | Validated domain handoffs derive replayable process, delivery, readiness, and observability specifications; cross-task mixing is rejected and no executable work is created. |
| **Builder LLM boundary** | Provider API output is decoded only as a strict Need candidate and revalidated against TaskRevision; it cannot carry authority, tools, or state changes. |
| **Native Desktop shell** | A native, accessible local Project/Task workspace with controlled FlowDraft controls, manual Need review, a validated Need → Workflow → Build → Run skeleton, and a read-only per-domain readiness projection. It never executes work, calls models, or grants access. |

## Model Connectivity

Real LLMs are connected **only through APIs**; local model weights are not loaded. Planning and assistant roles are configured separately, so one role never silently falls back to the other.

| Service | Protocol | Default environment variable |
| --- | --- | --- |
| OpenAI / GPT | Responses | `OPENAI_API_KEY` |
| Google Gemini | generateContent | `GEMINI_API_KEY` |
| DeepSeek | Chat Completions | `DEEPSEEK_API_KEY` |
| xAI / Grok | Responses | `XAI_API_KEY` |

```powershell
# A planning model returns a schema-validated candidate.
python -m duomit --provider openai --model-id "<model-id>" --goal "Plan a data report"

# An assistant is a separate, text-only advisory role.
python -m duomit --assistant-provider gemini --assistant-model-id "<model-id>" --ask "Review the acceptance criteria"
```

`--api-key-env` and `--assistant-api-key-env` receive an environment-variable **name**, never a secret value.

## Native Desktop

The current reference shell is a native desktop process, not an HTTP service. It presents persisted Project/Task state without claiming that a draft is a running workflow.

## Project status

duomiT is in early development. The repository contains public contracts and deterministic reference adapters; it is **not** a production execution system.

- Existing reference paths do not yet compose a full production execution chain.
- OS-level isolation, distributed node authentication, collaborative sharing, arbitrary-code execution, high availability, and production identity-provider integration are not delivered.
- A FlowDraft, ProcessIntent, or review Proposal does not create WorkUnits, StepRuns, external operations, or model authority.

## Contributing

Issues and pull requests are welcome for public contracts, adapters, fixtures, and verification cases. Do not submit credentials, private organizational data, or proprietary strategy implementations.

## License

duomiT is released under the [Apache License 2.0](./LICENSE).

<p align="center"><img src="./duomit-icon-svg.svg" alt="duomiT icon" width="40" /><br /><sub>duomiT · From goals to verifiable work</sub></p>
