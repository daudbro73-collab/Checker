"""address_monitors.notify_email — second alert channel

Revision ID: 006_monitor_email
Revises: 005_money_numeric
Create Date: 2026-12-11 12:00:00.000000

Why: monitoring had one delivery channel, Telegram, and `notify_telegram` was
the only switch. A compliance officer without Telegram could enable a monitor
and never hear from it again — the alert exists in the plan, not in their
inbox.

`notify_email` is a per-monitor opt-in that defaults to **false**: existing
rows keep their current behaviour (no new e-mail), and nothing is sent to an
address the user has not asked us to use. The addresses themselves already
exist: `users.email` is unique and populated on registration.
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = "006_monitor_email"
down_revision: Union[str, None] = "005_money_numeric"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    with op.batch_alter_table("address_monitors") as batch:
        batch.add_column(
            sa.Column("notify_email", sa.Boolean(), nullable=False, server_default=sa.false())
        )


def downgrade() -> None:
    with op.batch_alter_table("address_monitors") as batch:
        batch.drop_column("notify_email")
