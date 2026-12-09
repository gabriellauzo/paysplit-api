from datetime import datetime, timezone

from sqlalchemy.orm import Session

import models
import paystack_client


def compute_split_status(allocations: list) -> str:
    """pending if any transfer is in flight, else completed / partial / failed."""
    if not allocations:
        return "failed"
    if any(a.status == "pending" for a in allocations):
        return "pending"
    paid = sum(1 for a in allocations if a.status == "paid")
    if paid == len(allocations):
        return "completed"
    if paid == 0:
        return "failed"
    return "partial"


def settle_transfer(db: Session, transfer_id: int, new_status: str, reason: str | None = None) -> bool:
    """
    Moves a transfer from pending to success or failed, ONCE.
    The UPDATE only matches rows that are still pending, so if the webhook and our own
    response arrive together, only one of them writes the ledger entries.
    """
    now = datetime.now(timezone.utc)
    updated = db.query(models.Transfer).filter(
        models.Transfer.id == transfer_id, models.Transfer.status == "pending"
    ).update(
        {"status": new_status, "failure_reason": reason, "updated_at": now},
        synchronize_session=False,
    )
    if updated != 1:
        db.rollback()
        return False

    t = db.query(models.Transfer).filter_by(id=transfer_id).one()
    db.refresh(t)
    ref = f"{t.reference}-settle"

    # Money leaves the "in transit" holding account either way
    db.add(models.LedgerEntry(
        user_id=t.user_id, account_type="in_transit", account_id=None,
        entry_type="debit", amount_kobo=t.amount_kobo, reference=ref,
        description=f"Transfer {new_status}",
    ))
    if new_status == "success":
        db.add(models.LedgerEntry(
            user_id=t.user_id, account_type="external", account_id=None,
            entry_type="credit", amount_kobo=t.amount_kobo, reference=ref,
            description=f"Sent to beneficiary {t.beneficiary_id}",
        ))
    else:
        # Reversal: the money goes back to the salary account (nothing is overwritten)
        db.add(models.LedgerEntry(
            user_id=t.user_id, account_type="salary", account_id=None,
            entry_type="credit", amount_kobo=t.amount_kobo, reference=ref,
            description=f"Reversal: transfer failed ({reason or 'unknown'})",
        ))

    alloc = db.get(models.Allocation, t.allocation_id)
    alloc.status = "paid" if new_status == "success" else "failed"
    alloc.reason = None if new_status == "success" else (reason or "transfer_failed")
    if new_status != "success":
        alloc.paid_kobo = 0
    db.flush()   # autoflush is off, so make the change visible to the query below

    all_allocs = db.query(models.Allocation).filter_by(split_id=t.split_id).all()
    split = db.get(models.Split, t.split_id)
    split.status = compute_split_status(all_allocs)

    db.commit()
    return True


def dispatch_transfer(db: Session, transfer_id: int) -> None:
    """
    Sends one pending transfer to Paystack using its stored reference.
    Safe to call again for the same transfer: the same reference never pays twice.
    """
    t = db.get(models.Transfer, transfer_id)
    if not t or t.status != "pending":
        return
    ben = db.get(models.Beneficiary, t.beneficiary_id)
    if not ben or not ben.bank_code:
        settle_transfer(db, t.id, "failed", "beneficiary_invalid")
        return

    try:
        rec = paystack_client.create_transfer_recipient(
            ben.account_name or ben.name, ben.account_number, ben.bank_code)
        recipient_code = rec.get("recipient_code")
        if not recipient_code:
            settle_transfer(db, t.id, "failed", "no_recipient_code")
            return
        data = paystack_client.initiate_transfer(
            t.amount_kobo, recipient_code, t.reference, "PaySplit transfer")
    except paystack_client.PaystackError as exc:
        if exc.definite:
            settle_transfer(db, t.id, "failed", str(exc)[:200])
        # Not definite (timeout, server error): stay pending. Reconcile checks Paystack first.
        return

    status = (data.get("status") or "").lower()
    if status == "success":
        settle_transfer(db, t.id, "success")
    elif status in ("failed", "reversed"):
        settle_transfer(db, t.id, "failed", status)
    # anything else (queued, pending, otp): the webhook or reconcile settles it