"""sessions.launched_by_human — the positive "a person launched this" marker.

Revision ID: 0126_session_launched_by_human
Revises: 0125_preferred_browser

Nullable boolean set only for a session made by ``POST /api/sessions`` or a fork from a
``human_sender`` request; Claude in Chrome eligibility requires it (deny by default).
``init_db`` reconcile applies it; this revision is the reviewable record.
"""
import sqlalchemy as sa
from alembic import op

revision = "0126_session_launched_by_human"
down_revision = "0125_preferred_browser"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("sessions", sa.Column("launched_by_human", sa.Boolean(), nullable=True))


def downgrade() -> None:
    op.drop_column("sessions", "launched_by_human")
