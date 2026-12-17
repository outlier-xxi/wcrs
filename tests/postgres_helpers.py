"""Shared insert defaults for PostgreSQL scoring tests."""

from uuid import UUID

import sqlalchemy as sa

from src.db.models import ScoringSubmission


def submission_insert(
    *,
    company_details_id: int,
    source_system: str,
    external_application_id: str,
    idempotency_key: UUID,
) -> sa.Insert:
    """Build a valid submission insert with the given identity."""
    return sa.insert(ScoringSubmission).values(
        company_details_id=company_details_id,
        source_system=source_system,
        external_application_id=external_application_id,
        idempotency_key=idempotency_key,
        request_hash=bytes(32),
        requested_amount=100,
        currency="EUR",
    )
