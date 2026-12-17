"""Deposit claim codes — binding a crypto transfer to the user claiming it.

The problem
-----------
`/payments/confirm` used to check only that a transaction had landed on one of
our deposit addresses. Transaction hashes are public on every block explorer and
the product has no user <-> wallet link, so any authenticated user could submit
someone else's tx hash and be credited for it. Verified: an attacker account was
credited $50 from a transfer sent by a wallet it did not control.

The fix
-------
Every user has a random claim code (`users.deposit_ref`, e.g. "AML7K2QX") that
they must put in the transfer's memo/comment. The credit path requires the
on-chain memo to equal the caller's code.

Why not bind the wallet address instead? Because the product never asked users
for a wallet, and requiring a signed-message proof is a much larger change that
would break the current top-up flow for everyone. The claim code needs no extra
onboarding step: it is shown next to the deposit address, and the payer copies it
into the same screen they already use.

Networks
--------
  * TRON: `raw_data.data` of the transaction (up to ~1 KB, fee-free)
  * Solana: SPL Memo program instruction
  * EVM (ETH/BSC): an ERC-20 `transfer` call has no free-text field. We accept the
    code only when it appears in the transaction's calldata (some wallets expose
    that), and otherwise the caller gets a clear "use memo or contact support"
    error instead of a silent credit. This is deliberate: failing closed is the
    correct behaviour for money.
"""
from __future__ import annotations

import re
import secrets
from typing import Optional

from sqlalchemy.orm import Session

from database import User

#: Codes are short enough to retype into a wallet memo and unique per user.
CLAIM_CODE_PREFIX = "AML"
CLAIM_CODE_ALPHABET = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"  # no 0/O/1/I
CLAIM_CODE_LENGTH = 6  # + prefix = 9 chars

#: How many random attempts before giving up on finding a free code.
_MAX_CODE_ATTEMPTS = 20


def generate_claim_code() -> str:
    body = "".join(secrets.choice(CLAIM_CODE_ALPHABET) for _ in range(CLAIM_CODE_LENGTH))
    return CLAIM_CODE_PREFIX + body


def ensure_deposit_ref(db: Session, user: User) -> str:
    """Return the user's claim code, assigning one on first use.

    Assigned lazily rather than by migration backfill: a backfill across a large
    users table would need uniqueness handling per row, and most users will only
    ever need it when they top up.
    """
    if user.deposit_ref:
        return user.deposit_ref

    for _ in range(_MAX_CODE_ATTEMPTS):
        code = generate_claim_code()
        if not db.query(User).filter(User.deposit_ref == code).first():
            user.deposit_ref = code
            db.add(user)
            db.commit()
            db.refresh(user)
            return code
    raise RuntimeError("could not allocate a unique deposit claim code")


def extract_claim_code(memo: Optional[str]) -> Optional[str]:
    """Pull a claim code out of a free-text memo.

    Wallets are inconsistent: some store `AML7K2QX`, others `Deposit AML7K2QX`,
    others still lower-case the whole comment. Accept any of those, but require
    the code to be a standalone token so an unrelated memo cannot accidentally
    match.
    """
    if not memo:
        return None
    # Prefix + 6 body characters. Two details that are easy to get wrong:
    #   * the body alphabet excludes 0/O/1/I, so the class must exclude them too;
    #   * a trailing \b does not fire before "." in "ref AML7K2QQ.", and \b before
    #     "AML" does not fire at the start of a string in some contexts — so the
    #     boundaries are spelled out as "not alphanumeric on either side".
    # Only the trailing boundary is needed: it stops "AML7K2QQX" from matching a
    # prefix. A leading lookbehind is wrong here — it would reject the "M" that
    # is part of our own prefix (the previous version matched nothing at all).
    match = re.search(r"(AML[A-HJ-NP-Z2-9]{6})(?![A-Z2-9])", memo.upper())
    return match.group(1) if match else None


def verify_claim_code(db: Session, user: User, memo: Optional[str]) -> bool:
    """True when `memo` carries this user's claim code."""
    expected = user.deposit_ref
    if not expected:
        return False
    found = extract_claim_code(memo)
    # Constant-time comparison: the code is not a secret in the cryptographic
    # sense, but timing-safe equality costs nothing here.
    return bool(found) and secrets.compare_digest(found, expected)


def claim_code_error_detail(db: Session, user: User) -> str:
    """The refusal a payer sees when the memo carried no claim code.

    Shared by both credit paths so the explanation cannot drift: a payer who is
    told "invalid" without being told what to do next usually sends money twice.
    """
    expected = ensure_deposit_ref(db, user)
    return (
        "This transfer cannot be credited to your account: the claim code "
        f"{expected} was not found in the transaction memo/comment. "
        "Crypto top-ups must include your personal code in the memo. "
        "If you already sent it without the code, contact support with the "
        "tx hash — the payment is not lost."
    )
