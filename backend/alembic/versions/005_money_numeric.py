"""money columns: Float -> Numeric(18, 6)

Revision ID: 005_money_numeric
Revises: 004_deposit_claim_code
Create Date: 2026-12-12 13:00:00.000000

Why: four currency columns were declared as Float, i.e. IEEE-754 binary
floating point, in both SQLite (REAL) and PostgreSQL (double precision).

The application already rounds to 4 decimals on every write, so this is not a
"money drifts by cents" story. The concrete problems were narrower but real:

  1. `balance >= PRICE_PER_CHECK` on a value that is 0.1+0.2-0.3 away from the
     intended number decides differently than the same value stored exactly.
  2. PostgreSQL has no round(double precision, integer): the credit path raised
     "function round(double precision, integer) does not exist". SQLite accepts
     it, so the SQLite-only suite never saw it. Discovered running the suite
     against PostgreSQL 16; that call site is now cast explicitly as well, so
     the code is correct even before this migration runs.
  3. Exact equality on a Float column cannot be written safely in a test.

NUMERIC(18, 6) gives exact decimal storage with room for both the balances and
the per-payment amounts (6 dp covers sub-cent USDT fractions).

Existing values are converted with an explicit cast. PostgreSQL converts
double -> numeric by taking the shortest decimal representation that round-trips,
so 0.30000000000000004 becomes 0.300000, i.e. the migration *cleans* the noise
that motivated the change.

Precision note, measured rather than assumed: NUMERIC(18, 6) has six fractional
digits, so a pre-existing value below 0.000001 is rounded away (1e-7 -> 0.000000)
and 0.0001234 -> 0.000123. Balances are credited from on-chain transfers and
rounded to 4 decimals by the application, so this only touches values that could
not have been real credits. Widening to more digits would not change that: any
fixed scale truncates below its last digit.
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = "005_money_numeric"
down_revision: Union[str, None] = "004_deposit_claim_code"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

#: (table, column) pairs that used to be Float.
MONEY_COLUMNS = [
    ("users", "balance"),
    ("payments", "amount"),
    ("deposit_addresses", "balance_usdt"),
    ("deposit_sweep_logs", "balance_usdt"),
]


def upgrade() -> None:
    for table, column in MONEY_COLUMNS:
        with op.batch_alter_table(table) as batch:
            batch.alter_column(
                column,
                existing_type=sa.Float(),
                type_=sa.Numeric(18, 6),
                existing_nullable=True,
            )


def downgrade() -> None:
    for table, column in MONEY_COLUMNS:
        with op.batch_alter_table(table) as batch:
            batch.alter_column(
                column,
                existing_type=sa.Numeric(18, 6),
                type_=sa.Float(),
                existing_nullable=True,
            )
