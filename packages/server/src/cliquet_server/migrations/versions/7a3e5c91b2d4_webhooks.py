"""Keep each app's webhooks.

Revision ID: 7a3e5c91b2d4
Revises: e2f6a0b47c19

A webhook is a runner's address that Cliquet calls when one role of an app has work. Its row
keeps the address, the role, which generation of secret it has and the outcome of its last
call: never the secret, which is derived from the server's secret key each time. No app had
one before.
"""

import sqlalchemy as sa
from alembic import op

revision = "7a3e5c91b2d4"
down_revision = "e2f6a0b47c19"


def upgrade() -> None:
    """Add the table of webhooks, empty. A database made by `create_all` and taken as the
    baseline may have it already."""
    op.create_table(
        "webhooks",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("public_id", sa.String(20), nullable=False),
        sa.Column("app_id", sa.Integer(), nullable=False),
        sa.Column("role", sa.String(40), nullable=True),
        sa.Column("url", sa.String(2000), nullable=False),
        sa.Column("generation", sa.Integer(), nullable=False),
        sa.Column("made_by", sa.String(60), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("last_called_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("last_status", sa.String(200), nullable=True),
        sa.Column("failing_since", sa.DateTime(timezone=True), nullable=True),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("public_id"),
        sa.ForeignKeyConstraint(["app_id"], ["apps.id"], name="webhooks_app_id_fkey"),
        if_not_exists=True,
    )
    # One per address for each role, a null one included.
    for index, columns, where in (
        ("webhooks_app_id_role_url_key", ["app_id", "role", "url"], "role IS NOT NULL"),
        ("webhooks_app_id_url_key", ["app_id", "url"], "role IS NULL"),
    ):
        op.create_index(
            index,
            "webhooks",
            columns,
            unique=True,
            sqlite_where=sa.text(where),
            postgresql_where=sa.text(where),
            if_not_exists=True,
        )


def downgrade() -> None:
    """Drop the webhooks: the code before calls none."""
    op.drop_table("webhooks")
