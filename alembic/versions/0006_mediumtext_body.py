"""Store raw ManageBac responses in MEDIUMTEXT.

A page of students or classes is larger than MySQL TEXT. Revision 0001 creates
this column from the current model, so a new database is already MEDIUMTEXT.
This revision widens databases created while the column was TEXT.
"""

from alembic import op
from sqlalchemy import text

revision = "0006_mediumtext_body"
down_revision = "0005_report_grants"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute(text("ALTER TABLE hub_raw.api_responses MODIFY body MEDIUMTEXT NOT NULL"))


def downgrade() -> None:
    op.execute(text("ALTER TABLE hub_raw.api_responses MODIFY body TEXT NOT NULL"))
