"""Store school calendars and the year-group student ids used for membership.

Revision 0001 creates tables from the current models, so a brand new database
already has these columns, tables, and the raw-response index. This revision
adds them only when upgrading a database created before they existed.
"""

from alembic import op
from sqlalchemy import Column, JSON, text

from hub.models import SchoolCalendar, SchoolCalendarDay

revision = "0007_school_calendars"
down_revision = "0006_mediumtext_body"
branch_labels = None
depends_on = None


def _tables() -> set[str]:
    rows = op.get_bind().execute(
        text(
            """
            SELECT table_name
            FROM information_schema.tables
            WHERE table_schema = 'hub_core'
              AND table_name IN ('school_calendars', 'school_calendar_days')
            """
        )
    )
    return {row[0] for row in rows}


def _student_ids_column() -> bool:
    row = op.get_bind().execute(
        text(
            """
            SELECT column_name
            FROM information_schema.columns
            WHERE table_schema = 'hub_core'
              AND table_name = 'year_groups'
              AND column_name = 'student_ids'
            """
        )
    ).first()
    return row is not None


def _raw_index() -> bool:
    row = op.get_bind().execute(
        text(
            """
            SELECT index_name
            FROM information_schema.statistics
            WHERE table_schema = 'hub_raw'
              AND table_name = 'api_responses'
              AND index_name = 'ix_api_responses_endpoint_sha'
            """
        )
    ).first()
    return row is not None


def upgrade() -> None:
    bind = op.get_bind()
    if not _student_ids_column():
        op.add_column("year_groups", Column("student_ids", JSON(), nullable=True), schema="hub_core")
    present = _tables()
    if "school_calendars" not in present:
        SchoolCalendar.__table__.create(bind)
    if "school_calendar_days" not in present:
        SchoolCalendarDay.__table__.create(bind)
    if not _raw_index():
        bind.execute(
            text(
                "CREATE INDEX ix_api_responses_endpoint_sha ON hub_raw.api_responses (school_id, endpoint, sha256)"
            )
        )
    bind.execute(text("GRANT SELECT ON hub_core.school_calendars TO 'hub_api'@'%', 'hub_admin'@'%'"))
    bind.execute(text("GRANT SELECT ON hub_core.school_calendar_days TO 'hub_api'@'%', 'hub_admin'@'%'"))


def downgrade() -> None:
    bind = op.get_bind()
    if _raw_index():
        bind.execute(text("DROP INDEX ix_api_responses_endpoint_sha ON hub_raw.api_responses"))
    present = _tables()
    if "school_calendar_days" in present:
        bind.execute(text("DROP TABLE hub_core.school_calendar_days"))
    if "school_calendars" in present:
        bind.execute(text("DROP TABLE hub_core.school_calendars"))
    if _student_ids_column():
        op.drop_column("year_groups", "student_ids", schema="hub_core")
