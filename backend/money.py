"""Money arithmetic.

Balances and payment amounts are stored as NUMERIC(18, 6), which SQLAlchemy
hands back as ``decimal.Decimal``. Every price in settings is a ``float``,
because it comes from an environment variable or a JSON literal. Python
refuses to mix the two::

    >>> Decimal("10.000000") + 5.0
    TypeError: unsupported operand type(s) for +: 'decimal.Decimal' and 'float'

That is not a theoretical concern. `(balance or 0) + amount` worked while a
balance was still zero — a zero Decimal is falsy, so the expression fell back
to the int 0 and the addition used floats — and raised on every non-zero
balance. The first top-up of a new customer was credited, the second returned
HTTP 500 and the money never arrived.

Every arithmetic operation on a money column therefore goes through this
module. Converting via ``str()`` keeps the decimal the user actually wrote:
``to_decimal(0.1)`` is ``Decimal('0.1')``, not the 0.10000000000000000555…
that ``Decimal(0.1)`` would produce. Results are quantized to four decimals,
which is the precision the application has always rounded to.

``ROUND_HALF_EVEN`` is deliberate: it is what the previous ``round(x, 4)``
did, so this change fixes the type error without silently altering how
amounts are rounded.
"""
from decimal import ROUND_HALF_EVEN, Decimal

#: Four fractional digits — the precision the application rounds money to.
QUANT = Decimal("0.0001")

ZERO = Decimal("0")


def to_decimal(value) -> Decimal:
    """Convert a float, int, str or Decimal to Decimal without binary noise."""
    if value is None:
        return ZERO
    if isinstance(value, Decimal):
        return value
    return Decimal(str(value))


def money(value) -> Decimal:
    """Quantize to the four decimals money is stored and displayed with."""
    return to_decimal(value).quantize(QUANT, rounding=ROUND_HALF_EVEN)


def add(left, right) -> Decimal:
    """Add two money values; safe for any mix of Decimal, float, int, None."""
    return money(to_decimal(left) + to_decimal(right))


def subtract(left, right) -> Decimal:
    """Subtract two money values; safe for any mix of Decimal, float, int, None."""
    return money(to_decimal(left) - to_decimal(right))


def multiply(value, rate) -> Decimal:
    """Scale a money value by a rate (e.g. a referral percentage)."""
    return money(to_decimal(value) * to_decimal(rate))
