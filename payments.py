import json
import os
import uuid

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, Field
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

import audit
import models
import processing
import providers
import transfers
from deps import get_db, current_user, require_kyc_approved

router = APIRouter()

PAYIN_PREFIX = "psplit-"   # every pay-in we start carries this reference prefix


class VirtualAccountRequest(BaseModel):
    first_name: str = Field(min_length=1, max_length=50)
    last_name: str = Field(min_length=1, max_length=50)
    phone: str = Field(pattern=r"^\+?\d{10,15}$")


class VirtualAccountResponse(BaseModel):
    account_number: str
    account_name: str | None = None
    bank_name: str | None = None
    model_config = {"from_attributes": True}


class PaymentResponse(BaseModel):
    reference: str
    amount_kobo: int
    status: str
    model_config = {"from_attributes": True}


class TransferResponse(BaseModel):
    reference: str
    beneficiary_id: int
    amount_kobo: int
    status: str
    failure_reason: str | None = None
    model_config = {"from_attributes": True}


class PayInRequest(BaseModel):
    user_id: int
    amount_kobo: int = Field(gt=0)


def require_admin(user: models.User = Depends(current_user)):
    """Admins are listed by email in the ADMIN_EMAILS environment variable."""
    admins = [e.strip().lower() for e in os.environ.get("ADMIN_EMAILS", "").split(",") if e.strip()]
    if user.email.lower() not in admins:
        raise HTTPException(status_code=403, detail="Admin access required")
    return user


def _payment_provider():
    try:
        return providers.get_payment_provider()
    except providers.UnsupportedRegion as exc:
        raise HTTPException(status_code=400, detail=str(exc))


# ---------- Salary (collection) account ----------

@router.post("/account/virtual", response_model=VirtualAccountResponse, status_code=201)
def create_virtual_account(body: VirtualAccountRequest,
                           user: models.User = Depends(require_kyc_approved),
                           db: Session = Depends(get_db)):
    existing = db.query(models.VirtualAccount).filter_by(user_id=user.id).first()
    if existing:
        return existing

    try:
        data = _payment_provider().create_collection_account(
            user.email, body.first_name, body.last_name, body.phone)
    except providers.ProviderError as exc:
        raise HTTPException(status_code=502, detail=f"Payment provider error: {exc}")

    if not data.get("account_number"):
        raise HTTPException(status_code=502, detail="Payment provider did not return an account number")

    va = models.VirtualAccount(
        user_id=user.id,
        customer_code=data["customer_code"],
        account_number=data["account_number"],
        account_name=data.get("account_name"),
        bank_name=data.get("bank_name"),
    )
    db.add(va)
    try:
        db.commit()
    except IntegrityError:
        db.rollback()
        raise HTTPException(status_code=409, detail="A salary account already exists for this user")
    db.refresh(va)
    return va


@router.get("/account/virtual", response_model=VirtualAccountResponse)
def get_virtual_account(user: models.User = Depends(current_user), db: Session = Depends(get_db)):
    va = db.query(models.VirtualAccount).filter_by(user_id=user.id).first()
    if not va:
        raise HTTPException(status_code=404, detail="No salary account yet")
    return va


@router.get("/payments", response_model=list[PaymentResponse])
def list_payments(user: models.User = Depends(current_user), db: Session = Depends(get_db)):
    return db.query(models.Payment).filter_by(user_id=user.id).order_by(models.Payment.created_at.desc()).all()


@router.get("/transfers", response_model=list[TransferResponse])
def list_transfers(user: models.User = Depends(current_user), db: Session = Depends(get_db)):
    return db.query(models.Transfer).filter_by(user_id=user.id).order_by(models.Transfer.created_at.desc()).all()


# ---------- Admin: pay-in and reconciliation ----------

@router.post("/admin/pay-in", status_code=201)
def admin_pay_in(body: PayInRequest, admin: models.User = Depends(require_admin),
                 db: Session = Depends(get_db)):
    """
    Starts a real provider test-mode payment for a verified user. Nothing is credited here.
    The money only counts when the provider's signed charge.success webhook arrives.
    """
    target = db.get(models.User, body.user_id)
    if not target:
        raise HTTPException(status_code=404, detail="User not found")
    if target.kyc_status != "approved":
        raise HTTPException(status_code=409, detail="User is not verified")

    reference = f"{PAYIN_PREFIX}{uuid.uuid4().hex[:16]}"
    try:
        data = _payment_provider().start_pay_in(
            target.email, body.amount_kobo, reference,
            {"user_id": target.id, "initiated_by_admin": admin.id})
    except providers.ProviderError as exc:
        raise HTTPException(status_code=502, detail=f"Payment provider error: {exc}")

    audit.log(db, "admin_pay_in_started", admin.id, f"target={target.id} ref={reference}")
    return {"reference": reference, "authorization_url": data.get("authorization_url")}


@router.post("/admin/transfers/reconcile")
def reconcile_transfers(admin: models.User = Depends(require_admin), db: Session = Depends(get_db)):
    """
    Compares every pending transfer with the provider's record of truth and settles it.
    A transfer the provider has never seen is re-sent with the SAME reference, so it cannot pay twice.
    """
    provider = _payment_provider()
    pending = [(t.id, t.reference) for t in db.query(models.Transfer).filter_by(status="pending").all()]
    results = []
    for transfer_id, reference in pending:
        try:
            status = provider.get_transfer_status(reference)
        except providers.ProviderError as exc:
            if exc.definite and "not found" in str(exc).lower():
                transfers.dispatch_transfer(db, transfer_id)
                results.append({"reference": reference, "action": "re-sent"})
            else:
                results.append({"reference": reference, "action": "provider_unreachable"})
            continue

        if status == "success":
            transfers.settle_transfer(db, transfer_id, "success")
            results.append({"reference": reference, "action": "settled_success"})
        elif status in ("failed", "reversed"):
            transfers.settle_transfer(db, transfer_id, "failed", status)
            results.append({"reference": reference, "action": "settled_failed"})
        else:
            results.append({"reference": reference, "action": f"still_{status or 'pending'}"})
    audit.log(db, "transfers_reconciled", admin.id, f"checked={len(pending)}")
    return {"checked": len(pending), "results": results}


# ---------- Provider webhook ----------

def _find_user_id(db: Session, data: dict, reference: str) -> int | None:
    """Works out which user a payment belongs to."""
    # 1. A payment into a user's dedicated collection account
    customer_code = (data.get("customer") or {}).get("customer_code")
    if customer_code:
        va = db.query(models.VirtualAccount).filter_by(customer_code=customer_code).first()
        if va:
            return va.user_id

    # 2. An admin pay-in we started ourselves (our metadata, inside a signed event)
    metadata = data.get("metadata")
    if isinstance(metadata, dict) and str(reference).startswith(PAYIN_PREFIX):
        try:
            user_id = int(metadata.get("user_id"))
        except (TypeError, ValueError):
            return None
        if db.get(models.User, user_id):
            return user_id
    return None


@router.post("/webhooks/paystack")
async def paystack_webhook(request: Request, db: Session = Depends(get_db)):
    raw = await request.body()

    # 1. Reject anything that was not signed by the provider
    if not _payment_provider().verify_webhook(raw, request.headers):
        raise HTTPException(status_code=401, detail="Invalid signature")

    try:
        event = json.loads(raw)
    except ValueError:
        raise HTTPException(status_code=400, detail="Invalid JSON")

    event_name = event.get("event")

    # 2. Results of our own outgoing transfers
    if event_name in ("transfer.success", "transfer.failed", "transfer.reversed"):
        data = event.get("data") or {}
        reference = data.get("reference")
        transfer = db.query(models.Transfer).filter_by(reference=reference).first() if reference else None
        if not transfer:
            return {"status": "unknown_transfer"}
        if event_name == "transfer.success":
            settled = transfers.settle_transfer(db, transfer.id, "success")
        else:
            settled = transfers.settle_transfer(db, transfer.id, "failed", event_name)
        return {"status": "settled" if settled else "already_final"}

    # 3. We only act on money arriving
    if event_name != "charge.success":
        return {"status": "ignored"}

    data = event.get("data") or {}
    reference = data.get("reference")
    amount = data.get("amount")            # sent in kobo

    if not reference or not isinstance(amount, int) or amount <= 0 or data.get("currency", "NGN") != "NGN":
        return {"status": "ignored"}

    user_id = _find_user_id(db, data, reference)
    if user_id is None:
        return {"status": "unknown_account"}   # 200 so the provider does not retry forever

    # 4. Duplicate protection: the reference is unique in the database
    payment = db.query(models.Payment).filter_by(reference=reference).first()
    if not payment:
        payment = models.Payment(user_id=user_id, reference=reference,
                                 amount_kobo=amount, status="received")
        db.add(payment)
        try:
            db.commit()
        except IntegrityError:
            db.rollback()   # a parallel delivery inserted it first
            payment = db.query(models.Payment).filter_by(reference=reference).first()

    if payment.status == "processed":
        return {"status": "duplicate"}

    # 5. KYC gate, tier limit and the split all live in one shared function
    try:
        outcome = processing.process_payment(db, payment)
    except ValueError:
        raise HTTPException(status_code=500, detail="Could not record split")  # provider will retry
    return {"status": outcome}