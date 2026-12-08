"""A verified badge that a shopper can trust.

Any shop could describe itself however it liked and a shopper had no way to tell
which ones ODOS had actually checked. The badge now means one specific thing: a
person at ODOS looked at this business's certificate and accepted it.

That is why `verify` refuses to run without a certificate on file. A badge an
admin can grant on a hunch is worth nothing to the shopper reading it, and the
whole point of the field is that it is evidence rather than a claim.

Deliberately separate from `Store.provider_verification`, which is about the
person behind a service -- a plumber's credentials. A shop can be a registered
business with an unchecked provider, and the reverse.
"""

from __future__ import annotations

from datetime import UTC, datetime

from fastapi import HTTPException, status

from app.core.cache import invalidate_catalog_store, invalidate_catalog_stores
from app.models.catalog import Store

UNVERIFIED = "unverified"
PENDING = "pending"
VERIFIED = "verified"

VERIFICATION_STATUSES = (UNVERIFIED, PENDING, VERIFIED)


def is_verified(store: Store) -> bool:
    return (store.verification_status or UNVERIFIED) == VERIFIED


def has_certificate(store: Store) -> bool:
    return bool((store.business_certificate_key or "").strip())


def submit_certificate(store: Store, certificate_key: str) -> Store:
    """Record the evidence and put the shop in the review queue.

    Does not grant the badge. Supplying a document is a claim until someone has
    read it, and a vendor who could verify themselves by uploading a file would
    make the badge meaningless.

    A shop that is already verified stays verified: replacing an expired
    certificate must not cost a shop its badge while the new one is read.
    """
    key = (certificate_key or "").strip()
    if not key:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="No certificate was supplied.",
        )

    store.business_certificate_key = key
    if not is_verified(store):
        store.verification_status = PENDING
    _flush_store_caches(store)
    return store


def verify(store: Store) -> Store:
    """Grant the badge. Refuses without a certificate to point at."""
    if not has_certificate(store):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=(
                "This shop has not supplied a business certificate, so there is "
                "nothing to verify. Ask them to upload one first."
            ),
        )

    store.verification_status = VERIFIED
    store.verified_at = datetime.now(UTC)
    _flush_store_caches(store)
    return store


def revoke(store: Store) -> Store:
    """Take the badge back.

    The certificate is kept. It is the record of what was accepted and when, and
    deleting it would destroy the only evidence of a decision that is being
    reversed -- which is exactly when that evidence matters.
    """
    store.verification_status = UNVERIFIED
    store.verified_at = None
    _flush_store_caches(store)
    return store


def _flush_store_caches(store: Store) -> None:
    """The badge rides along on cached store payloads."""
    invalidate_catalog_store(store.id)
    invalidate_catalog_stores()


# --------------------------------------------------------------------------
# What an unverified shop cannot do
#
# Three limits, and the reasoning for each. A shop can always list products and
# take orders -- blocking trade would punish a shopper for a vendor's paperwork,
# and the shopper is the one who paid.
#
#   The badge        Nothing to say, so nothing is said.
#   Merchandising    Campaigns, flash sales and homepage placement are ODOS
#                    putting its own name behind a shop. We do not promote a
#                    business we have not checked.
#   Withdrawals      Money is held, not lost: it keeps accruing and is paid out
#                    in full on verification. Paying out to an unchecked
#                    business is the one irreversible step here.
# --------------------------------------------------------------------------

_MERCHANDISING_REFUSAL = (
    "Only verified shops can join campaigns and flash sales. Upload your "
    "business certificate from your store settings and we'll review it."
)
_WITHDRAWAL_REFUSAL = (
    "Withdrawals need a verified shop. Your earnings are safe and keep adding "
    "up -- upload your business certificate from your store settings and we'll "
    "review it, then you can withdraw the full amount."
)


def require_verified_for_merchandising(store: Store) -> None:
    """Campaigns, flash sales, homepage placement.

    These put the ODOS name behind a shop, which is not something to do for a
    business nobody has checked.
    """
    if not is_verified(store):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=_MERCHANDISING_REFUSAL,
        )


def require_verified_for_withdrawal(store: Store | None) -> None:
    """Paying money out is the one step here that cannot be undone.

    A missing store is treated as unverified rather than waved through: the
    alternative is that the strictest limit is the easiest one to slip past.
    """
    if store is None or not is_verified(store):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=_WITHDRAWAL_REFUSAL,
        )
