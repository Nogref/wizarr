"""Merge the fork's migrations with upstream's

Revision ID: 20261223_merge_fork_upstream
Revises: 20261214_info_only, 20261223_bundle_is_public
Create Date: 2026-12-23
"""

revision = "20261223_merge_fork_upstream"
down_revision = ("20261214_info_only", "20261223_bundle_is_public")
branch_labels = None
depends_on = None


def upgrade():
    pass


def downgrade():
    pass
