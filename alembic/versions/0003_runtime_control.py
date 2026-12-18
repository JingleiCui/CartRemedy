"""Runtime control tables: turn_submissions, model_runtime_slots, provider_circuit_breakers, worker_health, diagnostics, governed skill_candidates."""

from alembic import op

revision = "0003_runtime_control"
down_revision = "0002_lab_experiments"
branch_labels = None
depends_on = None


def upgrade():
    op.execute("""
    CREATE TABLE turn_submissions (
        tenant_id TEXT NOT NULL,
        actor_id TEXT NOT NULL,
        session_id TEXT NOT NULL,
        idempotency_key TEXT NOT NULL,
        request_digest TEXT NOT NULL,
        task_id TEXT NOT NULL,
        created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
        PRIMARY KEY (tenant_id, actor_id, session_id, idempotency_key)
    );
    CREATE INDEX turn_submissions_task_idx ON turn_submissions(task_id);

    CREATE TABLE model_runtime_slots (
        server_key TEXT PRIMARY KEY,
        owner_request_id TEXT,
        slot_epoch BIGINT NOT NULL DEFAULT 0,
        boot_id TEXT NOT NULL DEFAULT 'default',
        lease_until TIMESTAMPTZ,
        state TEXT NOT NULL DEFAULT 'free' CHECK (state IN ('free', 'busy', 'quarantined')),
        last_reason TEXT,
        updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
    );

    CREATE TABLE provider_circuit_breakers (
        server_key TEXT PRIMARY KEY,
        state TEXT NOT NULL DEFAULT 'closed' CHECK (state IN ('closed', 'open', 'half_open')),
        failure_count INT NOT NULL DEFAULT 0,
        window_started_at TIMESTAMPTZ,
        open_until TIMESTAMPTZ,
        half_open_owner TEXT,
        last_error TEXT,
        updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
    );

    CREATE TABLE worker_health (
        worker_id TEXT PRIMARY KEY,
        pid INT NOT NULL,
        status TEXT NOT NULL DEFAULT 'running' CHECK (status IN ('running', 'draining', 'stopped')),
        last_heartbeat TIMESTAMPTZ NOT NULL DEFAULT NOW(),
        started_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
        metadata_json TEXT NOT NULL DEFAULT '{}'
    );

    CREATE TABLE diagnostics_reports (
        diagnostic_id TEXT PRIMARY KEY,
        tenant_id TEXT NOT NULL,
        owner_id TEXT NOT NULL,
        source_key TEXT NOT NULL,
        task_id TEXT,
        run_id TEXT,
        case_id TEXT,
        failure_kind TEXT NOT NULL,
        confidence TEXT NOT NULL CHECK (confidence IN ('confirmed', 'suspected', 'unknown')),
        report_json TEXT NOT NULL,
        created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
        UNIQUE (tenant_id, owner_id, source_key)
    );

    ALTER TABLE skill_candidates ADD COLUMN IF NOT EXISTS owner_id TEXT;
    ALTER TABLE skill_candidates ADD COLUMN IF NOT EXISTS domain TEXT;
    ALTER TABLE skill_candidates ADD COLUMN IF NOT EXISTS candidate_kind TEXT NOT NULL DEFAULT 'legacy_unreviewed';
    ALTER TABLE skill_candidates ADD COLUMN IF NOT EXISTS recipe_json TEXT;
    ALTER TABLE skill_candidates ADD COLUMN IF NOT EXISTS recipe_digest TEXT;
    ALTER TABLE skill_candidates ADD COLUMN IF NOT EXISTS source_diag_id TEXT;
    ALTER TABLE skill_candidates ADD COLUMN IF NOT EXISTS regression_run_id TEXT;
    ALTER TABLE skill_candidates ADD COLUMN IF NOT EXISTS regression_digest TEXT;
    ALTER TABLE skill_candidates ADD COLUMN IF NOT EXISTS audit_json TEXT NOT NULL DEFAULT '[]';
    UPDATE skill_candidates SET status = 'legacy_unreviewed' WHERE status = 'approved' AND recipe_digest IS NULL;
    """)


def downgrade():
    op.execute("""
    DROP TABLE IF EXISTS diagnostics_reports;
    DROP TABLE IF EXISTS worker_health;
    DROP TABLE IF EXISTS provider_circuit_breakers;
    DROP TABLE IF EXISTS model_runtime_slots;
    DROP TABLE IF EXISTS turn_submissions;
    """)
