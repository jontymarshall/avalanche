"""SIMBAD proper motion, for catalog search positions when Gaia gives none

Revision ID: 0004
Revises: 0003
"""

import sqlalchemy as sa
from alembic import op

revision = "0004"
down_revision = "0003"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("stars", sa.Column("simbad_pm_ra_masyr", sa.Float(), nullable=True))
    op.add_column("stars", sa.Column("simbad_pm_dec_masyr", sa.Float(), nullable=True))


def downgrade() -> None:
    op.drop_column("stars", "simbad_pm_dec_masyr")
    op.drop_column("stars", "simbad_pm_ra_masyr")
