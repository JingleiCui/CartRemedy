"""Owner-scoped Lab datasets, immutable results, and append-only review."""

from alembic import op

revision = "0002_lab_experiments"
down_revision = "0001_initial_pg"
branch_labels = None
depends_on = None


def upgrade():
    op.execute("""
    CREATE TABLE lab_dataset_versions (
        tenant_id TEXT NOT NULL, owner_id TEXT NOT NULL, dataset_id TEXT NOT NULL, version INT NOT NULL,
        split TEXT NOT NULL CHECK(split = 'dev'), status TEXT NOT NULL CHECK(status IN ('draft', 'frozen')),
        digest TEXT, created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(), reviewed_at TIMESTAMPTZ,
        PRIMARY KEY(tenant_id, owner_id, dataset_id, version)
    );
    CREATE TABLE lab_cases (
        tenant_id TEXT NOT NULL, owner_id TEXT NOT NULL, dataset_id TEXT NOT NULL, version INT NOT NULL,
        case_id TEXT NOT NULL, source_task TEXT NOT NULL, source_revision BIGINT NOT NULL, input_json TEXT NOT NULL,
        fixture_json TEXT NOT NULL, fixture_digest TEXT NOT NULL, oracle_json TEXT, oracle_digest TEXT, reviewer TEXT,
        PRIMARY KEY(tenant_id, owner_id, dataset_id, version, case_id),
        FOREIGN KEY(tenant_id, owner_id, dataset_id, version)
            REFERENCES lab_dataset_versions(tenant_id, owner_id, dataset_id, version)
    );
    CREATE TABLE lab_runs (
        id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, owner_id TEXT NOT NULL, dataset_id TEXT NOT NULL,
        version INT NOT NULL, dataset_digest TEXT NOT NULL, config_json TEXT NOT NULL, dedup_key TEXT NOT NULL,
        job_id TEXT NOT NULL, control_task TEXT NOT NULL, created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
        UNIQUE(tenant_id, owner_id, dedup_key),
        FOREIGN KEY(tenant_id, owner_id, dataset_id, version)
            REFERENCES lab_dataset_versions(tenant_id, owner_id, dataset_id, version)
    );
    CREATE TABLE lab_sample_results (
        run_id TEXT NOT NULL REFERENCES lab_runs(id), case_id TEXT NOT NULL, strategy TEXT NOT NULL,
        attempt INT NOT NULL, fixture_digest TEXT NOT NULL, result_json TEXT NOT NULL,
        created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
        PRIMARY KEY(run_id, case_id, strategy, attempt)
    );
    CREATE TABLE lab_annotations (
        id TEXT PRIMARY KEY, run_id TEXT NOT NULL REFERENCES lab_runs(id), reviewer TEXT NOT NULL,
        decision TEXT NOT NULL, reason TEXT NOT NULL, created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
    );
    """)


def downgrade():
    for table in ("lab_annotations", "lab_sample_results", "lab_runs", "lab_cases", "lab_dataset_versions"):
        op.execute(f"DROP TABLE {table}")
