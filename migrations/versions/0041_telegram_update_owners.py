"""Bind Telegram updates to their account owner.

Revision ID: 0041_telegram_update_owners
Revises: 0040_created_at_indexes
"""

import sqlalchemy as sa
from alembic import op

revision = "0041_telegram_update_owners"
down_revision = "0040_created_at_indexes"
branch_labels = None
depends_on = None


def upgrade() -> None:
    with op.batch_alter_table("telegram_updates") as batch:
        batch.add_column(sa.Column("user_id", sa.Integer(), nullable=True))
        batch.create_foreign_key(
            "fk_telegram_updates_user_id_users",
            "users",
            ["user_id"],
            ["id"],
            ondelete="CASCADE",
        )
        batch.create_index("ix_telegram_updates_user_id", ["user_id"])


def downgrade() -> None:
    with op.batch_alter_table("telegram_updates") as batch:
        batch.drop_index("ix_telegram_updates_user_id")
        batch.drop_constraint("fk_telegram_updates_user_id_users", type_="foreignkey")
        batch.drop_column("user_id")
