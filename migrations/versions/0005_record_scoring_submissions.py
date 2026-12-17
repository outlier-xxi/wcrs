"""Allow reassessment while preserving scoring history."""

import sqlalchemy as sa
from alembic import op

revision = "0005"
down_revision = "0004"

APPLICATION_UNIQUE = "applications_source_system_external_application_id_key"
APPLICATION_LOOKUP = "ix_scoring_submissions_source_application"
APPLICATION_IDENTITY = ["source_system", "external_application_id"]
SUBMISSIONS = sa.table("scoring_submissions", sa.column("external_application_id"))
APPLICATIONS = sa.table(
    "applications",
    sa.column("source_system"),
    sa.column("external_application_id"),
)


def upgrade() -> None:
    """Rename scoring history and allow multiple submissions per Application.

    Raises:
        RuntimeError: An existing Application has no external ID.
    """
    # Rename first to block concurrent writes while checking existing rows.
    op.rename_table("applications", "scoring_submissions")
    missing_id = sa.select(1).where(SUBMISSIONS.c.external_application_id.is_(None))
    if op.get_bind().scalar(sa.select(missing_id.exists())):
        raise RuntimeError(
            "Cannot upgrade scoring history with missing external Application IDs. "
            "Update applications.external_application_id to supply genuine upstream IDs "
            "before retrying."
        )
    op.alter_column("scoring_submissions", "external_application_id", nullable=False)
    op.drop_constraint(APPLICATION_UNIQUE, "scoring_submissions", type_="unique")
    op.create_index(APPLICATION_LOOKUP, "scoring_submissions", APPLICATION_IDENTITY)
    op.create_table_comment("scoring_submissions", "Append-only scoring submissions.")
    op.alter_column("scoring_submissions", "id", comment="Scoring submission ID.")
    op.alter_column("scoring_submissions", "uuid", comment="Public submission UUIDv7.")
    op.alter_column(
        "scoring_submissions", "created_at", comment="Submission receipt time."
    )
    op.alter_column(
        "scoring_results",
        "application_id",
        new_column_name="scoring_submission_id",
        comment="Submission being scored.",
    )


def downgrade() -> None:
    """Restore the previous Application schema.

    Raises:
        RuntimeError: Multiple submissions share an external Application ID
            within one source system.
    """
    # Keep the table locked until the check and restored uniqueness are in place.
    op.rename_table("scoring_submissions", "applications")
    repeated_application = (
        sa.select(1)
        .select_from(APPLICATIONS)
        .group_by(APPLICATIONS.c.source_system, APPLICATIONS.c.external_application_id)
        .having(sa.func.count() > 1)
    )
    if op.get_bind().scalar(sa.select(repeated_application.exists())):
        raise RuntimeError(
            "Cannot downgrade scoring history with multiple submissions for the same "
            "upstream Application in one source system. Revision 0004 requires unique "
            "pairs of source_system and external_application_id."
        )
    op.create_unique_constraint(
        APPLICATION_UNIQUE, "applications", APPLICATION_IDENTITY
    )
    op.drop_index(APPLICATION_LOOKUP, table_name="applications")
    op.alter_column("applications", "external_application_id", nullable=True)
    op.create_table_comment("applications", "Append-only working capital requests.")
    op.alter_column("applications", "id", comment="Application ID.")
    op.alter_column("applications", "uuid", comment="Public application UUIDv7.")
    op.alter_column("applications", "created_at", comment="Application receipt time.")
    op.alter_column(
        "scoring_results",
        "scoring_submission_id",
        new_column_name="application_id",
        comment="Application being scored.",
    )
