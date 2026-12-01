-- ADR-0001 domain-isolated PostgreSQL schemas for single-organization deployment.
-- Each domain owns its own schema and migrations; cross-domain access uses public contracts only.

CREATE SCHEMA IF NOT EXISTS identity;
CREATE SCHEMA IF NOT EXISTS workflow;
CREATE SCHEMA IF NOT EXISTS governance;
CREATE SCHEMA IF NOT EXISTS experience;
CREATE SCHEMA IF NOT EXISTS sandbox;

CREATE TABLE IF NOT EXISTS identity.organizations (
    organization_id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    state TEXT NOT NULL,
    policy_revision INTEGER NOT NULL DEFAULT 1,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE TABLE IF NOT EXISTS workflow.instances (
    workflow_id TEXT PRIMARY KEY,
    organization_id TEXT NOT NULL,
    parent_workflow_id TEXT REFERENCES workflow.instances(workflow_id),
    unit_id TEXT,
    title TEXT NOT NULL,
    objective TEXT NOT NULL,
    state TEXT NOT NULL,
    revision INTEGER NOT NULL DEFAULT 1,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE TABLE IF NOT EXISTS workflow.events (
    event_id TEXT PRIMARY KEY,
    organization_id TEXT NOT NULL,
    workflow_id TEXT NOT NULL,
    task_id TEXT,
    sequence INTEGER NOT NULL,
    event_type TEXT NOT NULL,
    actor_membership_id TEXT NOT NULL,
    occurred_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    details_json JSONB NOT NULL,
    UNIQUE (workflow_id, sequence)
);

CREATE TABLE IF NOT EXISTS experience.records (
    experience_id TEXT PRIMARY KEY,
    organization_id TEXT NOT NULL,
    domain TEXT NOT NULL,
    capability_id TEXT NOT NULL,
    baseline_version TEXT NOT NULL,
    delta_json JSONB NOT NULL,
    state TEXT NOT NULL,
    evidence_refs JSONB NOT NULL,
    revision INTEGER NOT NULL DEFAULT 1,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE TABLE IF NOT EXISTS sandbox.execution_grants (
    grant_id TEXT PRIMARY KEY,
    organization_id TEXT NOT NULL,
    workflow_id TEXT NOT NULL,
    task_id TEXT NOT NULL,
    subject_membership_id TEXT NOT NULL,
    idempotency_key TEXT NOT NULL,
    policy_json JSONB NOT NULL,
    state TEXT NOT NULL,
    issued_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    expires_at TIMESTAMPTZ NOT NULL
);
