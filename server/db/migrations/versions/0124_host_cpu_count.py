"""hosts.cpu_count — CPUs a runner's daemon may use, so the ranker scores load per core.

Revision ID: 0124_host_cpu_count
Revises: 0123_push_subscription_device_token

Nullable integer written by the fleet probe from ``/info.cpuCount``; NULL = a runner
that predates the field, which the ranker scores on raw load exactly as before.
``init_db`` reconcile applies it; this revision is the reviewable record.
"""
import sqlalchemy as sa
from alembic import op

revision = "0124_host_cpu_count"
down_revision = "0123_push_subscription_device_token"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("hosts", sa.Column("cpu_count", sa.Integer(), nullable=True))


def downgrade() -> None:
    op.drop_column("hosts", "cpu_count")
