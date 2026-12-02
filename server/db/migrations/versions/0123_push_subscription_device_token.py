"""push_subscriptions.device_token_id — the device token that made a subscription.

Revision ID: 0123_push_subscription_device_token
Revises: 0122_session_adopted_from

Nullable string (an ``assistant_tokens.id``; NULL for a browser subscription). Revoking
a device token deletes its subscriptions, so a revoked phone stops getting notifications
(Android plan 2, Task 2). ``init_db`` reconcile applies it; this revision is the
reviewable record.
"""
import sqlalchemy as sa
from alembic import op

revision = "0123_push_subscription_device_token"
down_revision = "0122_session_adopted_from"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("push_subscriptions",
                  sa.Column("device_token_id", sa.String(), nullable=True))


def downgrade() -> None:
    op.drop_column("push_subscriptions", "device_token_id")
