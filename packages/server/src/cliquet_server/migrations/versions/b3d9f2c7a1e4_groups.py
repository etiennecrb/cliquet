"""Keep groups, the apps shared with them, and the tokens limited to them.

Revision ID: b3d9f2c7a1e4
Revises: 7a3e5c91b2d4

A group gathers people: an app shared with it reaches every member who accepted it, now and
later, so a family or a small team doesn't share each app with each person. Its members wait
until they accept it, its invitations wait for an email's first sign-in, and its shares give a
role of an app to each member. A token may be limited to a group instead of apps, and a draft
may be started for one. No group existed before, so every token and every app is for none.
"""

import sqlalchemy as sa
from alembic import op

revision = "b3d9f2c7a1e4"
down_revision = "7a3e5c91b2d4"


def upgrade() -> None:
    """Add the groups' tables, empty, and what a token and an app keep of a group, none for
    each there is. A database made by `create_all` and taken as the baseline may have them
    already."""
    op.create_table(
        "groups",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("name", sa.String(39), nullable=False),
        sa.Column("made_by_id", sa.Integer(), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("name", name="groups_name_key"),
        sa.ForeignKeyConstraint(["made_by_id"], ["people.id"], name="groups_made_by_id_fkey"),
        if_not_exists=True,
    )
    op.create_table(
        "group_members",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("group_id", sa.Integer(), nullable=False),
        sa.Column("person_id", sa.Integer(), nullable=False),
        sa.Column("manager", sa.Boolean(), nullable=False),
        sa.Column("accepted_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("email", sa.String(320), nullable=True),
        sa.Column("invited_by_id", sa.Integer(), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("group_id", "person_id", name="group_members_group_id_person_id_key"),
        sa.ForeignKeyConstraint(["group_id"], ["groups.id"], name="group_members_group_id_fkey"),
        sa.ForeignKeyConstraint(["person_id"], ["people.id"], name="group_members_person_id_fkey"),
        sa.ForeignKeyConstraint(
            ["invited_by_id"], ["people.id"], name="group_members_invited_by_id_fkey"
        ),
        if_not_exists=True,
    )
    op.create_table(
        "group_invitations",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("group_id", sa.Integer(), nullable=False),
        sa.Column("email", sa.String(320), nullable=False),
        sa.Column("invited_by_id", sa.Integer(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("group_id", "email", name="group_invitations_group_id_email_key"),
        sa.ForeignKeyConstraint(
            ["group_id"], ["groups.id"], name="group_invitations_group_id_fkey"
        ),
        sa.ForeignKeyConstraint(
            ["invited_by_id"], ["people.id"], name="group_invitations_invited_by_id_fkey"
        ),
        if_not_exists=True,
    )
    op.create_table(
        "group_shares",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("group_id", sa.Integer(), nullable=False),
        sa.Column("app_id", sa.Integer(), nullable=False),
        sa.Column("role", sa.String(40), nullable=False),
        sa.Column("shared_by_id", sa.Integer(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint(
            "group_id", "app_id", "role", name="group_shares_group_id_app_id_role_key"
        ),
        sa.ForeignKeyConstraint(["group_id"], ["groups.id"], name="group_shares_group_id_fkey"),
        sa.ForeignKeyConstraint(["app_id"], ["apps.id"], name="group_shares_app_id_fkey"),
        sa.ForeignKeyConstraint(
            ["shared_by_id"], ["people.id"], name="group_shares_shared_by_id_fkey"
        ),
        if_not_exists=True,
    )
    inspector = sa.inspect(op.get_bind())
    for table, column, key in (
        ("tokens", "group_id", "tokens_group_id_fkey"),
        ("apps", "made_for_group_id", "apps_made_for_group_id_fkey"),
    ):
        if column in {one["name"] for one in inspector.get_columns(table)}:
            continue
        with op.batch_alter_table(table) as batch:
            batch.add_column(sa.Column(column, sa.Integer(), nullable=True))
            # Named as the models name it.
            batch.create_foreign_key(key, "groups", [column], ["id"])


def downgrade() -> None:
    """Revoke the tokens limited to a group, which the code before would take for tokens
    limited to no app, then drop the groups: every app shared with one reaches only those it
    was shared with one by one."""
    op.execute("delete from tokens where group_id is not null")
    for table, column, key in (
        ("tokens", "group_id", "tokens_group_id_fkey"),
        ("apps", "made_for_group_id", "apps_made_for_group_id_fkey"),
    ):
        with op.batch_alter_table(table) as batch:
            batch.drop_constraint(key, type_="foreignkey")
            batch.drop_column(column)
    for table in ("group_shares", "group_invitations", "group_members", "groups"):
        op.drop_table(table)
