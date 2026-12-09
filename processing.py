"""The one place where an incoming payment becomes a split.
The provider webhook and Run Now both call this, so the KYC gate, the payment limit and
idempotency are enforced identically everywhere."""
from sqlalchemy.orm import Session

import audit
import engine
import limits
import models
from notify import notify

PENDING_STATUSES = ("received", "held_kyc", "held_limit")


def process_payment(db: Session, payment: models.Payment) -> str:
    if payment.status == "processed":
        return "duplicate"

    user = db.get(models.User, payment.user_id)
    user_id = user.id
    if user.kyc_status != "approved":
        first_time = payment.status != "held_kyc"
        payment.status = "held_kyc"
        db.commit()
        if first_time:
            notify(db, user_id, "payment_held", "Payment on hold",
                   "Your salary arrived but is on hold until your identity verification is approved.")
        return "held_kyc"

    if payment.amount_kobo > limits.limit_kobo(user):
        first_time = payment.status != "held_limit"
        payment.status = "held_limit"
        db.commit()
        if first_time:
            audit.log(db, "payment_held_limit", user_id, f"ref={payment.reference}")
            notify(db, user_id, "payment_held", "Payment above your limit",
                   "Your salary is above your per-payment limit. Contact support, then use Run Now once the limit is raised.")
        return "held_limit"

    # The key comes from the payment reference: a payment can only ever produce ONE split.
    split = engine.record_split(user_id, payment.amount_kobo, f"paystack-{payment.reference}", db)
    payment.status = "processed"
    db.commit()
    audit.log(db, "split_executed", user_id, f"split={split.id} status={split.status}")
    notify(db, user_id, "split_executed", "Salary split executed",
           f"Your salary was split. Status: {split.status}.")
    return "processed"


def process_pending(db: Session, user_id: int | None = None) -> list[dict]:
    """Run Now: finish any payment that is still waiting (held, or missed by a crash)."""
    q = db.query(models.Payment).filter(models.Payment.status.in_(PENDING_STATUSES))
    if user_id is not None:
        q = q.filter(models.Payment.user_id == user_id)
    payments = [(p.id, p.reference) for p in q.order_by(models.Payment.created_at).all()]
    results = []
    for payment_id, reference in payments:
        payment = db.get(models.Payment, payment_id)
        try:
            outcome = process_payment(db, payment)
        except ValueError:
            db.rollback()
            outcome = "error"
        results.append({"reference": reference, "outcome": outcome})
    return results