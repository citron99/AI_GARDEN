"""Persist the Stripe Checkout idempotency key.

Revision ID: 0042_checkout_idempotency
Revises: 0041_telegram_update_owners
"""

import sqlalchemy as sa
from alembic import op

revision = "0042_checkout_idempotency"
down_revision = "0041_telegram_update_owners"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "subscriptions",
        sa.Column("checkout_idempotency_key", sa.String(length=120), nullable=True),
    )


def downgrade() -> None:
    op.drop_column("subscriptions", "checkout_idempotency_key")
