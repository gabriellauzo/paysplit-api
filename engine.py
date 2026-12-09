from sqlalchemy.orm import Session
from sqlalchemy.exc import IntegrityError

import models
import paystack_client
import email_client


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

    paid_count = sum(1 for a in allocations if a["status"] == "paid")
    if paid_count == len(allocations):
        status = "completed"
    elif paid_count == 0:
        status = "failed"
    else:
        status = "partial"

    return {"status": status, "remaining_kobo": remaining, "allocations": allocations}


def _find_split(db: Session, user_id: int, key: str):
    return db.query(models.Split).filter_by(user_id=user_id, idempotency_key=key).first()


def record_split(user_id: int, income_kobo: int, idempotency_key: str, db: Session) -> models.Split:
    """
    Runs the engine and writes the split plus balanced ledger entries in ONE commit.
    Safe to call twice with the same key: the second call returns the first split.
    """
    existing = _find_split(db, user_id, idempotency_key)
    if existing:
        return existing

    result = execute_split_engine(user_id, income_kobo, db)

    try:
        split = models.Split(
            user_id=user_id,
            income_kobo=income_kobo,
            status=result["status"],
            idempotency_key=idempotency_key,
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

        # Each paid rule: debit salary, credit the destination
        for alloc in result["allocations"]:
            if alloc["status"] != "paid":
                continue
            ref = f"split-{split.id}-rule-{alloc['rule_id']}"
            db.add(models.LedgerEntry(
                user_id=user_id, account_type="salary", account_id=None,
                entry_type="debit", amount_kobo=alloc["paid"], reference=ref,
                description=f"Split rule {alloc['rule_id']}",
            ))

            if alloc["destination"].startswith("wallet:"):
                wallet_id = int(alloc["destination"].split(":")[1])
                db.add(models.LedgerEntry(
                    user_id=user_id, account_type="wallet", account_id=wallet_id,
                    entry_type="credit", amount_kobo=alloc["paid"], reference=ref,
                    description=f"Split rule {alloc['rule_id']}",
                ))
            else:
                # Beneficiary: send real money via Paystack
                beneficiary_id = int(alloc["destination"].split(":")[1])
                beneficiary = db.query(models.Beneficiary).filter_by(id=beneficiary_id, user_id=user_id).first()
                if not beneficiary:
                    # Mark allocation as failed if beneficiary was deleted
                    alloc["status"] = "failed"
                    alloc["reason"] = "beneficiary_not_found"
                    db.add(models.LedgerEntry(
                        user_id=user_id, account_type="salary", account_id=None,
                        entry_type="credit", amount_kobo=alloc["paid"], reference=ref,
                        description=f"Reversal: split rule {alloc['rule_id']} beneficiary missing",
                    ))
                    continue

                # Create recipient (cached in a real app; created each time here for simplicity)
                try:
                    rec = paystack_client.create_transfer_recipient(
                        beneficiary.name, beneficiary.account_number, "057"  # Zenith test code
                    )
                    recipient_code = rec["recipient_code"]
                except paystack_client.PaystackError:
                    alloc["status"] = "failed"
                    alloc["reason"] = "recipient_creation_failed"
                    # Reverse the salary debit: money stays in salary
                    db.add(models.LedgerEntry(
                        user_id=user_id, account_type="salary", account_id=None,
                        entry_type="credit", amount_kobo=alloc["paid"], reference=ref,
                        description=f"Reversal: split rule {alloc['rule_id']} recipient failed",
                    ))
                    continue

                # Transfer with idempotent reference
                transfer_ref = f"split-{split.id}-rule-{alloc['rule_id']}"
                try:
                    paystack_client.initiate_transfer(
                        alloc["paid"], recipient_code, transfer_ref,
                        f"PaySplit rule {alloc['rule_id']}"
                    )
                    # Ledger: credit external (money left the system)
                    db.add(models.LedgerEntry(
                        user_id=user_id, account_type="external", account_id=None,
                        entry_type="credit", amount_kobo=alloc["paid"], reference=ref,
                        description=f"Transfer to beneficiary {beneficiary_id}",
                    ))
                except paystack_client.PaystackError as e:
                    alloc["status"] = "failed"
                    alloc["reason"] = str(e)
                    # Reverse the salary debit: money stays in salary
                    db.add(models.LedgerEntry(
                        user_id=user_id, account_type="salary", account_id=None,
                        entry_type="credit", amount_kobo=alloc["paid"], reference=ref,
                        description=f"Reversal: split rule {alloc['rule_id']} transfer failed",
                    ))

        db.commit()

        # Send receipt (non-blocking — failure doesn't affect the split)
        user = db.get(models.User, user_id)
        if user:
            email_client.send_email(
                to_email=user.email,
                subject="PaySplit: Your salary has been split",
                text=(
                    f"Hi,\n\n"
                    f"Your salary of ₦{income_kobo / 100:,.2f} has been processed.\n"
                    f"Status: {result['status']}\n"
                    f"Remaining in salary account: ₦{result['remaining_kobo'] / 100:,.2f}\n\n"
                    f"Log in to view your ledger and balances.\n\n"
                    f"— PaySplit"
                ),
            )
    except IntegrityError:
        # Two identical requests raced: the database kept one, so return it
        db.rollback()
        existing = _find_split(db, user_id, idempotency_key)
        if existing:
            return existing
        raise ValueError("Could not record split")

    db.refresh(split)
    return split