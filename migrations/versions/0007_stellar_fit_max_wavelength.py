"""the longest wavelength a stellar fit used, when near-infrared excess was left out

Revision ID: 0007
Revises: 0006
"""

import sqlalchemy as sa
from alembic import op

revision = "0007"
down_revision = "0006"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("stellar_fits", sa.Column("max_wavelength_um", sa.Float(), nullable=True))


def downgrade() -> None:
    op.drop_column("stellar_fits", "max_wavelength_um")
