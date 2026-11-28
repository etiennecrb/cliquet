"""Keep the manifest of each app's live version.

Revision ID: c5aec4a8e72a
Revises: d4a1c7e93b20

The builder says what a new version changes by comparing its manifest with the live one's.
It read that from the live version, which it started, and which may not load after a breaking
change: then a fix could not be published. Each publish and each start now keeps the whole
manifest, whose roles replace those of `app_roles`, kept only for the apps live before. An app
already live has no manifest until its next start or publish.
"""

import json

import sqlalchemy as sa
from alembic import op

revision = "c5aec4a8e72a"
down_revision = "d4a1c7e93b20"


def upgrade() -> None:
    """Make the table of each app's live manifest, empty."""
    op.create_table(
        "app_manifests",
        sa.Column("app_id", sa.Integer(), nullable=False),
        sa.Column("manifest", sa.Text(), nullable=False),
        sa.ForeignKeyConstraint(["app_id"], ["apps.id"]),
        sa.PrimaryKeyConstraint("app_id"),
        # A database made by `create_all` and taken as the baseline may have it already.
        if_not_exists=True,
    )


def downgrade() -> None:
    """Put each kept manifest's roles back in `app_roles`, which the code before reads and
    this one no longer writes, then drop the live manifests."""
    bind = op.get_bind()
    manifests = sa.table("app_manifests", sa.column("app_id"), sa.column("manifest"))
    roles = sa.table("app_roles", sa.column("app_id"), sa.column("roles"))
    for app_id, manifest in bind.execute(sa.select(manifests.c.app_id, manifests.c.manifest)):
        kept = json.dumps(list(json.loads(manifest)["roles"]))
        bind.execute(roles.delete().where(roles.c.app_id == app_id))
        bind.execute(roles.insert().values(app_id=app_id, roles=kept))
    op.drop_table("app_manifests")
