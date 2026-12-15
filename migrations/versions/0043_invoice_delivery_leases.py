"""Track when an invoice delivery entered the sending state.

Revision ID: 0043_invoice_delivery_leases
Revises: 0042_checkout_idempotency
"""

import sqlalchemy as sa
from alembic import op

revision = "0043_invoice_delivery_leases"
down_revision = "0042_checkout_idempotency"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "partner_invoice_deliveries",
        sa.Column("sending_started_at", sa.DateTime(timezone=True), nullable=True),
    )
    op.execute(
        "UPDATE partner_invoice_deliveries "
        "SET sending_started_at = created_at "
        "WHERE status = 'sending' AND sending_started_at IS NULL"
    )


def downgrade() -> None:
    op.drop_column("partner_invoice_deliveries", "sending_started_at")
