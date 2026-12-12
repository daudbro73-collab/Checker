"""api_keys.quota_period_start for monthly quota rollover

Revision ID: 002_api_key_quota_period
Revises: 001_initial_schema
Create Date: 2026-12-11 00:00:00.000000

Why: `used_this_month` was only ever incremented, so a key died permanently
after `quota_monthly` calls. The period start lets the API reset the counter
every 30 days (see dependencies._roll_over_quota_period).
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = "002_api_key_quota_period"
down_revision: Union[str, None] = "001_initial_schema"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    with op.batch_alter_table("api_keys") as batch:
        batch.add_column(
            sa.Column("quota_period_start", sa.DateTime(), nullable=True)
        )
    # Backfill: existing keys start their period now.
    op.execute("UPDATE api_keys SET quota_period_start = created_at WHERE quota_period_start IS NULL")


def downgrade() -> None:
    with op.batch_alter_table("api_keys") as batch:
        batch.drop_column("quota_period_start")
