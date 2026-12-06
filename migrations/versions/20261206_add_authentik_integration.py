"""Add the Authentik integration

Adds the Authentik settings table, the per-invite "create Authentik user"
option and linked Jellyfin account, and the Authentik pk on users.

Revision ID: 20261206_authentik
Revises: 20261201_admin_session_token
Create Date: 2026-12-06 00:00:00.000000

"""

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision = "20261206_authentik"
down_revision = "20261201_admin_session_token"
branch_labels = None
depends_on = None

DEFAULT_PROVIDER = "Jellyfin.Plugin.LDAP_Auth.LdapAuthenticationProviderPlugin"


def _columns(table: str) -> set[str]:
    return {c["name"] for c in sa.inspect(op.get_bind()).get_columns(table)}


def _tables() -> set[str]:
    return set(sa.inspect(op.get_bind()).get_table_names())


def upgrade():
    if "authentik_configuration" not in _tables():
        op.create_table(
            "authentik_configuration",
            sa.Column("id", sa.Integer(), primary_key=True),
            sa.Column("enabled", sa.Boolean(), nullable=False, server_default="0"),
            sa.Column("url", sa.String(), nullable=False),
            sa.Column("api_token_encrypted", sa.String(), nullable=True),
            sa.Column("verify_cert", sa.Boolean(), nullable=False, server_default="1"),
            sa.Column(
                "user_type", sa.String(), nullable=False, server_default="external"
            ),
            sa.Column(
                "user_path", sa.String(), nullable=False, server_default="users/wizarr"
            ),
            sa.Column("group_pks", sa.JSON(), nullable=True),
            sa.Column(
                "jellyfin_ldap_login",
                sa.Boolean(),
                nullable=False,
                server_default="1",
            ),
            sa.Column(
                "jellyfin_auth_provider",
                sa.String(),
                nullable=False,
                server_default=DEFAULT_PROVIDER,
            ),
            sa.Column("created_at", sa.DateTime(), nullable=False),
            sa.Column("updated_at", sa.DateTime(), nullable=False),
        )

    # Plain ALTER TABLE ADD COLUMN: no table rebuild, so no rows that
    # reference these tables are touched.
    invitation_columns = _columns("invitation")
    if "create_authentik_user" not in invitation_columns:
        op.add_column(
            "invitation",
            sa.Column("create_authentik_user", sa.Boolean(), nullable=True),
        )
    if "link_user_id" not in invitation_columns:
        # Alembic cannot add a column with a foreign key in SQLite without a
        # rebuild. SQLite itself can, when the column defaults to NULL.
        op.execute(
            "ALTER TABLE invitation ADD COLUMN link_user_id INTEGER "
            'REFERENCES "user"(id) ON DELETE SET NULL'
        )

    if "authentik_user_pk" not in _columns("user"):
        op.add_column(
            "user", sa.Column("authentik_user_pk", sa.Integer(), nullable=True)
        )


def downgrade():
    # Dropping columns rebuilds the tables in SQLite. Disable FK enforcement
    # so that the rebuild does not delete or null the child rows.
    conn = op.get_bind()
    conn.execute(sa.text("PRAGMA foreign_keys=OFF"))
    try:
        if "authentik_user_pk" in _columns("user"):
            with op.batch_alter_table("user") as batch:
                batch.drop_column("authentik_user_pk")
        invitation_columns = _columns("invitation")
        with op.batch_alter_table("invitation") as batch:
            if "link_user_id" in invitation_columns:
                batch.drop_column("link_user_id")
            if "create_authentik_user" in invitation_columns:
                batch.drop_column("create_authentik_user")
        if "authentik_configuration" in _tables():
            op.drop_table("authentik_configuration")
    finally:
        conn.execute(sa.text("PRAGMA foreign_keys=ON"))
