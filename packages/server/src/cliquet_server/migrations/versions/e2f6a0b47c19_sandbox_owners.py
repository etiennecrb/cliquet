"""Let several owners be assigned to one sandbox.

Revision ID: e2f6a0b47c19
Revises: c5aec4a8e72a

A sandbox's row named its one owner. A Fly Sprite can now serve several owners, each as a
user of their own, so the rows become the sandboxes themselves and a new table says which one
each owner is assigned to, and in which seat: no two owners of a sandbox hold the same one, so
that two processes never fill a sandbox beyond its seats. Each sandbox keeps its owner, in its
first seat. None was made for several owners yet, and none was asked to be set up again.
"""

import sqlalchemy as sa
from alembic import op

revision = "e2f6a0b47c19"
down_revision = "c5aec4a8e72a"


def upgrade() -> None:
    """Move each sandbox's owner to the table of the owners' sandboxes, and add what a shared
    sandbox keeps."""
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    # A database made by `create_all` and taken as the baseline may be like this already.
    columns = {column["name"] for column in inspector.get_columns("sandboxes")}
    assigned: list[dict[str, int]] = []
    if "owner_id" in columns:
        sandboxes = sa.table("sandboxes", sa.column("id"), sa.column("owner_id"))
        query = sa.select(sandboxes.c.id, sandboxes.c.owner_id).order_by(
            sandboxes.c.id, sandboxes.c.owner_id
        )
        seats: dict[int, int] = {}
        for sandbox_id, owner_id in bind.execute(query):
            seat = seats[sandbox_id] = seats.get(sandbox_id, -1) + 1
            assigned.append({"owner_id": owner_id, "sandbox_id": sandbox_id, "seat": seat})
    with op.batch_alter_table("sandboxes") as batch:
        if "owner_id" in columns:
            batch.drop_column("owner_id")
        if "shared" not in columns:
            batch.add_column(
                sa.Column("shared", sa.Boolean(), nullable=False, server_default=sa.false())
            )
        if "forgotten_at" not in columns:
            batch.add_column(sa.Column("forgotten_at", sa.DateTime(timezone=True), nullable=True))
    owners = op.create_table(
        "sandbox_owners",
        sa.Column("owner_id", sa.Integer(), nullable=False),
        sa.Column("sandbox_id", sa.Integer(), nullable=False),
        sa.Column("seat", sa.Integer(), nullable=False),
        sa.PrimaryKeyConstraint("owner_id"),
        sa.UniqueConstraint("sandbox_id", "seat"),
        sa.ForeignKeyConstraint(["owner_id"], ["people.id"]),
        sa.ForeignKeyConstraint(["sandbox_id"], ["sandboxes.id"]),
        if_not_exists=True,
    )
    if assigned:
        op.bulk_insert(owners, assigned)


def downgrade() -> None:
    """Give each sandbox back its one owner: the first of those assigned to it. The others
    are assigned to none, so the code before sets up one for each at their next call, and a
    sandbox nobody is assigned to is forgotten."""
    bind = op.get_bind()
    owners = sa.table("sandbox_owners", sa.column("owner_id"), sa.column("sandbox_id"))
    kept = list(
        bind.execute(
            sa.select(owners.c.sandbox_id, sa.func.min(owners.c.owner_id)).group_by(
                owners.c.sandbox_id
            )
        )
    )
    op.drop_table("sandbox_owners")
    with op.batch_alter_table("sandboxes") as batch:
        batch.add_column(sa.Column("owner_id", sa.Integer(), nullable=True))
        batch.drop_column("shared")
        batch.drop_column("forgotten_at")
    sandboxes = sa.table("sandboxes", sa.column("id"), sa.column("owner_id"))
    for sandbox_id, owner_id in kept:
        bind.execute(
            sandboxes.update().where(sandboxes.c.id == sandbox_id).values(owner_id=owner_id)
        )
    bind.execute(sandboxes.delete().where(sandboxes.c.owner_id.is_(None)))
    with op.batch_alter_table("sandboxes") as batch:
        batch.alter_column("owner_id", existing_type=sa.Integer(), nullable=False)
        batch.create_unique_constraint("sandboxes_owner_id_key", ["owner_id"])
        batch.create_foreign_key("sandboxes_owner_id_fkey", "people", ["owner_id"], ["id"])
