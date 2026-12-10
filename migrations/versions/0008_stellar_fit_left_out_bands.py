"""single photometry bands a stellar fit left out

Revision ID: 0008
Revises: 0007
"""

import sqlalchemy as sa
from alembic import op

revision = "0008"
down_revision = "0007"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("stellar_fits", sa.Column("left_out_bands", sa.Text(), nullable=True))


def downgrade() -> None:
    op.drop_column("stellar_fits", "left_out_bands")
