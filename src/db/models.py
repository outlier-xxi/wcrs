"""PostgreSQL schema for working capital risk scoring."""
# ruff: noqa: RUF100 -- keep the project-required E501 markers on columns.

from datetime import date, datetime
from decimal import Decimal
from uuid import UUID

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql as pg
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column


class Base(DeclarativeBase):
    """Shared metadata for Alembic and the application."""


class Region(Base):
    """Spanish autonomous community."""

    __tablename__ = "regions"
    __table_args__ = ({"comment": "Spanish autonomous communities."},)

    id                : Mapped[int] = mapped_column(pg.BIGINT, sa.Identity(), primary_key=True, comment="Region ID.")  # noqa: E501
    name              : Mapped[str] = mapped_column(pg.TEXT, unique=True, comment="Reference dataset region name.")  # noqa: E501
    ine_community_code: Mapped[str] = mapped_column(pg.CHAR(2), unique=True, comment="INE CODAUTO community code.")  # noqa: E501


class Sector(Base):
    """Canonical economic activity."""

    __tablename__ = "sectors"
    __table_args__ = ({"comment": "NACE Rev. 2.1 economic activities."},)

    id       : Mapped[int] = mapped_column(pg.BIGINT, sa.Identity(), primary_key=True, comment="Sector ID.")  # noqa: E501
    name     : Mapped[str] = mapped_column(pg.TEXT, unique=True, comment="Sector name.")  # noqa: E501
    nace_code: Mapped[str] = mapped_column(pg.VARCHAR(4), unique=True, comment="NACE Rev. 2.1 code without punctuation.")  # noqa: E501


class Company(Base):
    """Current company registry entry."""

    __tablename__ = "companies"

    id                : Mapped[int]         = mapped_column(pg.BIGINT, sa.Identity(), primary_key=True, comment="Company ID.")  # noqa: E501
    uuid              : Mapped[UUID]        = mapped_column(pg.UUID, unique=True, server_default=sa.func.uuidv7(), comment="Public company UUIDv7.")  # noqa: E501
    tax_id            : Mapped[str]         = mapped_column(pg.TEXT, unique=True, comment="Normalized Spanish NIF or CIF.")  # noqa: E501
    created_at        : Mapped[datetime]    = mapped_column(pg.TIMESTAMP(timezone=True), server_default=sa.func.now(), comment="Registration time.")  # noqa: E501
    modified_at       : Mapped[datetime]    = mapped_column(pg.TIMESTAMP(timezone=True), server_default=sa.func.now(), onupdate=sa.func.now(), comment="Latest company update.")  # noqa: E501
    name              : Mapped[str]         = mapped_column(pg.TEXT, comment="Company name.")  # noqa: E501
    incorporation_date: Mapped[date | None] = mapped_column(pg.DATE, comment="Date of incorporation when known.")  # noqa: E501
    region_id         : Mapped[int]         = mapped_column(pg.BIGINT, sa.ForeignKey("regions.id"), comment="Registered region.")  # noqa: E501
    sector_id         : Mapped[int]         = mapped_column(pg.BIGINT, sa.ForeignKey("sectors.id"), comment="Assigned sector.")  # noqa: E501

    __table_args__ = (
        sa.CheckConstraint(sa.func.uuid_extract_version(uuid).is_not_distinct_from(7), name="company_uuidv7"),
        {"comment": "Current company identity and classification."},
    )


class CompanyDetails(Base):
    """Financial snapshot used for scoring."""

    __tablename__ = "company_details"

    id            : Mapped[int]            = mapped_column(pg.BIGINT, sa.Identity(), primary_key=True, comment="Snapshot ID.")  # noqa: E501
    uuid          : Mapped[UUID]           = mapped_column(pg.UUID, unique=True, server_default=sa.func.uuidv7(), comment="Public snapshot UUIDv7.")  # noqa: E501
    company_id    : Mapped[int]            = mapped_column(pg.BIGINT, sa.ForeignKey("companies.id"), comment="Company described by this snapshot.")  # noqa: E501
    created_at    : Mapped[datetime]       = mapped_column(pg.TIMESTAMP(timezone=True), server_default=sa.func.now(), comment="Snapshot insertion time.")  # noqa: E501
    effective_at  : Mapped[datetime]       = mapped_column(pg.TIMESTAMP(timezone=True), comment="Time the reported figures apply to.")  # noqa: E501
    employees     : Mapped[int]            = mapped_column(pg.INTEGER, comment="Positive employee count.")  # noqa: E501
    annual_revenue: Mapped[Decimal]        = mapped_column(pg.NUMERIC(18, 2), comment="Reported annual revenue.")  # noqa: E501
    annual_ebitda : Mapped[Decimal | None] = mapped_column(pg.NUMERIC(18, 2), comment="Reported annual EBITDA when available.")  # noqa: E501
    currency      : Mapped[str]            = mapped_column(pg.CHAR(3), comment="ISO 4217 currency of financial figures.")  # noqa: E501
    source        : Mapped[str]            = mapped_column(pg.TEXT, comment="Origin of this snapshot.")  # noqa: E501

    __table_args__ = (
        sa.CheckConstraint(sa.func.uuid_extract_version(uuid).is_not_distinct_from(7), name="snapshot_uuidv7"),
        sa.CheckConstraint(employees > 0, name="positive_employees"),
        sa.CheckConstraint(source.in_(["seed_data", "internal", "application"]), name="snapshot_source"),
        sa.CheckConstraint(currency.regexp_match("^[A-Z]{3}$"), name="snapshot_currency"),
        sa.Index("uq_seed_snapshot", company_id, effective_at, unique=True, postgresql_where=source == "seed_data"),
        {"comment": "Append-only company financial snapshots."},
    )


class ScoringSubmission(Base):
    """Request to assess an upstream Application."""

    __tablename__ = "scoring_submissions"

    id                         : Mapped[int]      = mapped_column(pg.BIGINT, sa.Identity(), primary_key=True, comment="Scoring submission ID.")  # noqa: E501
    uuid                       : Mapped[UUID]     = mapped_column(pg.UUID, unique=True, server_default=sa.func.uuidv7(), comment="Public submission UUIDv7.")  # noqa: E501
    external_application_id    : Mapped[str]      = mapped_column(pg.VARCHAR, comment="Application ID in the source system.")  # noqa: E501
    company_details_id         : Mapped[int]      = mapped_column(pg.BIGINT, sa.ForeignKey("company_details.id"), comment="Financial snapshot used to score this request.")  # noqa: E501
    created_at                 : Mapped[datetime] = mapped_column(pg.TIMESTAMP(timezone=True), server_default=sa.func.now(), comment="Submission receipt time.")  # noqa: E501
    idempotency_key            : Mapped[UUID]     = mapped_column(pg.UUID, comment="Client UUIDv7 reused across retries.")  # noqa: E501
    request_hash               : Mapped[bytes]    = mapped_column(pg.BYTEA, comment="SHA-256 of the request.")  # noqa: E501
    requested_amount           : Mapped[Decimal]  = mapped_column(pg.NUMERIC(18, 2), comment="Requested working capital.")  # noqa: E501
    currency                   : Mapped[str]      = mapped_column(pg.CHAR(3), comment="ISO 4217 currency of the request.")  # noqa: E501
    fast_review_required       : Mapped[bool]     = mapped_column(pg.BOOLEAN, server_default=sa.false(), comment="Client requested a fast review.")  # noqa: E501
    referred_by_partner_channel: Mapped[bool]     = mapped_column(pg.BOOLEAN, server_default=sa.false(), comment="Application came through a partner.")  # noqa: E501
    source_system              : Mapped[str]      = mapped_column(pg.TEXT, comment="Originating system for request identity.")  # noqa: E501

    __table_args__ = (
        sa.CheckConstraint(sa.func.uuid_extract_version(uuid).is_not_distinct_from(7), name="application_uuidv7"),
        sa.Index("ix_scoring_submissions_source_application", source_system, external_application_id),
        sa.UniqueConstraint(source_system, idempotency_key),
        sa.CheckConstraint(sa.func.uuid_extract_version(idempotency_key).is_not_distinct_from(7), name="client_uuidv7"),
        sa.CheckConstraint(sa.func.octet_length(request_hash) == 32, name="request_sha256"),
        sa.CheckConstraint(sa.and_(requested_amount > 0, requested_amount != sa.cast("NaN", pg.NUMERIC)), name="positive_request"),
        sa.CheckConstraint(currency.regexp_match("^[A-Z]{3}$"), name="application_currency"),
        {"comment": "Append-only scoring submissions."},
    )


class Model(Base):
    """Risk model identity across versions."""

    __tablename__ = "models"

    id        : Mapped[int]      = mapped_column(pg.BIGINT, sa.Identity(), primary_key=True, comment="Model ID.")  # noqa: E501
    uuid      : Mapped[UUID]     = mapped_column(pg.UUID, unique=True, server_default=sa.func.uuidv7(), comment="Public model UUIDv7.")  # noqa: E501
    created_at: Mapped[datetime] = mapped_column(pg.TIMESTAMP(timezone=True), server_default=sa.func.now(), comment="Model registration time.")  # noqa: E501
    name      : Mapped[str]      = mapped_column(pg.TEXT, unique=True, comment="Model name.")  # noqa: E501
    family    : Mapped[str]      = mapped_column(pg.TEXT, comment="Model family.")  # noqa: E501

    __table_args__ = (
        sa.CheckConstraint(sa.func.uuid_extract_version(uuid).is_not_distinct_from(7), name="model_uuidv7"),
        {"comment": "Registered risk models."},
    )


class ModelVersion(Base):
    """Immutable version of a registered model."""

    __tablename__ = "model_versions"

    id                      : Mapped[int]        = mapped_column(pg.BIGINT, sa.Identity(), primary_key=True, comment="Model version ID.")  # noqa: E501
    model_id                : Mapped[int]        = mapped_column(pg.BIGINT, sa.ForeignKey("models.id"), comment="Registered model.")  # noqa: E501
    version                 : Mapped[UUID]       = mapped_column(pg.UUID, unique=True, server_default=sa.func.uuidv7(), comment="Public model version UUIDv7.")  # noqa: E501
    implementation          : Mapped[str]        = mapped_column(pg.TEXT, comment="Fully qualified Python model class.")  # noqa: E501
    code_version            : Mapped[str]        = mapped_column(pg.TEXT, comment="Git commit SHA of the implementation.")  # noqa: E501
    params                  : Mapped[dict]       = mapped_column(pg.JSONB, comment="Model parameters.")  # noqa: E501
    artifact_uri            : Mapped[str | None] = mapped_column(pg.TEXT, comment="Location of the optional external artifact.")  # noqa: E501
    artifact_hash           : Mapped[bytes]      = mapped_column(pg.BYTEA, comment="SHA-256 of the artifact or canonical parameters.")  # noqa: E501
    artifact_format         : Mapped[str]        = mapped_column(pg.TEXT, comment="Artifact serialization format.")  # noqa: E501
    training_dataset_version: Mapped[str]        = mapped_column(pg.TEXT, comment="Dataset version recorded for this model.")  # noqa: E501
    created_at              : Mapped[datetime]   = mapped_column(pg.TIMESTAMP(timezone=True), server_default=sa.func.now(), comment="Version registration time.")  # noqa: E501

    __table_args__ = (
        sa.CheckConstraint(sa.func.uuid_extract_version(version).is_not_distinct_from(7), name="version_uuidv7"),
        sa.CheckConstraint(sa.func.octet_length(artifact_hash) == 32, name="artifact_sha256"),
        {"comment": "Append-only risk model versions."},
    )


class ModelDeployment(Base):
    """Activation event, including rollbacks."""

    __tablename__ = "model_deployments"

    id              : Mapped[int]      = mapped_column(pg.BIGINT, sa.Identity(), primary_key=True, comment="Deployment ID.")  # noqa: E501
    uuid            : Mapped[UUID]     = mapped_column(pg.UUID, unique=True, server_default=sa.func.uuidv7(), comment="Public deployment UUIDv7.")  # noqa: E501
    model_version_id: Mapped[int]      = mapped_column(pg.BIGINT, sa.ForeignKey("model_versions.id"), comment="Activated model version.")  # noqa: E501
    deployed_at     : Mapped[datetime] = mapped_column(pg.TIMESTAMP(timezone=True), server_default=sa.func.now(), comment="Activation time.")  # noqa: E501

    __table_args__ = (
        sa.CheckConstraint(sa.func.uuid_extract_version(uuid).is_not_distinct_from(7), name="deployment_uuidv7"),
        {"comment": "Model activations ordered by deployment time and ID."},
    )


class ScoringResult(Base):
    """One scoring attempt for a submission."""

    __tablename__ = "scoring_results"

    id                   : Mapped[int]          = mapped_column(pg.BIGINT, sa.Identity(), primary_key=True, comment="Scoring attempt ID.")  # noqa: E501
    uuid                 : Mapped[UUID]         = mapped_column(pg.UUID, unique=True, server_default=sa.func.uuidv7(), comment="Public result UUIDv7.")  # noqa: E501
    created_at           : Mapped[datetime]     = mapped_column(pg.TIMESTAMP(timezone=True), server_default=sa.func.now(), comment="Time the result was recorded.")  # noqa: E501
    scoring_submission_id: Mapped[int]          = mapped_column(pg.BIGINT, sa.ForeignKey("scoring_submissions.id"), comment="Submission being scored.")  # noqa: E501
    model_deployment_id  : Mapped[int]          = mapped_column(pg.BIGINT, sa.ForeignKey("model_deployments.id"), comment="Deployment used for this attempt.")  # noqa: E501
    execution_mode       : Mapped[str]          = mapped_column(pg.TEXT, comment="Live, shadow or replay execution.")  # noqa: E501
    risk_score           : Mapped[float | None] = mapped_column(pg.DOUBLE_PRECISION, comment="Optional numeric risk estimate.")  # noqa: E501
    risk_label           : Mapped[str | None]   = mapped_column(pg.VARCHAR, comment="Risk category on success.")  # noqa: E501
    status               : Mapped[str]          = mapped_column(pg.TEXT, comment="Success or error.")  # noqa: E501
    error_code           : Mapped[str | None]   = mapped_column(pg.TEXT, comment="Domain error code on failure.")  # noqa: E501
    error_message        : Mapped[str | None]   = mapped_column(pg.TEXT, comment="Optional diagnostic on failure.")  # noqa: E501
    latency_ms           : Mapped[int]          = mapped_column(pg.INTEGER, comment="Elapsed scoring time in milliseconds.")  # noqa: E501

    __table_args__ = (
        sa.CheckConstraint(sa.func.uuid_extract_version(uuid).is_not_distinct_from(7), name="result_uuidv7"),
        sa.CheckConstraint(execution_mode.in_(["live", "shadow", "replay"]), name="scoring_mode"),
        sa.CheckConstraint(latency_ms >= 0, name="nonnegative_latency"),
        sa.CheckConstraint(sa.func.abs(risk_score) < sa.cast("Infinity", pg.DOUBLE_PRECISION), name="finite_score"),
        sa.CheckConstraint(risk_label.in_(["low_risk", "high_risk"]), name="risk_label_values"),
        sa.CheckConstraint(
            sa.or_(
                sa.and_(status == "success", risk_label.is_not(None), error_code.is_(None), error_message.is_(None)),
                sa.and_(status == "error", risk_label.is_(None), risk_score.is_(None), error_code.is_not(None)),
            ),
            name="scoring_outcome",
        ),
        sa.Index("uq_live_success", scoring_submission_id, unique=True, postgresql_where=sa.and_(execution_mode == "live", status == "success")),
        {"comment": "Append-only scoring attempts and their outcomes."},
    )
