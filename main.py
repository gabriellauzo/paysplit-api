from fastapi import FastAPI, Depends, HTTPException
from fastapi.security import HTTPBearer, HTTPAuthorizationCredentials
from pydantic import BaseModel, EmailStr, Field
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

class Credentials(BaseModel):
    email: EmailStr
    password: str = Field(min_length=8, max_length=72)

class WalletCreate(BaseModel):
    name: str
    category: str
    target_kobo: int | None = None

class WalletUpdate(BaseModel):
    name: str | None = None
    category: str | None = None
    target_kobo: int | None = None

class WalletResponse(BaseModel):
    id: int
    name: str
    category: str
    target_kobo: int | None = None
    model_config = {"from_attributes": True}

class BeneficiaryCreate(BaseModel):
    name: str
    category: str
    bank_name: str
    account_number: str
    account_name: str | None = None
    narration: str | None = None

class BeneficiaryUpdate(BaseModel):
    name: str | None = None
    category: str | None = None
    bank_name: str | None = None
    account_number: str | None = None
    account_name: str | None = None
    narration: str | None = None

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
    name: str
    wallet_id: int | None = None
    beneficiary_id: int | None = None
    method: str  # "fixed" or "percentage"
    value: int
    priority: int

class SplitRuleUpdate(BaseModel):
    name: str | None = None
    method: str | None = None
    value: int | None = None
    priority: int | None = None
    status: str | None = None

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
    db.commit()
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

@app.post("/split-rules", response_model=SplitRuleResponse, status_code=201)
def create_split_rule(body: SplitRuleCreate, user: models.User = Depends(current_user), db: Session = Depends(get_db)):
    # Validate exactly one destination
    if (body.wallet_id is None) == (body.beneficiary_id is None):
        raise HTTPException(status_code=422, detail="Exactly one of wallet_id or beneficiary_id must be provided")

    # Validate method
    if body.method not in ("fixed", "percentage"):
        raise HTTPException(status_code=422, detail="method must be 'fixed' or 'percentage'")

    # Validate that the destination belongs to the user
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
        if body.method not in ("fixed", "percentage"):
            raise HTTPException(status_code=422, detail="method must be 'fixed' or 'percentage'")
        rule.method = body.method
    if body.value is not None:
        rule.value = body.value
    if body.priority is not None:
        rule.priority = body.priority
    if body.status is not None:
        rule.status = body.status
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