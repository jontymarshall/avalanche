"""alias name key: a forgiving comparison key for star names

Revision ID: 0003
Revises: 0002
"""

import sqlalchemy as sa
from alembic import op

from avalanchedb.names import name_key

revision = "0003"
down_revision = "0002"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("aliases", sa.Column("name_key", sa.String(length=100), nullable=True))
    connection = op.get_bind()
    aliases = sa.table(
        "aliases", sa.column("id", sa.Integer), sa.column("name", sa.String), sa.column("name_key", sa.String)
    )
    for alias_id, name in connection.execute(sa.select(aliases.c.id, aliases.c.name)).all():
        connection.execute(aliases.update().where(aliases.c.id == alias_id).values(name_key=name_key(name)))
    op.create_index(op.f("ix_aliases_name_key"), "aliases", ["name_key"], unique=False)


def downgrade() -> None:
    op.drop_index(op.f("ix_aliases_name_key"), table_name="aliases")
    op.drop_column("aliases", "name_key")
