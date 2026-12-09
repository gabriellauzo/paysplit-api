from sqlalchemy.orm import Session
from sqlalchemy.exc import IntegrityError

import models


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
                db.add(models.LedgerEntry(
                    user_id=user_id, account_type="external", account_id=None,
                    entry_type="credit", amount_kobo=alloc["paid"], reference=ref,
                    description=f"Transfer to beneficiary {alloc['destination'].split(':')[1]}",
                ))

        db.commit()
    except IntegrityError:
        # Two identical requests raced: the database kept one, so return it
        db.rollback()
        existing = _find_split(db, user_id, idempotency_key)
        if existing:
            return existing
        raise ValueError("Could not record split")

    db.refresh(split)
    return split