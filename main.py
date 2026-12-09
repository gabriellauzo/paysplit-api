from datetime import datetime
from typing import Literal

from fastapi import FastAPI, Depends, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel, EmailStr, Field
from sqlalchemy import func
from sqlalchemy.orm import Session
from sqlalchemy.exc import IntegrityError

from database import Base, engine as db_engine
import audit
import email_client
import extras
import limits
import models
import payments
import providers
import security
from deps import get_db, current_user
from notify import notify
from ratelimit import rate_limit

Base.metadata.create_all(db_engine)
app = FastAPI(title="PaySplit API")

# Web and mobile clients call this API from other origins. We use bearer tokens in a
# header (not cookies), so allowing all origins is safe here.
app.add_middleware(CORSMiddleware, allow_origins=["*"], allow_methods=["*"], allow_headers=["*"])

app.include_router(payments.router)
app.include_router(extras.router)


# ---------- Request and response shapes ----------

class Credentials(BaseModel):
    email: EmailStr
    password: str = Field(min_length=8, max_length=72)


class WalletCreate(BaseModel):
    name: str = Field(min_length=1, max_length=100)
    category: str = Field(min_length=1, max_length=50)
    target_kobo: int | None = Field(default=None, gt=0)


class WalletUpdate(BaseModel):
    name: str | None = Field(default=None, min_length=1, max_length=100)
    category: str | None = Field(default=None, min_length=1, max_length=50)
    target_kobo: int | None = Field(default=None, gt=0)


class WalletResponse(BaseModel):
    id: int
    name: str
    category: str
    target_kobo: int | None = None
    model_config = {"from_attributes": True}


class BeneficiaryCreate(BaseModel):
    name: str = Field(min_length=1, max_length=100)
    category: str = Field(min_length=1, max_length=50)
    bank_name: str = Field(min_length=1, max_length=100)
    bank_code: str = Field(pattern=r"^\d{3,6}$")      # e.g. 057 for Zenith in Paystack test mode
    account_number: str = Field(pattern=r"^\d{10}$")
    account_name: str | None = Field(default=None, max_length=100)
    narration: str | None = Field(default=None, max_length=200)


class BeneficiaryUpdate(BaseModel):
    name: str | None = Field(default=None, min_length=1, max_length=100)
    category: str | None = Field(default=None, min_length=1, max_length=50)
    bank_name: str | None = Field(default=None, min_length=1, max_length=100)
    bank_code: str | None = Field(default=None, pattern=r"^\d{3,6}$")
    account_number: str | None = Field(default=None, pattern=r"^\d{10}$")
    account_name: str | None = Field(default=None, max_length=100)
    narration: str | None = Field(default=None, max_length=200)


class BeneficiaryResponse(BaseModel):
    id: int
    name: str
    category: str
    bank_name: str
    bank_code: str | None = None
    account_number: str
    account_name: str | None = None
    narration: str | None = None
    model_config = {"from_attributes": True}


class SplitRuleCreate(BaseModel):
    name: str = Field(min_length=1, max_length=100)
    wallet_id: int | None = None
    beneficiary_id: int | None = None
    method: Literal["fixed", "percentage"]
    value: int = Field(gt=0)          # kobo for fixed, basis points for percentage (10000 = 100%)
    priority: int = Field(ge=1, le=10)


class SplitRuleUpdate(BaseModel):
    name: str | None = Field(default=None, min_length=1, max_length=100)
    method: Literal["fixed", "percentage"] | None = None
    value: int | None = Field(default=None, gt=0)
    priority: int | None = Field(default=None, ge=1, le=10)
    status: Literal["draft", "active", "paused"] | None = None


class SplitRuleResponse(BaseModel):
    id: int
    name: str
    wallet_id: int | None = None
    beneficiary_id: int | None = None
    method: str
    value: int
    priority: int
    status: str
    model_config = {"from_attributes": True}


class BalanceResponse(BaseModel):
    account_type: str
    account_id: int | None = None
    balance_kobo: int


class SplitResponse(BaseModel):
    id: int
    income_kobo: int
    status: str
    idempotency_key: str
    created_at: datetime
    model_config = {"from_attributes": True}


class AllocationResponse(BaseModel):
    rule_id: int
    destination: str
    requested_kobo: int
    paid_kobo: int
    status: str
    reason: str | None = None
    model_config = {"from_attributes": True}


class KycRequest(BaseModel):
    id_type: Literal["nin", "bvn"]
    id_number: str = Field(pattern=r"^\d{11}$")


# ---------- Health and auth ----------

@app.get("/health")
def health():
    return {"status": "ok"}


@app.post("/auth/signup", status_code=201)
def signup(body: Credentials, db: Session = Depends(get_db), _rl=Depends(rate_limit("signup", 10, 60))):
    email = body.email.lower()
    if db.query(models.User).filter_by(email=email).first():
        raise HTTPException(status_code=409, detail="Email already registered")
    user = models.User(email=email, password_hash=security.hash_password(body.password))
    db.add(user)
    try:
        db.commit()
    except IntegrityError:
        db.rollback()
        raise HTTPException(status_code=409, detail="Email already registered")
    extras.send_verification(db, user)
    audit.log(db, "signup", user.id)
    return {"id": user.id, "email": user.email, "email_verified": False}


@app.post("/auth/login")
def login(body: Credentials, db: Session = Depends(get_db), _rl=Depends(rate_limit("login", 10, 60))):
    user = db.query(models.User).filter_by(email=body.email.lower()).first()
    if not user or not security.verify_password(body.password, user.password_hash):
        audit.log(db, "login_failed", user.id if user else None)
        raise HTTPException(status_code=401, detail="Invalid email or password")
    audit.log(db, "login", user.id)
    return {"access_token": security.create_token(user.id), "token_type": "bearer"}


@app.get("/me")
def me(user: models.User = Depends(current_user)):
    return {"id": user.id, "email": user.email, "kyc_status": user.kyc_status,
            "email_verified": bool(user.email_verified), "kyc_tier": limits.tier(user)}


# ---------- Wallets ----------

@app.post("/wallets", response_model=WalletResponse, status_code=201)
def create_wallet(body: WalletCreate, user: models.User = Depends(current_user), db: Session = Depends(get_db)):
    wallet = models.Wallet(user_id=user.id, name=body.name, category=body.category, target_kobo=body.target_kobo)
    db.add(wallet)
    db.commit()
    db.refresh(wallet)
    return wallet


@app.get("/wallets", response_model=list[WalletResponse])
def list_wallets(user: models.User = Depends(current_user), db: Session = Depends(get_db)):
    return db.query(models.Wallet).filter_by(user_id=user.id).all()


@app.patch("/wallets/{wallet_id}", response_model=WalletResponse)
def update_wallet(wallet_id: int, body: WalletUpdate, user: models.User = Depends(current_user), db: Session = Depends(get_db)):
    wallet = db.query(models.Wallet).filter_by(id=wallet_id, user_id=user.id).first()
    if not wallet:
        raise HTTPException(status_code=404, detail="Wallet not found")
    if body.name is not None:
        wallet.name = body.name
    if body.category is not None:
        wallet.category = body.category
    if body.target_kobo is not None:
        wallet.target_kobo = body.target_kobo
    db.commit()
    db.refresh(wallet)
    return wallet


@app.delete("/wallets/{wallet_id}", status_code=204)
def delete_wallet(wallet_id: int, user: models.User = Depends(current_user), db: Session = Depends(get_db)):
    wallet = db.query(models.Wallet).filter_by(id=wallet_id, user_id=user.id).first()
    if not wallet:
        raise HTTPException(status_code=404, detail="Wallet not found")
    if db.query(models.SplitRule).filter_by(wallet_id=wallet.id).first():
        raise HTTPException(status_code=409, detail="This wallet has a split rule. Delete or change the rule first.")
    if db.query(models.LedgerEntry).filter_by(user_id=user.id, account_type="wallet", account_id=wallet.id).first():
        raise HTTPException(status_code=409, detail="This wallet has transaction history and cannot be deleted")
    try:
        db.delete(wallet)
        db.commit()
    except IntegrityError:
        db.rollback()
        raise HTTPException(status_code=409, detail="This wallet is still in use")
    return None


# ---------- Beneficiaries ----------

@app.post("/beneficiaries", response_model=BeneficiaryResponse, status_code=201)
def create_beneficiary(body: BeneficiaryCreate, user: models.User = Depends(current_user), db: Session = Depends(get_db)):
    beneficiary = models.Beneficiary(
        user_id=user.id, name=body.name, category=body.category,
        bank_name=body.bank_name, bank_code=body.bank_code,
        account_number=body.account_number,
        account_name=body.account_name, narration=body.narration,
    )
    db.add(beneficiary)
    db.commit()
    db.refresh(beneficiary)
    return beneficiary


@app.get("/beneficiaries", response_model=list[BeneficiaryResponse])
def list_beneficiaries(user: models.User = Depends(current_user), db: Session = Depends(get_db)):
    return db.query(models.Beneficiary).filter_by(user_id=user.id).all()


@app.patch("/beneficiaries/{beneficiary_id}", response_model=BeneficiaryResponse)
def update_beneficiary(beneficiary_id: int, body: BeneficiaryUpdate, user: models.User = Depends(current_user), db: Session = Depends(get_db)):
    beneficiary = db.query(models.Beneficiary).filter_by(id=beneficiary_id, user_id=user.id).first()
    if not beneficiary:
        raise HTTPException(status_code=404, detail="Beneficiary not found")
    for field in ("name", "category", "bank_name", "bank_code", "account_number", "account_name", "narration"):
        value = getattr(body, field)
        if value is not None:
            setattr(beneficiary, field, value)
    db.commit()
    db.refresh(beneficiary)
    return beneficiary


@app.delete("/beneficiaries/{beneficiary_id}", status_code=204)
def delete_beneficiary(beneficiary_id: int, user: models.User = Depends(current_user), db: Session = Depends(get_db)):
    beneficiary = db.query(models.Beneficiary).filter_by(id=beneficiary_id, user_id=user.id).first()
    if not beneficiary:
        raise HTTPException(status_code=404, detail="Beneficiary not found")
    if db.query(models.SplitRule).filter_by(beneficiary_id=beneficiary.id).first():
        raise HTTPException(status_code=409, detail="This beneficiary has a split rule. Delete or change the rule first.")
    if db.query(models.Transfer).filter_by(beneficiary_id=beneficiary.id).first():
        raise HTTPException(status_code=409, detail="This beneficiary has transfer history and cannot be deleted")
    try:
        db.delete(beneficiary)
        db.commit()
    except IntegrityError:
        db.rollback()
        raise HTTPException(status_code=409, detail="This beneficiary is still in use")
    return None


# ---------- Split rules ----------

def _percentage_total(db: Session, user_id: int, exclude_rule_id: int | None = None) -> int:
    """Sum of the user's percentage rules (in basis points), ignoring paused ones."""
    q = db.query(func.coalesce(func.sum(models.SplitRule.value), 0)).filter(
        models.SplitRule.user_id == user_id,
        models.SplitRule.method == "percentage",
        models.SplitRule.status != "paused",
    )
    if exclude_rule_id is not None:
        q = q.filter(models.SplitRule.id != exclude_rule_id)
    return q.scalar()


@app.post("/split-rules", response_model=SplitRuleResponse, status_code=201)
def create_split_rule(body: SplitRuleCreate, user: models.User = Depends(current_user), db: Session = Depends(get_db)):
    if (body.wallet_id is None) == (body.beneficiary_id is None):
        raise HTTPException(status_code=422, detail="Exactly one of wallet_id or beneficiary_id must be provided")

    if body.method == "percentage" and body.value > 10000:
        raise HTTPException(status_code=422, detail="A percentage rule cannot exceed 10000 basis points (100%)")

    # Reject over-allocation: all percentage rules together cannot pass 100%
    if body.method == "percentage" and _percentage_total(db, user.id) + body.value > 10000:
        raise HTTPException(status_code=422, detail="Your percentage rules would add up to more than 100%")

    if body.wallet_id is not None:
        if not db.query(models.Wallet).filter_by(id=body.wallet_id, user_id=user.id).first():
            raise HTTPException(status_code=404, detail="Wallet not found")
    if body.beneficiary_id is not None:
        if not db.query(models.Beneficiary).filter_by(id=body.beneficiary_id, user_id=user.id).first():
            raise HTTPException(status_code=404, detail="Beneficiary not found")

    rule = models.SplitRule(
        user_id=user.id, name=body.name,
        wallet_id=body.wallet_id, beneficiary_id=body.beneficiary_id,
        method=body.method, value=body.value, priority=body.priority,
        # Before KYC approval a rule can only be a draft (PRD FR-06)
        status="active" if user.kyc_status == "approved" else "draft",
    )
    db.add(rule)
    try:
        db.commit()
    except IntegrityError:
        db.rollback()
        raise HTTPException(status_code=409, detail="A rule already exists for this destination")
    db.refresh(rule)
    audit.log(db, "rule_created", user.id, f"rule={rule.id}")
    return rule


@app.get("/split-rules", response_model=list[SplitRuleResponse])
def list_split_rules(user: models.User = Depends(current_user), db: Session = Depends(get_db)):
    return db.query(models.SplitRule).filter_by(user_id=user.id).order_by(models.SplitRule.priority).all()


@app.patch("/split-rules/{rule_id}", response_model=SplitRuleResponse)
def update_split_rule(rule_id: int, body: SplitRuleUpdate, user: models.User = Depends(current_user), db: Session = Depends(get_db)):
    rule = db.query(models.SplitRule).filter_by(id=rule_id, user_id=user.id).first()
    if not rule:
        raise HTTPException(status_code=404, detail="Split rule not found")
    for field in ("name", "method", "value", "priority", "status"):
        value = getattr(body, field)
        if value is not None:
            setattr(rule, field, value)

    if rule.method == "percentage" and rule.value > 10000:
        db.rollback()
        raise HTTPException(status_code=422, detail="A percentage rule cannot exceed 10000 basis points (100%)")

    if body.status == "active" and user.kyc_status != "approved":
        db.rollback()
        raise HTTPException(status_code=403, detail="KYC verification required to activate a rule")

    if rule.method == "percentage" and rule.status != "paused" \
            and _percentage_total(db, user.id, rule.id) + rule.value > 10000:
        db.rollback()
        raise HTTPException(status_code=422, detail="Your percentage rules would add up to more than 100%")

    db.commit()
    db.refresh(rule)
    audit.log(db, "rule_updated", user.id, f"rule={rule.id}")
    return rule


@app.delete("/split-rules/{rule_id}", status_code=204)
def delete_split_rule(rule_id: int, user: models.User = Depends(current_user), db: Session = Depends(get_db)):
    rule = db.query(models.SplitRule).filter_by(id=rule_id, user_id=user.id).first()
    if not rule:
        raise HTTPException(status_code=404, detail="Split rule not found")
    db.delete(rule)
    db.commit()
    audit.log(db, "rule_deleted", user.id, f"rule={rule_id}")
    return None


# ---------- Balances (derived from the ledger; history lives in extras.py) ----------

def _sum(db: Session, user_id: int, account_type: str, entry_type: str, account_id: int | None = None) -> int:
    q = db.query(func.coalesce(func.sum(models.LedgerEntry.amount_kobo), 0)).filter_by(
        user_id=user_id, account_type=account_type, entry_type=entry_type)
    if account_id is not None:
        q = q.filter_by(account_id=account_id)
    return q.scalar()


@app.get("/ledger/balance", response_model=list[BalanceResponse])
def get_balances(user: models.User = Depends(current_user), db: Session = Depends(get_db)):
    salary = _sum(db, user.id, "salary", "credit") - _sum(db, user.id, "salary", "debit")
    balances = [BalanceResponse(account_type="salary", account_id=None, balance_kobo=salary)]
    for w in db.query(models.Wallet).filter_by(user_id=user.id).all():
        bal = _sum(db, user.id, "wallet", "credit", w.id) - _sum(db, user.id, "wallet", "debit", w.id)
        balances.append(BalanceResponse(account_type="wallet", account_id=w.id, balance_kobo=bal))
    in_transit = _sum(db, user.id, "in_transit", "credit") - _sum(db, user.id, "in_transit", "debit")
    balances.append(BalanceResponse(account_type="in_transit", account_id=None, balance_kobo=in_transit))
    return balances


# ---------- Splits ----------

@app.get("/splits", response_model=list[SplitResponse])
def list_splits(user: models.User = Depends(current_user), db: Session = Depends(get_db)):
    return db.query(models.Split).filter_by(user_id=user.id).order_by(models.Split.created_at.desc()).all()


@app.get("/splits/{split_id}", response_model=SplitResponse)
def get_split(split_id: int, user: models.User = Depends(current_user), db: Session = Depends(get_db)):
    split = db.query(models.Split).filter_by(id=split_id, user_id=user.id).first()
    if not split:
        raise HTTPException(status_code=404, detail="Split not found")
    return split


@app.get("/splits/{split_id}/allocations", response_model=list[AllocationResponse])
def get_split_allocations(split_id: int, user: models.User = Depends(current_user), db: Session = Depends(get_db)):
    split = db.query(models.Split).filter_by(id=split_id, user_id=user.id).first()
    if not split:
        raise HTTPException(status_code=404, detail="Split not found")
    return db.query(models.Allocation).filter_by(split_id=split.id).order_by(models.Allocation.id).all()


# ---------- KYC ----------

@app.post("/kyc/verify")
def verify_kyc(body: KycRequest, user: models.User = Depends(current_user),
               db: Session = Depends(get_db), _rl=Depends(rate_limit("kyc", 5, 60))):
    if not user.email_verified:
        raise HTTPException(status_code=403, detail="Verify your email before starting KYC")

    try:
        provider = providers.get_verification_provider()
    except providers.UnsupportedRegion as exc:
        raise HTTPException(status_code=400, detail=str(exc))

    success, _data = provider.verify_identity(body.id_type, body.id_number)
    user_id, user_email = user.id, user.email

    if success:
        if body.id_type == "nin":
            user.nin_verified = True
        else:
            user.bvn_verified = True
        user.kyc_status = "approved"
        db.commit()
        audit.log(db, "kyc_approved", user_id, f"{body.id_type} verified")
        notify(db, user_id, "kyc_approved", "Identity verified", f"Your {body.id_type.upper()} was verified.")
        email_client.send_email(user_email, "PaySplit: identity verified",
                                f"Your {body.id_type.upper()} was verified. You can now receive and split salary.")
        return {"status": "approved", "tier": limits.tier(user),
                "per_payment_limit_kobo": limits.limit_kobo(user),
                "liveness": "not_implemented"}

    # A failed attempt never downgrades someone who is already approved
    if user.kyc_status != "approved":
        user.kyc_status = "rejected"
        db.commit()
    audit.log(db, "kyc_failed", user_id, body.id_type)
    notify(db, user_id, "kyc_failed", "Verification failed", "We could not verify that ID. Please check it and try again.")
    raise HTTPException(status_code=400, detail="KYC verification failed")