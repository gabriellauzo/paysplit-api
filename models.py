from datetime import datetime, timezone
from sqlalchemy import (Column, Integer, BigInteger, String, DateTime, Boolean,
                        ForeignKey, UniqueConstraint, CheckConstraint)
from database import Base


def _now():
    return datetime.now(timezone.utc)


class User(Base):
    __tablename__ = "users"
    id = Column(Integer, primary_key=True)
    email = Column(String, unique=True, nullable=False, index=True)
    password_hash = Column(String, nullable=False)
    kyc_status = Column(String, nullable=False, default="not_started")
    email_verified = Column(Boolean, nullable=False, default=False)
    nin_verified = Column(Boolean, nullable=False, default=False)   # flags only: raw IDs are never stored
    bvn_verified = Column(Boolean, nullable=False, default=False)
    created_at = Column(DateTime, default=_now)


class Wallet(Base):
    __tablename__ = "wallets"
    id = Column(Integer, primary_key=True)
    user_id = Column(Integer, ForeignKey("users.id"), nullable=False, index=True)
    name = Column(String, nullable=False)
    category = Column(String, nullable=False)
    target_kobo = Column(BigInteger, nullable=True)


class Beneficiary(Base):
    __tablename__ = "beneficiaries"
    id = Column(Integer, primary_key=True)
    user_id = Column(Integer, ForeignKey("users.id"), nullable=False, index=True)
    name = Column(String, nullable=False)
    category = Column(String, nullable=False)
    bank_name = Column(String, nullable=False)
    bank_code = Column(String, nullable=True)       # needed to send money
    account_number = Column(String, nullable=False)
    account_name = Column(String, nullable=True)
    narration = Column(String, nullable=True)


class SplitRule(Base):
    __tablename__ = "split_rules"
    id = Column(Integer, primary_key=True)
    user_id = Column(Integer, ForeignKey("users.id"), nullable=False, index=True)
    name = Column(String, nullable=False)
    wallet_id = Column(Integer, ForeignKey("wallets.id"), nullable=True)
    beneficiary_id = Column(Integer, ForeignKey("beneficiaries.id"), nullable=True)
    method = Column(String, nullable=False)   # "fixed" or "percentage"
    value = Column(BigInteger, nullable=False)  # kobo for fixed, basis points for percentage
    priority = Column(Integer, nullable=False)
    status = Column(String, nullable=False, default="active")
    created_at = Column(DateTime, default=_now)

    __table_args__ = (
        UniqueConstraint("wallet_id"),
        UniqueConstraint("beneficiary_id"),
        CheckConstraint("(wallet_id IS NULL) != (beneficiary_id IS NULL)"),
    )


class LedgerEntry(Base):
    __tablename__ = "ledger_entries"
    id = Column(Integer, primary_key=True)
    user_id = Column(Integer, ForeignKey("users.id"), nullable=False, index=True)
    account_type = Column(String, nullable=False)   # "salary", "wallet", "in_transit", "external"
    account_id = Column(Integer, nullable=True)     # wallet_id if account_type="wallet"
    entry_type = Column(String, nullable=False)     # "debit" or "credit"
    amount_kobo = Column(BigInteger, nullable=False)
    reference = Column(String, nullable=False, index=True)
    description = Column(String, nullable=True)
    created_at = Column(DateTime, default=_now)


class Split(Base):
    __tablename__ = "splits"
    id = Column(Integer, primary_key=True)
    user_id = Column(Integer, ForeignKey("users.id"), nullable=False, index=True)
    income_kobo = Column(BigInteger, nullable=False)
    status = Column(String, nullable=False, default="pending")  # pending, completed, partial, failed
    idempotency_key = Column(String, nullable=False)
    created_at = Column(DateTime, default=_now)

    __table_args__ = (
        UniqueConstraint("user_id", "idempotency_key", name="uq_split_user_key"),
    )


class Allocation(Base):
    """One row per rule per split: what was requested, what happened, and why."""
    __tablename__ = "allocations"
    id = Column(Integer, primary_key=True)
    split_id = Column(Integer, ForeignKey("splits.id"), nullable=False, index=True)
    rule_id = Column(Integer, nullable=False)
    destination = Column(String, nullable=False)     # "wallet:3" or "beneficiary:2"
    requested_kobo = Column(BigInteger, nullable=False)
    paid_kobo = Column(BigInteger, nullable=False, default=0)
    status = Column(String, nullable=False)          # paid, pending, skipped, failed
    reason = Column(String, nullable=True)


class Transfer(Base):
    """An outgoing payment to a beneficiary. The reference makes retries safe."""
    __tablename__ = "transfers"
    id = Column(Integer, primary_key=True)
    user_id = Column(Integer, ForeignKey("users.id"), nullable=False, index=True)
    split_id = Column(Integer, ForeignKey("splits.id"), nullable=False, index=True)
    allocation_id = Column(Integer, ForeignKey("allocations.id"), nullable=False)
    beneficiary_id = Column(Integer, nullable=False)
    reference = Column(String, nullable=False, unique=True, index=True)
    amount_kobo = Column(BigInteger, nullable=False)
    status = Column(String, nullable=False, default="pending")  # pending, success, failed
    failure_reason = Column(String, nullable=True)
    created_at = Column(DateTime, default=_now)
    updated_at = Column(DateTime, default=_now)


class VirtualAccount(Base):
    """The dedicated account where a user's salary is paid."""
    __tablename__ = "virtual_accounts"
    id = Column(Integer, primary_key=True)
    user_id = Column(Integer, ForeignKey("users.id"), nullable=False, unique=True)
    customer_code = Column(String, nullable=False, unique=True, index=True)
    account_number = Column(String, nullable=False)
    account_name = Column(String, nullable=True)
    bank_name = Column(String, nullable=True)
    created_at = Column(DateTime, default=_now)


class Payment(Base):
    """One row per incoming payment. The unique reference blocks duplicates."""
    __tablename__ = "payments"
    id = Column(Integer, primary_key=True)
    user_id = Column(Integer, ForeignKey("users.id"), nullable=False, index=True)
    reference = Column(String, nullable=False, unique=True, index=True)
    amount_kobo = Column(BigInteger, nullable=False)
    status = Column(String, nullable=False, default="received")  # received, held_kyc, held_limit, processed
    created_at = Column(DateTime, default=_now)


class AuditLog(Base):
    """Append-only record of sensitive actions. No personal data in `detail`."""
    __tablename__ = "audit_logs"
    id = Column(Integer, primary_key=True)
    user_id = Column(Integer, nullable=True, index=True)
    action = Column(String, nullable=False, index=True)
    detail = Column(String, nullable=True)
    created_at = Column(DateTime, default=_now)


class AuthToken(Base):
    """Single-use email-verification and password-reset tokens. Only the hash is stored."""
    __tablename__ = "auth_tokens"
    id = Column(Integer, primary_key=True)
    user_id = Column(Integer, ForeignKey("users.id"), nullable=False, index=True)
    purpose = Column(String, nullable=False)          # verify_email, reset_password
    token_hash = Column(String, nullable=False, unique=True, index=True)
    expires_at = Column(DateTime, nullable=False)
    used = Column(Boolean, nullable=False, default=False)
    created_at = Column(DateTime, default=_now)


class Notification(Base):
    """In-app notification (email is sent separately)."""
    __tablename__ = "notifications"
    id = Column(Integer, primary_key=True)
    user_id = Column(Integer, ForeignKey("users.id"), nullable=False, index=True)
    kind = Column(String, nullable=False)
    title = Column(String, nullable=False)
    message = Column(String, nullable=False)
    read = Column(Boolean, nullable=False, default=False)
    created_at = Column(DateTime, default=_now)