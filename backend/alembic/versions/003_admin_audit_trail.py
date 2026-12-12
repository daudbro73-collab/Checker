"""audit trail for admin financial decisions

Revision ID: 003_admin_audit_trail
Revises: 002_api_key_quota_period
Create Date: 2026-12-12 00:00:00.000000

Why: manual approval of a payment is irreversible (money is credited) and was
completely unattributable. `reviewed_by` was echoed back to the HTTP client and
then lost, so "who approved this payment, when, and on what basis" could not be
answered later. Disputes were worse: only `status` changed, with no record of
who resolved them or why.

Adds:
  payments.reviewed_by / reviewed_at / review_note
  disputes.resolved_by / resolved_at / resolution_note

Data backfill: rows already resolved before this migration keep NULL reviewer —
that information genuinely does not exist anywhere, and inventing a value would
be worse than an honest NULL.
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = "003_admin_audit_trail"
down_revision: Union[str, None] = "002_api_key_quota_period"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    with op.batch_alter_table("payments") as batch:
        batch.add_column(sa.Column("reviewed_by", sa.Integer(), nullable=True))
        batch.add_column(sa.Column("reviewed_at", sa.DateTime(), nullable=True))
        batch.add_column(sa.Column("review_note", sa.Text(), nullable=True))
        batch.create_foreign_key(
            "fk_payments_reviewed_by_users", "users", ["reviewed_by"], ["id"]
        )

    with op.batch_alter_table("disputes") as batch:
        batch.add_column(sa.Column("resolved_by", sa.Integer(), nullable=True))
        batch.add_column(sa.Column("resolved_at", sa.DateTime(), nullable=True))
        batch.add_column(sa.Column("resolution_note", sa.Text(), nullable=True))
        batch.create_foreign_key(
            "fk_disputes_resolved_by_users", "users", ["resolved_by"], ["id"]
        )


def downgrade() -> None:
    with op.batch_alter_table("disputes") as batch:
        batch.drop_constraint("fk_disputes_resolved_by_users", type_="foreignkey")
        batch.drop_column("resolution_note")
        batch.drop_column("resolved_at")
        batch.drop_column("resolved_by")

    with op.batch_alter_table("payments") as batch:
        batch.drop_constraint("fk_payments_reviewed_by_users", type_="foreignkey")
        batch.drop_column("review_note")
        batch.drop_column("reviewed_at")
        batch.drop_column("reviewed_by")
