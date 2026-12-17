"""create_scoring_tables

Revision ID: 0001
Revises:
Create Date: 2026-12-17 23:02:30.113852

"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

# revision identifiers, used by Alembic.
revision: str = "0001"
down_revision: str | Sequence[str] | None = None
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Upgrade schema."""
    op.create_table(
        "models",
        sa.Column("id", sa.BIGINT(), sa.Identity(always=False), nullable=False, comment="Model ID."),
        sa.Column("created_at", postgresql.TIMESTAMP(timezone=True), server_default=sa.func.now(), nullable=False, comment="Model registration time."),
        sa.Column("name", sa.TEXT(), nullable=False, comment="Model name."),
        sa.Column("family", sa.TEXT(), nullable=False, comment="Model family."),
        sa.PrimaryKeyConstraint("id"),
        comment="Registered risk models.",
    )
    op.create_table(
        "regions",
        sa.Column("id", sa.BIGINT(), sa.Identity(always=False), nullable=False, comment="Region ID."),
        sa.Column("name", sa.TEXT(), nullable=False, comment="Reference dataset region name."),
        sa.Column("ine_community_code", sa.CHAR(length=2), nullable=False, comment="INE CODAUTO community code."),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("ine_community_code"),
        sa.UniqueConstraint("name"),
        comment="Spanish autonomous communities.",
    )
    op.create_table(
        "sectors",
        sa.Column("id", sa.BIGINT(), sa.Identity(always=False), nullable=False, comment="Sector ID."),
        sa.Column("name", sa.TEXT(), nullable=False, comment="Sector name."),
        sa.Column("nace_code", sa.VARCHAR(length=4), nullable=False, comment="NACE Rev. 2.1 code without punctuation."),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("nace_code"),
        sa.UniqueConstraint("name"),
        comment="NACE Rev. 2.1 economic activities.",
    )
    op.create_table(
        "companies",
        sa.Column("id", sa.BIGINT(), sa.Identity(always=False), nullable=False, comment="Company ID."),
        sa.Column("tax_id", sa.TEXT(), nullable=False, comment="Normalized Spanish NIF or CIF."),
        sa.Column("created_at", postgresql.TIMESTAMP(timezone=True), server_default=sa.func.now(), nullable=False, comment="Registration time."),
        sa.Column("modified_at", postgresql.TIMESTAMP(timezone=True), server_default=sa.func.now(), nullable=False, comment="Latest company update."),
        sa.Column("name", sa.TEXT(), nullable=False, comment="Company name."),
        sa.Column("incorporation_date", sa.DATE(), nullable=True, comment="Date of incorporation when known."),
        sa.Column("region_id", sa.BIGINT(), nullable=False, comment="Registered region."),
        sa.Column("sector_id", sa.BIGINT(), nullable=False, comment="Assigned sector."),
        sa.ForeignKeyConstraint(
            ["region_id"],
            ["regions.id"],
        ),
        sa.ForeignKeyConstraint(
            ["sector_id"],
            ["sectors.id"],
        ),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("tax_id"),
        comment="Current company identity and classification.",
    )
    op.create_table(
        "model_versions",
        sa.Column("id", sa.BIGINT(), sa.Identity(always=False), nullable=False, comment="Model version ID."),
        sa.Column("model_id", sa.BIGINT(), nullable=False, comment="Registered model."),
        sa.Column("version", sa.UUID(), server_default=sa.func.uuidv7(), nullable=False, comment="Public model version UUIDv7."),
        sa.Column("implementation", sa.TEXT(), nullable=False, comment="Fully qualified Python model class."),
        sa.Column("code_version", sa.TEXT(), nullable=False, comment="Git commit SHA of the implementation."),
        sa.Column("params", postgresql.JSONB(astext_type=sa.Text()), nullable=False, comment="Model parameters."),
        sa.Column("artifact_uri", sa.TEXT(), nullable=True, comment="Location of the optional external artifact."),
        sa.Column("artifact_hash", postgresql.BYTEA(), nullable=False, comment="SHA-256 of the artifact or canonical parameters."),
        sa.Column("artifact_format", sa.TEXT(), nullable=False, comment="Artifact serialization format."),
        sa.Column("training_dataset_version", sa.TEXT(), nullable=False, comment="Dataset version recorded for this model."),
        sa.Column("created_at", postgresql.TIMESTAMP(timezone=True), server_default=sa.func.now(), nullable=False, comment="Version registration time."),
        sa.CheckConstraint("uuid_extract_version(version) IS NOT DISTINCT FROM 7", name="version_uuidv7"),
        sa.CheckConstraint("octet_length(artifact_hash) = 32", name="artifact_sha256"),
        sa.ForeignKeyConstraint(
            ["model_id"],
            ["models.id"],
        ),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("version"),
        comment="Append-only risk model versions.",
    )
    op.create_table(
        "company_details",
        sa.Column("id", sa.BIGINT(), sa.Identity(always=False), nullable=False, comment="Snapshot ID."),
        sa.Column("company_id", sa.BIGINT(), nullable=False, comment="Company described by this snapshot."),
        sa.Column("created_at", postgresql.TIMESTAMP(timezone=True), server_default=sa.func.now(), nullable=False, comment="Snapshot insertion time."),
        sa.Column("effective_at", postgresql.TIMESTAMP(timezone=True), nullable=False, comment="Time the reported figures apply to."),
        sa.Column("employees", sa.INTEGER(), nullable=False, comment="Positive employee count."),
        sa.Column("annual_revenue", sa.NUMERIC(precision=18, scale=2), nullable=False, comment="Reported annual revenue."),
        sa.Column("annual_ebitda", sa.NUMERIC(precision=18, scale=2), nullable=True, comment="Reported annual EBITDA when available."),
        sa.Column("currency", sa.CHAR(length=3), nullable=False, comment="ISO 4217 currency of financial figures."),
        sa.Column("source", sa.TEXT(), nullable=False, comment="Origin of this snapshot."),
        sa.CheckConstraint("currency ~ '^[A-Z]{3}$'", name="snapshot_currency"),
        sa.CheckConstraint("source IN ('seed_data', 'internal', 'application')", name="snapshot_source"),
        sa.CheckConstraint("employees > 0", name="positive_employees"),
        sa.ForeignKeyConstraint(
            ["company_id"],
            ["companies.id"],
        ),
        sa.PrimaryKeyConstraint("id"),
        comment="Append-only company financial snapshots.",
    )
    op.create_index("uq_seed_snapshot", "company_details", ["company_id", "effective_at"], unique=True, postgresql_where=sa.text("source = 'seed_data'"))
    op.create_table(
        "model_deployments",
        sa.Column("id", sa.BIGINT(), sa.Identity(always=False), nullable=False, comment="Deployment ID."),
        sa.Column("model_version_id", sa.BIGINT(), nullable=False, comment="Activated model version."),
        sa.Column("deployed_at", postgresql.TIMESTAMP(timezone=True), server_default=sa.func.now(), nullable=False, comment="Activation time."),
        sa.ForeignKeyConstraint(
            ["model_version_id"],
            ["model_versions.id"],
        ),
        sa.PrimaryKeyConstraint("id"),
        comment="Model activations ordered by deployment time and ID.",
    )
    op.create_table(
        "applications",
        sa.Column("id", sa.BIGINT(), sa.Identity(always=False), nullable=False, comment="Application ID."),
        sa.Column("uuid", sa.UUID(), server_default=sa.func.uuidv7(), nullable=False, comment="Public application UUIDv7."),
        sa.Column("external_application_id", sa.VARCHAR(), nullable=True, comment="Application ID in the source system."),
        sa.Column("company_details_id", sa.BIGINT(), nullable=False, comment="Financial snapshot used to score this request."),
        sa.Column("created_at", postgresql.TIMESTAMP(timezone=True), server_default=sa.func.now(), nullable=False, comment="Application receipt time."),
        sa.Column("idempotency_key", sa.UUID(), nullable=False, comment="Client UUIDv7 reused across retries."),
        sa.Column("request_hash", postgresql.BYTEA(), nullable=False, comment="SHA-256 of the request."),
        sa.Column("requested_amount", sa.NUMERIC(precision=18, scale=2), nullable=False, comment="Requested working capital."),
        sa.Column("currency", sa.CHAR(length=3), nullable=False, comment="ISO 4217 currency of the request."),
        sa.Column("fast_review_required", sa.BOOLEAN(), server_default=sa.false(), nullable=False, comment="Client requested a fast review."),
        sa.Column("referred_by_partner_channel", sa.BOOLEAN(), server_default=sa.false(), nullable=False, comment="Application came through a partner."),
        sa.Column("source_system", sa.TEXT(), nullable=False, comment="Originating system for request identity."),
        sa.CheckConstraint("currency ~ '^[A-Z]{3}$'", name="application_currency"),
        sa.CheckConstraint("octet_length(request_hash) = 32", name="request_sha256"),
        sa.CheckConstraint("requested_amount > 0 AND requested_amount != CAST('NaN' AS NUMERIC)", name="positive_request"),
        sa.CheckConstraint("uuid_extract_version(uuid) IS NOT DISTINCT FROM 7", name="application_uuidv7"),
        sa.CheckConstraint("uuid_extract_version(idempotency_key) IS NOT DISTINCT FROM 7", name="client_uuidv7"),
        sa.ForeignKeyConstraint(
            ["company_details_id"],
            ["company_details.id"],
        ),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("source_system", "external_application_id"),
        sa.UniqueConstraint("source_system", "idempotency_key"),
        sa.UniqueConstraint("uuid"),
        comment="Append-only working capital requests.",
    )
    op.create_table(
        "scoring_results",
        sa.Column("id", sa.BIGINT(), sa.Identity(always=False), nullable=False, comment="Scoring attempt ID."),
        sa.Column("uuid", sa.UUID(), server_default=sa.func.uuidv7(), nullable=False, comment="Public result UUIDv7."),
        sa.Column("created_at", postgresql.TIMESTAMP(timezone=True), server_default=sa.func.now(), nullable=False, comment="Time the result was recorded."),
        sa.Column("application_id", sa.BIGINT(), nullable=False, comment="Application being scored."),
        sa.Column("model_deployment_id", sa.BIGINT(), nullable=False, comment="Deployment used for this attempt."),
        sa.Column("execution_mode", sa.TEXT(), nullable=False, comment="Live, shadow or replay execution."),
        sa.Column("risk_score", sa.DOUBLE_PRECISION(), nullable=True, comment="Optional numeric risk estimate."),
        sa.Column("risk_label", sa.VARCHAR(), nullable=True, comment="Risk category on success."),
        sa.Column("status", sa.TEXT(), nullable=False, comment="Success or error."),
        sa.Column("error_code", sa.TEXT(), nullable=True, comment="Domain error code on failure."),
        sa.Column("error_message", sa.TEXT(), nullable=True, comment="Optional diagnostic on failure."),
        sa.Column("latency_ms", sa.INTEGER(), nullable=False, comment="Elapsed scoring time in milliseconds."),
        sa.CheckConstraint("uuid_extract_version(uuid) IS NOT DISTINCT FROM 7", name="result_uuidv7"),
        sa.CheckConstraint("abs(risk_score) < CAST('Infinity' AS DOUBLE PRECISION)", name="finite_score"),
        sa.CheckConstraint("execution_mode IN ('live', 'shadow', 'replay')", name="scoring_mode"),
        sa.CheckConstraint("risk_label IN ('low_risk', 'high_risk')", name="risk_label_values"),
        sa.CheckConstraint(
            "status = 'success' AND risk_label IS NOT NULL AND error_code IS NULL AND error_message IS NULL OR status = 'error' AND risk_label IS NULL AND risk_score IS NULL AND error_code IS NOT NULL",
            name="scoring_outcome",
        ),
        sa.CheckConstraint("latency_ms >= 0", name="nonnegative_latency"),
        sa.ForeignKeyConstraint(
            ["application_id"],
            ["applications.id"],
        ),
        sa.ForeignKeyConstraint(
            ["model_deployment_id"],
            ["model_deployments.id"],
        ),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("uuid"),
        comment="Append-only scoring attempts and their outcomes.",
    )
    op.create_index(
        "uq_live_success", "scoring_results", ["application_id"], unique=True, postgresql_where=sa.text("execution_mode = 'live' AND status = 'success'")
    )


def downgrade() -> None:
    """Downgrade schema."""
    op.drop_index("uq_live_success", table_name="scoring_results", postgresql_where=sa.text("execution_mode = 'live' AND status = 'success'"))
    op.drop_table("scoring_results")
    op.drop_table("applications")
    op.drop_table("model_deployments")
    op.drop_index("uq_seed_snapshot", table_name="company_details", postgresql_where=sa.text("source = 'seed_data'"))
    op.drop_table("company_details")
    op.drop_table("model_versions")
    op.drop_table("companies")
    op.drop_table("sectors")
    op.drop_table("regions")
    op.drop_table("models")
