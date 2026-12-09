"""KYC limits: unverified vs verified (what the brief asks for).
Unverified users cannot disburse at all (limit 0). A verified user (NIN or BVN approved)
has a per-payment limit in kobo, changeable with LIMIT_VERIFIED_KOBO."""
import os

import models


def tier(user: models.User) -> int:
    """0 = unverified, 1 = verified."""
    return 1 if user.kyc_status == "approved" else 0


def limit_kobo(user: models.User) -> int:
    if tier(user) == 0:
        return 0
    return int(os.getenv("LIMIT_VERIFIED_KOBO", 500_000_000))   # NGN 5,000,000 per payment