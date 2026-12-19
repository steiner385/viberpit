"""app_settings.preferred_browser_* — the default Claude in Chrome browser.

Revision ID: 0125_preferred_browser
Revises: 0124_host_cpu_count

Three nullable strings (device id, owning account, label); NULL = no preference.
``init_db`` reconcile applies them; this revision is the reviewable record.
"""
import sqlalchemy as sa
from alembic import op

revision = "0125_preferred_browser"
down_revision = "0124_host_cpu_count"
branch_labels = None
depends_on = None

_COLUMNS = ("preferred_browser_device_id", "preferred_browser_account", "preferred_browser_label")


def upgrade() -> None:
    for name in _COLUMNS:
        op.add_column("app_settings", sa.Column(name, sa.String(), nullable=True))


def downgrade() -> None:
    for name in reversed(_COLUMNS):
        op.drop_column("app_settings", name)
