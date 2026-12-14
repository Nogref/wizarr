"""Add information-only invites

An information-only invite opens the wizard steps without a signup.

Revision ID: 20261214_info_only
Revises: 20261206_authentik
Create Date: 2026-12-14 00:00:00.000000

"""

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision = "20261214_info_only"
down_revision = "20261206_authentik"
branch_labels = None
depends_on = None


def _columns(table: str) -> set[str]:
    return {c["name"] for c in sa.inspect(op.get_bind()).get_columns(table)}


def upgrade():
    # Plain ALTER TABLE ADD COLUMN: no table rebuild
    if "info_only" not in _columns("invitation"):
        op.add_column(
            "invitation",
            sa.Column(
                "info_only", sa.Boolean(), nullable=True, server_default=sa.false()
            ),
        )


def downgrade():
    if "info_only" in _columns("invitation"):
        with op.batch_alter_table("invitation") as batch:
            batch.drop_column("info_only")
