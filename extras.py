"""Email verification, password reset, history, receipts, CSV statement, Run Now, notifications, audit view."""
import csv
import hashlib
import io
import secrets
from datetime import datetime, timedelta, timezone
from typing import Literal

from fastapi import APIRouter, Depends, HTTPException, Query
from fastapi.responses import Response
from pydantic import BaseModel, EmailStr, Field
from sqlalchemy.orm import Session

import audit
import email_client
import limits
import models
import processing
import security
from deps import get_db, current_user
from ratelimit import rate_limit

router = APIRouter()


# ---------- helpers ----------

def _now() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


def _naive_utc(d: datetime | None) -> datetime | None:
    if d is not None and d.tzinfo is not None:
        return d.astimezone(timezone.utc).replace(tzinfo=None)
    return d


def naira(kobo: int) -> str:
    return f"{kobo // 100:,}.{kobo % 100:02d}"


def _hash(raw: str) -> str:
    return hashlib.sha256(raw.encode()).hexdigest()


def issue_token(db: Session, user_id: int, purpose: str, minutes: int) -> str:
    """Random single-use token. Only its hash is stored."""
    raw = secrets.token_urlsafe(32)
    db.add(models.AuthToken(user_id=user_id, purpose=purpose, token_hash=_hash(raw),
                            expires_at=_now() + timedelta(minutes=minutes)))
    db.commit()
    return raw


def consume_token(db: Session, raw: str, purpose: str) -> int | None:
    rec = db.query(models.AuthToken).filter_by(token_hash=_hash(raw), purpose=purpose, used=False).first()
    if not rec or rec.expires_at < _now():
        return None
    claimed = db.query(models.AuthToken).filter(
        models.AuthToken.id == rec.id, models.AuthToken.used == False  # noqa: E712
    ).update({"used": True}, synchronize_session=False)
    db.commit()
    return rec.user_id if claimed == 1 else None


def send_verification(db: Session, user: models.User) -> None:
    raw = issue_token(db, user.id, "verify_email", 24 * 60)
    email_client.send_email(
        user.email, "PaySplit: verify your email",
        f"Welcome to PaySplit.\n\nTOKEN: {raw}\n\n"
        'Send it to POST /auth/verify-email as {"token": "<the token>"}. It expires in 24 hours.')


# ---------- email verification and password reset ----------

class TokenBody(BaseModel):
    token: str = Field(min_length=10, max_length=200)


class ForgotBody(BaseModel):
    email: EmailStr


class ResetBody(BaseModel):
    token: str = Field(min_length=10, max_length=200)
    new_password: str = Field(min_length=8, max_length=72)


@router.post("/auth/resend-verification")
def resend_verification(user: models.User = Depends(current_user), db: Session = Depends(get_db),
                        _rl=Depends(rate_limit("resend", 3, 60))):
    if user.email_verified:
        return {"message": "Email already verified"}
    send_verification(db, user)
    audit.log(db, "verification_resent", user.id)
    return {"message": "Verification email sent"}


@router.post("/auth/verify-email")
def verify_email(body: TokenBody, db: Session = Depends(get_db), _rl=Depends(rate_limit("verify", 10, 60))):
    user_id = consume_token(db, body.token, "verify_email")
    if user_id is None:
        raise HTTPException(status_code=400, detail="Invalid or expired token")
    user = db.get(models.User, user_id)
    user.email_verified = True
    db.commit()
    audit.log(db, "email_verified", user_id)
    return {"message": "Email verified"}


@router.post("/auth/forgot-password")
def forgot_password(body: ForgotBody, db: Session = Depends(get_db), _rl=Depends(rate_limit("forgot", 5, 60))):
    user = db.query(models.User).filter_by(email=body.email.lower()).first()
    if user:
        raw = issue_token(db, user.id, "reset_password", 30)
        email_client.send_email(
            user.email, "PaySplit: reset your password",
            f"A password reset was requested.\n\nTOKEN: {raw}\n\n"
            'Send it to POST /auth/reset-password with your new password. It expires in 30 minutes. '
            "If this was not you, ignore this email.")
        audit.log(db, "password_reset_requested", user.id)
    # Same answer either way, so nobody can discover which emails are registered
    return {"message": "If that email is registered, a reset token has been sent"}


@router.post("/auth/reset-password")
def reset_password(body: ResetBody, db: Session = Depends(get_db), _rl=Depends(rate_limit("reset", 5, 60))):
    user_id = consume_token(db, body.token, "reset_password")
    if user_id is None:
        raise HTTPException(status_code=400, detail="Invalid or expired token")
    user = db.get(models.User, user_id)
    user.password_hash = security.hash_password(body.new_password)
    db.commit()
    audit.log(db, "password_reset_done", user_id)
    return {"message": "Password updated"}


# ---------- account limits ----------

@router.get("/account/limits")
def account_limits(user: models.User = Depends(current_user)):
    lim = limits.limit_kobo(user)
    return {"kyc_status": user.kyc_status, "tier": limits.tier(user),
            "email_verified": bool(user.email_verified),
            "nin_verified": bool(user.nin_verified), "bvn_verified": bool(user.bvn_verified),
            "per_payment_limit_kobo": lim, "per_payment_limit_naira": naira(lim)}


# ---------- history, receipt, statement ----------

class LedgerItem(BaseModel):
    id: int
    account_type: str
    account_id: int | None = None
    entry_type: str
    amount_kobo: int
    reference: str
    description: str | None = None
    created_at: datetime
    model_config = {"from_attributes": True}


class HistoryPage(BaseModel):
    total: int
    limit: int
    offset: int
    items: list[LedgerItem]


def _ledger_query(db: Session, user_id: int, account_type, entry_type, date_from, date_to):
    q = db.query(models.LedgerEntry).filter_by(user_id=user_id)
    if account_type:
        q = q.filter(models.LedgerEntry.account_type == account_type)
    if entry_type:
        q = q.filter(models.LedgerEntry.entry_type == entry_type)
    if date_from:
        q = q.filter(models.LedgerEntry.created_at >= _naive_utc(date_from))
    if date_to:
        q = q.filter(models.LedgerEntry.created_at <= _naive_utc(date_to))
    return q


@router.get("/ledger/history", response_model=HistoryPage)
def history(limit: int = Query(20, ge=1, le=100), offset: int = Query(0, ge=0),
            account_type: Literal["salary", "wallet", "in_transit", "external"] | None = None,
            entry_type: Literal["debit", "credit"] | None = None,
            date_from: datetime | None = None, date_to: datetime | None = None,
            user: models.User = Depends(current_user), db: Session = Depends(get_db)):
    q = _ledger_query(db, user.id, account_type, entry_type, date_from, date_to)
    total = q.count()
    items = q.order_by(models.LedgerEntry.created_at.desc(), models.LedgerEntry.id.desc()) \
             .offset(offset).limit(limit).all()
    return HistoryPage(total=total, limit=limit, offset=offset,
                       items=[LedgerItem.model_validate(i) for i in items])


def _safe_cell(value) -> str:
    s = "" if value is None else str(value)
    # Stop spreadsheet formula injection
    return "'" + s if s[:1] in ("=", "+", "-", "@") else s


@router.get("/statements/csv")
def statement_csv(date_from: datetime | None = None, date_to: datetime | None = None,
                  user: models.User = Depends(current_user), db: Session = Depends(get_db)):
    rows = _ledger_query(db, user.id, None, None, date_from, date_to) \
        .order_by(models.LedgerEntry.created_at, models.LedgerEntry.id).limit(10000).all()
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(["date_utc", "reference", "account", "type", "amount_naira", "amount_kobo", "description"])
    for r in rows:
        account = r.account_type + (f":{r.account_id}" if r.account_id else "")
        w.writerow([r.created_at.strftime("%Y-%m-%d %H:%M:%S"), _safe_cell(r.reference), account,
                    r.entry_type, naira(r.amount_kobo), r.amount_kobo, _safe_cell(r.description)])
    audit.log(db, "statement_downloaded", user.id)
    return Response(content=buf.getvalue(), media_type="text/csv",
                    headers={"Content-Disposition": "attachment; filename=paysplit-statement.csv"})


@router.get("/splits/{split_id}/receipt")
def split_receipt(split_id: int, user: models.User = Depends(current_user), db: Session = Depends(get_db)):
    split = db.query(models.Split).filter_by(id=split_id, user_id=user.id).first()
    if not split:
        raise HTTPException(status_code=404, detail="Split not found")
    allocs = db.query(models.Allocation).filter_by(split_id=split.id).order_by(models.Allocation.id).all()
    transfers = {t.allocation_id: t for t in db.query(models.Transfer).filter_by(split_id=split.id).all()}

    lines = []
    for a in allocs:
        kind, dest_id = a.destination.split(":")
        if kind == "wallet":
            w = db.get(models.Wallet, int(dest_id))
            label = w.name if w else "Deleted wallet"
        else:
            b = db.get(models.Beneficiary, int(dest_id))
            label = f"{b.name} (****{b.account_number[-4:]})" if b else "Deleted beneficiary"
        t = transfers.get(a.id)
        lines.append({
            "destination": label, "requested_kobo": a.requested_kobo, "paid_kobo": a.paid_kobo,
            "paid_naira": naira(a.paid_kobo), "status": a.status, "reason": a.reason,
            "transfer_reference": t.reference if t else None,
            "transfer_status": t.status if t else None,
        })
    paid_total = sum(a.paid_kobo for a in allocs)
    remaining = split.income_kobo - paid_total
    return {
        "receipt_for_split": split.id, "date_utc": split.created_at.strftime("%Y-%m-%d %H:%M:%S"),
        "status": split.status, "income_kobo": split.income_kobo, "income_naira": naira(split.income_kobo),
        "allocated_kobo": paid_total, "remaining_in_salary_kobo": remaining,
        "remaining_in_salary_naira": naira(remaining), "lines": lines,
    }


# ---------- Run Now, notifications, audit ----------

@router.post("/splits/run-now")
def run_now(user: models.User = Depends(current_user), db: Session = Depends(get_db),
            _rl=Depends(rate_limit("run_now", 10, 60))):
    """Processes this user's waiting payments (held, or missed by a crash). Never double-runs:
    the payment reference is the cycle key."""
    user_id = user.id
    results = processing.process_pending(db, user_id)
    audit.log(db, "run_now", user_id, f"processed={len(results)}")
    return {"processed": results}


@router.get("/audit-log")
def my_audit_log(limit: int = Query(50, ge=1, le=200), offset: int = Query(0, ge=0),
                 user: models.User = Depends(current_user), db: Session = Depends(get_db)):
    rows = db.query(models.AuditLog).filter_by(user_id=user.id) \
        .order_by(models.AuditLog.id.desc()).offset(offset).limit(limit).all()
    return [{"action": r.action, "detail": r.detail, "at": r.created_at.isoformat()} for r in rows]


@router.get("/notifications")
def list_notifications(limit: int = Query(20, ge=1, le=100), offset: int = Query(0, ge=0),
                       unread_only: bool = False,
                       user: models.User = Depends(current_user), db: Session = Depends(get_db)):
    q = db.query(models.Notification).filter_by(user_id=user.id)
    if unread_only:
        q = q.filter(models.Notification.read == False)  # noqa: E712
    total = q.count()
    rows = q.order_by(models.Notification.id.desc()).offset(offset).limit(limit).all()
    return {"total": total, "limit": limit, "offset": offset,
            "items": [{"id": n.id, "kind": n.kind, "title": n.title, "message": n.message,
                       "read": n.read, "created_at": n.created_at.isoformat()} for n in rows]}


@router.post("/notifications/{notification_id}/read")
def mark_notification_read(notification_id: int, user: models.User = Depends(current_user),
                           db: Session = Depends(get_db)):
    n = db.query(models.Notification).filter_by(id=notification_id, user_id=user.id).first()
    if not n:
        raise HTTPException(status_code=404, detail="Notification not found")
    n.read = True
    db.commit()
    return {"id": n.id, "read": True}