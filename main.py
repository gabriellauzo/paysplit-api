import os
from datetime import datetime
from typing import Literal

from fastapi import FastAPI, Depends, HTTPException
from fastapi.security import HTTPBearer, HTTPAuthorizationCredentials
from pydantic import BaseModel, EmailStr, Field
from sqlalchemy import func
from sqlalchemy.orm import Session
from sqlalchemy.exc import IntegrityError

from database import SessionLocal, Base, engine
import models
import security

Base.metadata.create_all(engine)
app = FastAPI(title="PaySplit API")
bearer = HTTPBearer()


def get_db():
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()


def current_user(creds: HTTPAuthorizationCredentials = Depends(bearer),
                 db: Session = Depends(get_db)):
    user_id = security.decode_token(creds.credentials)
    user = db.get(models.User, user_id) if user_id else None
    if not user:
        raise HTTPException(status_code=401, detail="Invalid or expired token")
    return user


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
    account_number: str = Field(min_length=10, max_length=10, pattern=r"^\d{10}$")
    account_name: str | None = Field(default=None, max_length=100)
    narration: str | None = Field(default=None, max_length=200)


class BeneficiaryUpdate(BaseModel):
    name: str | None = Field(default=None, min_length=1, max_length=100)
    category: str | None = Field(default=None, min_length=1, max_length=50)
    bank_name: str | None = Field(default=None, min_length=1, max_length=100)
    account_number: str | None = Field(default=None, pattern=r"^\d{10}$")
    account_name: str | None = Field(default=None, max_length=100)
    narration: str | None = Field(default=None, max_length=200)


class BeneficiaryResponse(BaseModel):
    id: int
    name: str
    category: str
    bank_name: str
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


class LedgerEntryResponse(BaseModel):
    id: int
    account_type: str
    account_id: int | None = None
    entry_type: str
    amount_kobo: int
    reference: str
    description: str | None = None
    created_at: datetime
    model_config = {"from_attributes": True}


class BalanceResponse(BaseModel):
    account_type: str
    account_id: int | None = None
    balance_kobo: int


class SplitExecute(BaseModel):
    income_kobo: int = Field(gt=0)
    idempotency_key: str = Field(min_length=8, max_length=100)


class SplitResponse(BaseModel):
    id: int
    income_kobo: int
    status: str
    idempotency_key: str
    created_at: datetime
    model_config = {"from_attributes": True}


# ---------- Health and auth ----------

@app.get("/health")
def health():
    return {"status": "ok"}


@app.post("/auth/signup", status_code=201)
def signup(body: Credentials, db: Session = Depends(get_db)):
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
    return {"id": user.id, "email": user.email}


@app.post("/auth/login")
def login(body: Credentials, db: Session = Depends(get_db)):
    user = db.query(models.User).filter_by(email=body.email.lower()).first()
    if not user or not security.verify_password(body.password, user.password_hash):
        raise HTTPException(status_code=401, detail="Invalid email or password")
    return {"access_token": security.create_token(user.id), "token_type": "bearer"}


@app.get("/me")
def me(user: models.User = Depends(current_user)):
    return {"id": user.id, "email": user.email, "kyc_status": user.kyc_status}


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
    db.delete(wallet)
    db.commit()
    return None


# ---------- Beneficiaries ----------

@app.post("/beneficiaries", response_model=BeneficiaryResponse, status_code=201)
def create_beneficiary(body: BeneficiaryCreate, user: models.User = Depends(current_user), db: Session = Depends(get_db)):
    beneficiary = models.Beneficiary(
        user_id=user.id,
        name=body.name,
        category=body.category,
        bank_name=body.bank_name,
        account_number=body.account_number,
        account_name=body.account_name,
        narration=body.narration,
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
    if body.name is not None:
        beneficiary.name = body.name
    if body.category is not None:
        beneficiary.category = body.category
    if body.bank_name is not None:
        beneficiary.bank_name = body.bank_name
    if body.account_number is not None:
        beneficiary.account_number = body.account_number
    if body.account_name is not None:
        beneficiary.account_name = body.account_name
    if body.narration is not None:
        beneficiary.narration = body.narration
    db.commit()
    db.refresh(beneficiary)
    return beneficiary


@app.delete("/beneficiaries/{beneficiary_id}", status_code=204)
def delete_beneficiary(beneficiary_id: int, user: models.User = Depends(current_user), db: Session = Depends(get_db)):
    beneficiary = db.query(models.Beneficiary).filter_by(id=beneficiary_id, user_id=user.id).first()
    if not beneficiary:
        raise HTTPException(status_code=404, detail="Beneficiary not found")
    db.delete(beneficiary)
    db.commit()
    return None


# ---------- Split rules ----------

@app.post("/split-rules", response_model=SplitRuleResponse, status_code=201)
def create_split_rule(body: SplitRuleCreate, user: models.User = Depends(current_user), db: Session = Depends(get_db)):
    # Exactly one destination
    if (body.wallet_id is None) == (body.beneficiary_id is None):
        raise HTTPException(status_code=422, detail="Exactly one of wallet_id or beneficiary_id must be provided")

    # A percentage can never be more than 100% (10000 basis points)
    if body.method == "percentage" and body.value > 10000:
        raise HTTPException(status_code=422, detail="A percentage rule cannot exceed 10000 basis points (100%)")

    # The destination must belong to this user
    if body.wallet_id is not None:
        wallet = db.query(models.Wallet).filter_by(id=body.wallet_id, user_id=user.id).first()
        if not wallet:
            raise HTTPException(status_code=404, detail="Wallet not found")
    if body.beneficiary_id is not None:
        ben = db.query(models.Beneficiary).filter_by(id=body.beneficiary_id, user_id=user.id).first()
        if not ben:
            raise HTTPException(status_code=404, detail="Beneficiary not found")

    rule = models.SplitRule(
        user_id=user.id,
        name=body.name,
        wallet_id=body.wallet_id,
        beneficiary_id=body.beneficiary_id,
        method=body.method,
        value=body.value,
        priority=body.priority,
    )
    db.add(rule)
    try:
        db.commit()
    except IntegrityError:
        db.rollback()
        raise HTTPException(status_code=409, detail="A rule already exists for this destination")
    db.refresh(rule)
    return rule


@app.get("/split-rules", response_model=list[SplitRuleResponse])
def list_split_rules(user: models.User = Depends(current_user), db: Session = Depends(get_db)):
    return db.query(models.SplitRule).filter_by(user_id=user.id).order_by(models.SplitRule.priority).all()


@app.patch("/split-rules/{rule_id}", response_model=SplitRuleResponse)
def update_split_rule(rule_id: int, body: SplitRuleUpdate, user: models.User = Depends(current_user), db: Session = Depends(get_db)):
    rule = db.query(models.SplitRule).filter_by(id=rule_id, user_id=user.id).first()
    if not rule:
        raise HTTPException(status_code=404, detail="Split rule not found")
    if body.name is not None:
        rule.name = body.name
    if body.method is not None:
        rule.method = body.method
    if body.value is not None:
        rule.value = body.value
    if body.priority is not None:
        rule.priority = body.priority
    if body.status is not None:
        rule.status = body.status

    # Check the final combination, whichever fields were changed
    if rule.method == "percentage" and rule.value > 10000:
        db.rollback()
        raise HTTPException(status_code=422, detail="A percentage rule cannot exceed 10000 basis points (100%)")

    db.commit()
    db.refresh(rule)
    return rule


@app.delete("/split-rules/{rule_id}", status_code=204)
def delete_split_rule(rule_id: int, user: models.User = Depends(current_user), db: Session = Depends(get_db)):
    rule = db.query(models.SplitRule).filter_by(id=rule_id, user_id=user.id).first()
    if not rule:
        raise HTTPException(status_code=404, detail="Split rule not found")
    db.delete(rule)
    db.commit()
    return None


# ---------- Ledger ----------

@app.get("/ledger", response_model=list[LedgerEntryResponse])
def list_ledger(user: models.User = Depends(current_user), db: Session = Depends(get_db)):
    return db.query(models.LedgerEntry).filter_by(user_id=user.id).order_by(models.LedgerEntry.created_at.desc()).all()


@app.get("/ledger/balance", response_model=list[BalanceResponse])
def get_balances(user: models.User = Depends(current_user), db: Session = Depends(get_db)):
    salary_credits = db.query(func.coalesce(func.sum(models.LedgerEntry.amount_kobo), 0)).filter_by(
        user_id=user.id, account_type="salary", entry_type="credit"
    ).scalar()
    salary_debits = db.query(func.coalesce(func.sum(models.LedgerEntry.amount_kobo), 0)).filter_by(
        user_id=user.id, account_type="salary", entry_type="debit"
    ).scalar()
    salary_balance = salary_credits - salary_debits

    wallets = db.query(models.Wallet).filter_by(user_id=user.id).all()
    balances = [BalanceResponse(account_type="salary", account_id=None, balance_kobo=salary_balance)]
    for w in wallets:
        credits = db.query(func.coalesce(func.sum(models.LedgerEntry.amount_kobo), 0)).filter_by(
            user_id=user.id, account_type="wallet", account_id=w.id, entry_type="credit"
        ).scalar()
        debits = db.query(func.coalesce(func.sum(models.LedgerEntry.amount_kobo), 0)).filter_by(
            user_id=user.id, account_type="wallet", account_id=w.id, entry_type="debit"
        ).scalar()
        balances.append(BalanceResponse(account_type="wallet", account_id=w.id, balance_kobo=credits - debits))
    return balances


# ---------- Split engine ----------

def execute_split_engine(user_id: int, income_kobo: int, db: Session) -> dict:
    """
    Core split engine. Returns a dict with status and allocations.
    Does NOT write to the database - the caller does.
    """
    # 1. Fetch rules in priority order (ties: earlier-created rule first)
    rules = db.query(models.SplitRule).filter_by(user_id=user_id, status="active").order_by(
        models.SplitRule.priority, models.SplitRule.created_at
    ).all()

    if not rules:
        return {"status": "failed", "reason": "No active rules", "remaining_kobo": income_kobo, "allocations": []}

    remaining = income_kobo
    allocations = []

    for rule in rules:
        destination = f"wallet:{rule.wallet_id}" if rule.wallet_id else f"beneficiary:{rule.beneficiary_id}"

        # 2. Calculate requested amount (percentages always use the ORIGINAL income)
        if rule.method == "fixed":
            requested = rule.value
        else:  # percentage, stored as basis points; // rounds down
            requested = income_kobo * rule.value // 10000

        # 3. Skip if insufficient (never partial-pay)
        if requested > remaining:
            allocations.append({
                "rule_id": rule.id,
                "destination": destination,
                "requested": requested,
                "paid": 0,
                "status": "skipped",
                "reason": "insufficient_funds",
            })
            continue

        # 4. Pay
        allocations.append({
            "rule_id": rule.id,
            "destination": destination,
            "requested": requested,
            "paid": requested,
            "status": "paid",
            "reason": None,
        })
        remaining -= requested

    # 5. Determine overall status
    paid_count = sum(1 for a in allocations if a["status"] == "paid")
    if paid_count == len(allocations):
        status = "completed"
    elif paid_count == 0:
        status = "failed"
    else:
        status = "partial"

    return {"status": status, "remaining_kobo": remaining, "allocations": allocations}


@app.post("/splits/execute", response_model=SplitResponse, status_code=201)
def execute_split(body: SplitExecute, user: models.User = Depends(current_user), db: Session = Depends(get_db)):
    # Local testing only. On a public server this stays off, because income must come
    # from a confirmed payment (webhook or admin pay-in), never from the client.
    if os.getenv("ALLOW_MANUAL_INCOME") != "true":
        raise HTTPException(status_code=403, detail="Manual income is disabled")

    # Idempotency: the same user sending the same key gets the same split back
    existing = db.query(models.Split).filter_by(
        user_id=user.id, idempotency_key=body.idempotency_key
    ).first()
    if existing:
        return existing

    result = execute_split_engine(user.id, body.income_kobo, db)

    try:
        split = models.Split(
            user_id=user.id,
            income_kobo=body.income_kobo,
            status=result["status"],
            idempotency_key=body.idempotency_key,
        )
        db.add(split)
        db.flush()  # get split.id without committing yet

        # Double-entry: debit external (money came from Paystack)
        db.add(models.LedgerEntry(
            user_id=user.id, account_type="external", account_id=None,
            entry_type="debit", amount_kobo=body.income_kobo,
            reference=f"split-{split.id}-income",
            description="Salary income from Paystack",
        ))
        # Double-entry: credit salary (money arrived in the salary account)
        db.add(models.LedgerEntry(
            user_id=user.id, account_type="salary", account_id=None,
            entry_type="credit", amount_kobo=body.income_kobo,
            reference=f"split-{split.id}-income",
            description="Salary income",
        ))

        # Ledger entries for each paid allocation
        for alloc in result["allocations"]:
            if alloc["status"] != "paid":
                continue
            ref = f"split-{split.id}-rule-{alloc['rule_id']}"
            # Debit the salary account
            db.add(models.LedgerEntry(
                user_id=user.id, account_type="salary", account_id=None,
                entry_type="debit", amount_kobo=alloc["paid"], reference=ref,
                description=f"Split rule {alloc['rule_id']}",
            ))
            # Credit the destination
            if alloc["destination"].startswith("wallet:"):
                wallet_id = int(alloc["destination"].split(":")[1])
                db.add(models.LedgerEntry(
                    user_id=user.id, account_type="wallet", account_id=wallet_id,
                    entry_type="credit", amount_kobo=alloc["paid"], reference=ref,
                    description=f"Split rule {alloc['rule_id']}",
                ))
            else:
                db.add(models.LedgerEntry(
                    user_id=user.id, account_type="external", account_id=None,
                    entry_type="credit", amount_kobo=alloc["paid"], reference=ref,
                    description=f"Transfer to beneficiary {alloc['destination'].split(':')[1]}",
                ))

        db.commit()
    except IntegrityError:
        # Two identical requests raced each other: the database kept one, so return it
        db.rollback()
        existing = db.query(models.Split).filter_by(
            user_id=user.id, idempotency_key=body.idempotency_key
        ).first()
        if existing:
            return existing
        raise HTTPException(status_code=409, detail="Could not record split")

    db.refresh(split)
    return split


@app.get("/splits", response_model=list[SplitResponse])
def list_splits(user: models.User = Depends(current_user), db: Session = Depends(get_db)):
    return db.query(models.Split).filter_by(user_id=user.id).order_by(models.Split.created_at.desc()).all()


@app.get("/splits/{split_id}", response_model=SplitResponse)
def get_split(split_id: int, user: models.User = Depends(current_user), db: Session = Depends(get_db)):
    split = db.query(models.Split).filter_by(id=split_id, user_id=user.id).first()
    if not split:
        raise HTTPException(status_code=404, detail="Split not found")
    return split