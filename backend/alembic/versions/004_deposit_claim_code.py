"""per-user deposit claim code (payments.deposit_ref)

Revision ID: 004_deposit_claim_code
Revises: 003_admin_audit_trail
Create Date: 2026-12-12 00:00:00.000000

Why: a critical loss-of-funds bug in /payments/confirm.

The endpoint verified only that a transaction had landed on one of our deposit
addresses. Transaction hashes are public on every block explorer, and nothing
tied a transaction to the user submitting it (there is no user<->wallet link in
the product). So any authenticated user could take someone else's public tx hash
and have the amount credited to their own balance. Reproduced: an attacker
account was credited $50 from a transaction sent by an unrelated wallet, and the
sender address recorded on the payment was the victim's.

Fix: every user gets a random claim code that they must put in the transfer's
memo/comment. The credit path requires the on-chain memo to match the caller.

Backfill: existing users get NULL here; the application lazily assigns a code on
their next payment attempt (see ensure_deposit_ref), so no long migration and no
uniqueness collisions on a big table.
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = "004_deposit_claim_code"
down_revision: Union[str, None] = "003_admin_audit_trail"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    with op.batch_alter_table("users") as batch:
        batch.add_column(sa.Column("deposit_ref", sa.String(length=16), nullable=True))
        batch.create_index("ix_users_deposit_ref", ["deposit_ref"], unique=True)


def downgrade() -> None:
    with op.batch_alter_table("users") as batch:
        batch.drop_index("ix_users_deposit_ref")
        batch.drop_column("deposit_ref")
