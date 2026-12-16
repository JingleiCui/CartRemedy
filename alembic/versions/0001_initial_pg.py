"""Initial formal PostgreSQL + pgvector schema for CartRemedy (T25-A / T21 / T23 / T25-B / T27)."""

from alembic import op

revision = "0001_initial_pg"
down_revision = None
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("CREATE EXTENSION IF NOT EXISTS vector")
    op.execute("""
    CREATE TABLE IF NOT EXISTS sessions (
        id TEXT PRIMARY KEY,
        actor_id TEXT NOT NULL,
        role TEXT NOT NULL,
        tenant_id TEXT NOT NULL,
        profile TEXT NOT NULL,
        backend TEXT NOT NULL DEFAULT 'retail',
        state_version BIGINT NOT NULL DEFAULT 0,
        created_at TEXT NOT NULL
    );
    CREATE TABLE IF NOT EXISTS tasks (
        seq BIGSERIAL,
        id TEXT PRIMARY KEY,
        session_id TEXT NOT NULL REFERENCES sessions(id),
        revision BIGINT NOT NULL,
        status TEXT NOT NULL,
        state TEXT NOT NULL
    );
    CREATE INDEX IF NOT EXISTS idx_tasks_session_seq ON tasks(session_id, seq DESC);
    CREATE TABLE IF NOT EXISTS events (
        id TEXT PRIMARY KEY,
        session_id TEXT NOT NULL REFERENCES sessions(id),
        task_id TEXT NOT NULL REFERENCES tasks(id),
        seq BIGINT NOT NULL,
        type TEXT NOT NULL,
        timestamp TEXT NOT NULL,
        payload TEXT NOT NULL,
        trace_id TEXT NOT NULL,
        UNIQUE (session_id, seq)
    );
    CREATE INDEX IF NOT EXISTS idx_events_task ON events(task_id, seq);
    CREATE TABLE IF NOT EXISTS checkpoints (
        task_id TEXT PRIMARY KEY REFERENCES tasks(id),
        revision BIGINT NOT NULL,
        state TEXT NOT NULL
    );
    CREATE TABLE IF NOT EXISTS proposals (
        id TEXT PRIMARY KEY,
        task_id TEXT NOT NULL REFERENCES tasks(id),
        idempotency_key TEXT NOT NULL UNIQUE,
        digest TEXT NOT NULL,
        body TEXT NOT NULL
    );
    CREATE TABLE IF NOT EXISTS approvals (
        proposal_id TEXT PRIMARY KEY REFERENCES proposals(id),
        decision TEXT NOT NULL CHECK (decision IN ('approved', 'rejected')),
        decided_at TEXT NOT NULL
    );
    CREATE TABLE IF NOT EXISTS receipts (
        id TEXT PRIMARY KEY,
        proposal_id TEXT NOT NULL UNIQUE REFERENCES proposals(id),
        idempotency_key TEXT NOT NULL UNIQUE,
        result TEXT NOT NULL
    );
    CREATE TABLE IF NOT EXISTS memories (
        tenant_id TEXT NOT NULL,
        role TEXT NOT NULL,
        owner TEXT NOT NULL,
        key TEXT NOT NULL,
        value TEXT NOT NULL,
        expires_at TEXT,
        revision INTEGER NOT NULL,
        PRIMARY KEY (tenant_id, role, owner, key)
    );
    CREATE TABLE IF NOT EXISTS retail_state (
        kind TEXT NOT NULL,
        id TEXT NOT NULL,
        owner TEXT NOT NULL,
        revision INTEGER NOT NULL,
        body TEXT NOT NULL,
        PRIMARY KEY (kind, id)
    );
    CREATE TABLE IF NOT EXISTS cart_lines (
        owner TEXT NOT NULL,
        product_id TEXT NOT NULL,
        quantity INTEGER NOT NULL CHECK (quantity BETWEEN 1 AND 100),
        PRIMARY KEY (owner, product_id)
    );
    CREATE TABLE IF NOT EXISTS cart_versions (
        owner TEXT PRIMARY KEY,
        revision INTEGER NOT NULL
    );
    CREATE TABLE IF NOT EXISTS business_events (
        seq BIGSERIAL PRIMARY KEY,
        id TEXT NOT NULL UNIQUE,
        kind TEXT NOT NULL,
        product_id TEXT NOT NULL,
        payload TEXT NOT NULL,
        created_at TEXT NOT NULL
    );
    CREATE TABLE IF NOT EXISTS subscriptions (
        id TEXT PRIMARY KEY,
        owner TEXT NOT NULL,
        product_id TEXT NOT NULL,
        condition TEXT NOT NULL,
        max_cents INTEGER,
        last_seq BIGINT NOT NULL,
        active INTEGER NOT NULL,
        last_match INTEGER NOT NULL
    );
    CREATE TABLE IF NOT EXISTS notifications (
        id TEXT PRIMARY KEY,
        subscription_id TEXT NOT NULL REFERENCES subscriptions(id),
        business_event_id TEXT NOT NULL REFERENCES business_events(id),
        owner TEXT NOT NULL,
        product_id TEXT NOT NULL,
        payload TEXT NOT NULL,
        UNIQUE (subscription_id, business_event_id)
    );
    CREATE TABLE IF NOT EXISTS kb_documents (
        tenant_id TEXT NOT NULL,
        doc_id TEXT NOT NULL,
        version INTEGER NOT NULL,
        owner TEXT,
        roles_json TEXT NOT NULL,
        source TEXT NOT NULL,
        format TEXT NOT NULL,
        sha256 TEXT NOT NULL,
        status TEXT NOT NULL CHECK (status IN ('building', 'active', 'superseded', 'deleted')),
        degraded_reason TEXT,
        created_at TEXT NOT NULL,
        PRIMARY KEY (tenant_id, doc_id, version)
    );
    CREATE TABLE IF NOT EXISTS kb_chunks (
        chunk_id TEXT PRIMARY KEY,
        tenant_id TEXT NOT NULL,
        doc_id TEXT NOT NULL,
        version INTEGER NOT NULL,
        ordinal INTEGER NOT NULL,
        text TEXT NOT NULL,
        metadata_json TEXT NOT NULL,
        digest TEXT NOT NULL,
        vector_json TEXT NOT NULL,
        embedding vector(1024),
        FOREIGN KEY (tenant_id, doc_id, version) REFERENCES kb_documents(tenant_id, doc_id, version)
    );
    CREATE INDEX IF NOT EXISTS idx_kb_chunks_doc ON kb_chunks(tenant_id, doc_id, version);
    CREATE TABLE IF NOT EXISTS task_leases (
        task_id TEXT PRIMARY KEY REFERENCES tasks(id),
        lease_owner TEXT NOT NULL,
        lease_until TIMESTAMPTZ NOT NULL,
        fencing_epoch BIGINT NOT NULL DEFAULT 1,
        updated_at TIMESTAMPTZ NOT NULL
    );
    CREATE TABLE IF NOT EXISTS task_jobs (
        id TEXT PRIMARY KEY,
        task_id TEXT NOT NULL REFERENCES tasks(id),
        session_id TEXT NOT NULL REFERENCES sessions(id),
        priority INTEGER NOT NULL DEFAULT 0,
        available_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
        status TEXT NOT NULL CHECK (status IN ('ready', 'running', 'waiting_user', 'waiting_approval', 'effect_unknown', 'verifying', 'succeeded', 'partial', 'failed', 'cancelled')),
        lease_owner TEXT,
        lease_until TIMESTAMPTZ,
        fencing_epoch BIGINT NOT NULL DEFAULT 0,
        attempt_count INTEGER NOT NULL DEFAULT 0,
        max_attempts INTEGER NOT NULL DEFAULT 3,
        task_revision BIGINT NOT NULL DEFAULT 0,
        input_json TEXT NOT NULL DEFAULT '{}',
        dedup_key TEXT NOT NULL UNIQUE,
        created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
        updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
    );
    CREATE INDEX IF NOT EXISTS idx_task_jobs_claim ON task_jobs(status, available_at, priority DESC);
    CREATE TABLE IF NOT EXISTS outbox_events (
        seq BIGSERIAL PRIMARY KEY,
        id TEXT NOT NULL UNIQUE,
        topic TEXT NOT NULL,
        dedup_key TEXT NOT NULL UNIQUE,
        payload TEXT NOT NULL,
        consumed_at TIMESTAMPTZ,
        created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
    );
    CREATE TABLE IF NOT EXISTS skill_candidates (
        id TEXT PRIMARY KEY,
        tenant_id TEXT NOT NULL,
        role TEXT NOT NULL,
        name TEXT NOT NULL,
        version INTEGER NOT NULL,
        source_task_id TEXT NOT NULL,
        triggers_json TEXT NOT NULL,
        content TEXT NOT NULL,
        status TEXT NOT NULL CHECK (status IN ('draft', 'regressed', 'active', 'rejected', 'revoked')),
        regression_report_json TEXT,
        created_at TEXT NOT NULL,
        updated_at TEXT NOT NULL
    );
    """)


def downgrade() -> None:
    for table in (
        "skill_candidates", "outbox_events", "task_jobs", "task_leases",
        "kb_chunks", "kb_documents", "notifications", "subscriptions",
        "business_events", "cart_versions", "cart_lines", "retail_state",
        "memories", "receipts", "approvals", "proposals", "checkpoints",
        "events", "tasks", "sessions",
    ):
        op.execute(f"DROP TABLE IF EXISTS {table} CASCADE")
