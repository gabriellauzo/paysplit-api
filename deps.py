from fastapi import Depends, HTTPException
from fastapi.security import HTTPBearer, HTTPAuthorizationCredentials
from sqlalchemy.orm import Session

from database import SessionLocal
import models
import security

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


def require_kyc_approved(user: models.User = Depends(current_user)):
    """Blocks restricted financial actions until KYC is approved (PRD FR-06)."""
    if user.kyc_status != "approved":
        raise HTTPException(status_code=403, detail="KYC verification required before this action")
    return user