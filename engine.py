import uuid

from sqlalchemy.orm import Session
from sqlalchemy.exc import IntegrityError

import email_client
import models
import transfers


def execute_split_engine(user_id: int, income_kobo: int, db: Session) -> dict:
    """
    Core split engine. Returns a dict with status and allocations.
    Does NOT write to the database - record_split does that.
    """
    # Rules in priority order (ties: earlier-created rule first)
    rules = db.query(models.SplitRule).filter_by(user_id=user_id, status="active").order_by(
        models.SplitRule.priority, models.SplitRule.created_at
    ).all()

    if not rules:
        return {"status": "failed", "reason": "No active rules", "remaining_kobo": income_kobo, "allocations": []}

    remaining = income_kobo
    allocations = []

    for rule in rules:
        destination = f"wallet:{rule.wallet_id}" if rule.wallet_id else f"beneficiary:{rule.beneficiary_id}"

        # Percentages always use the ORIGINAL income. Basis points, rounded down.
        if rule.method == "fixed":
            requested = rule.value
        else:
            requested = income_kobo * rule.value // 10000

        # A beneficiary must exist, belong to the user and have a bank code
        if rule.beneficiary_id:
            ben = db.get(models.Beneficiary, rule.beneficiary_id)
            if not ben or ben.user_id != user_id or not ben.bank_code:
                allocations.append({
                    "rule_id": rule.id, "destination": destination,
                    "requested": requested, "paid": 0,
                    "status": "skipped", "reason": "beneficiary_invalid",
                })
                continue

        # Never partial-pay: skip if the full amount is not available
        if requested > remaining:
            allocations.append({
                "rule_id": rule.id, "destination": destination,
                "requested": requested, "paid": 0,
                "status": "skipped", "reason": "insufficient_funds",
            })
            continue

        allocations.append({
            "rule_id": rule.id, "destination": destination,
            "requested": requested, "paid": requested,
            "status": "paid", "reason": None,
        })
        remaining -= requested

    return {"remaining_kobo": remaining, "allocations": allocations}


def _find_split(db: Session, user_id: int, key: str):
    return db.query(models.Split).filter_by(user_id=user_id, idempotency_key=key).first()


def record_split(user_id: int, income_kobo: int, idempotency_key: str, db: Session) -> models.Split:
    """
    Step 1 (one commit): the split, allocations, balanced ledger entries, and PENDING transfers.
    Step 2 (after the commit): send each pending transfer to Paystack.
    Money is committed in our books before it can leave, and a crash can never lose a transfer:
    the pending row stays and reconcile finishes it. Same key twice returns the first split.
    """
    existing = _find_split(db, user_id, idempotency_key)
    if existing:
        return existing

    result = execute_split_engine(user_id, income_kobo, db)
    new_transfer_ids = []

    try:
        split = models.Split(
            user_id=user_id, income_kobo=income_kobo,
            status="pending", idempotency_key=idempotency_key,
        )
        db.add(split)
        db.flush()  # get split.id without committing yet

        # Salary arrives: debit external, credit salary account
        db.add(models.LedgerEntry(
            user_id=user_id, account_type="external", account_id=None,
            entry_type="debit", amount_kobo=income_kobo,
            reference=f"split-{split.id}-income", description="Salary income from Paystack",
        ))
        db.add(models.LedgerEntry(
            user_id=user_id, account_type="salary", account_id=None,
            entry_type="credit", amount_kobo=income_kobo,
            reference=f"split-{split.id}-income", description="Salary income",
        ))

        allocation_rows = []
        for a in result["allocations"]:
            alloc = models.Allocation(
                split_id=split.id, rule_id=a["rule_id"], destination=a["destination"],
                requested_kobo=a["requested"], paid_kobo=0,
                status=a["status"], reason=a["reason"],
            )
            db.add(alloc)
            allocation_rows.append(alloc)
            if a["status"] != "paid":
                continue
            db.flush()  # get alloc.id

            ref = f"split-{split.id}-rule-{a['rule_id']}"
            # Debit the salary account
            db.add(models.LedgerEntry(
                user_id=user_id, account_type="salary", account_id=None,
                entry_type="debit", amount_kobo=a["paid"], reference=ref,
                description=f"Split rule {a['rule_id']}",
            ))
            alloc.paid_kobo = a["paid"]

            if a["destination"].startswith("wallet:"):
                wallet_id = int(a["destination"].split(":")[1])
                db.add(models.LedgerEntry(
                    user_id=user_id, account_type="wallet", account_id=wallet_id,
                    entry_type="credit", amount_kobo=a["paid"], reference=ref,
                    description=f"Split rule {a['rule_id']}",
                ))
                alloc.status = "paid"
            else:
                # Beneficiary: hold the money "in transit" until Paystack confirms
                beneficiary_id = int(a["destination"].split(":")[1])
                db.add(models.LedgerEntry(
                    user_id=user_id, account_type="in_transit", account_id=None,
                    entry_type="credit", amount_kobo=a["paid"], reference=ref,
                    description=f"Transfer to beneficiary {beneficiary_id} pending",
                ))
                alloc.status = "pending"
                transfer = models.Transfer(
                    user_id=user_id, split_id=split.id, allocation_id=alloc.id,
                    beneficiary_id=beneficiary_id,
                    # Random but STORED: every retry reuses this exact reference
                    reference=f"psplit-tr-{uuid.uuid4().hex[:20]}",
                    amount_kobo=a["paid"], status="pending",
                )
                db.add(transfer)
                db.flush()
                new_transfer_ids.append(transfer.id)

        split.status = transfers.compute_split_status(allocation_rows)
        db.commit()
    except IntegrityError:
        # Two identical requests raced: the database kept one, so return it
        db.rollback()
        existing = _find_split(db, user_id, idempotency_key)
        if existing:
            return existing
        raise ValueError("Could not record split")

    # Step 2: the books are saved, now send the money
    for transfer_id in new_transfer_ids:
        transfers.dispatch_transfer(db, transfer_id)

    db.refresh(split)

    # Receipt email: a failure here must never affect the split
    try:
        user = db.get(models.User, user_id)
        if user:
            email_client.send_email(
                to_email=user.email,
                subject="PaySplit: Your salary has been split",
                text=(
                    f"Hi,\n\n"
                    f"Your salary of NGN {income_kobo / 100:,.2f} has been processed.\n"
                    f"Status: {split.status}\n"
                    f"Remaining in salary account: NGN {result['remaining_kobo'] / 100:,.2f}\n\n"
                    f"Log in to view your ledger and balances.\n\n"
                    f"- PaySplit"
                ),
            )
    except Exception as exc:
        print(f"Receipt email failed: {exc}")

    return split