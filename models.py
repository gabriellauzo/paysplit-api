from datetime import datetime, timezone
from sqlalchemy import (Column, Integer, BigInteger, String, DateTime,
                        ForeignKey, UniqueConstraint, CheckConstraint)
from database import Base


class User(Base):
    __tablename__ = "users"
    id = Column(Integer, primary_key=True)
    email = Column(String, unique=True, nullable=False, index=True)
    password_hash = Column(String, nullable=False)
    kyc_status = Column(String, nullable=False, default="not_started")
    created_at = Column(DateTime, default=lambda: datetime.now(timezone.utc))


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
    created_at = Column(DateTime, default=lambda: datetime.now(timezone.utc))

    __table_args__ = (
        UniqueConstraint("wallet_id"),
        UniqueConstraint("beneficiary_id"),
        CheckConstraint("(wallet_id IS NULL) != (beneficiary_id IS NULL)"),
    )


class LedgerEntry(Base):
    __tablename__ = "ledger_entries"
    id = Column(Integer, primary_key=True)
    user_id = Column(Integer, ForeignKey("users.id"), nullable=False, index=True)
    account_type = Column(String, nullable=False)   # "salary", "wallet", "external"
    account_id = Column(Integer, nullable=True)     # wallet_id if account_type="wallet"
    entry_type = Column(String, nullable=False)     # "debit" or "credit"
    amount_kobo = Column(BigInteger, nullable=False)
    reference = Column(String, nullable=False, index=True)
    description = Column(String, nullable=True)
    created_at = Column(DateTime, default=lambda: datetime.now(timezone.utc))


class Split(Base):
    __tablename__ = "splits"
    id = Column(Integer, primary_key=True)
    user_id = Column(Integer, ForeignKey("users.id"), nullable=False, index=True)
    income_kobo = Column(BigInteger, nullable=False)
    status = Column(String, nullable=False, default="pending")  # pending, completed, partial, failed
    idempotency_key = Column(String, nullable=False)
    created_at = Column(DateTime, default=lambda: datetime.now(timezone.utc))

    __table_args__ = (
        UniqueConstraint("user_id", "idempotency_key", name="uq_split_user_key"),
    )


class VirtualAccount(Base):
    """The dedicated Paystack account where a user's salary is paid."""
    __tablename__ = "virtual_accounts"
    id = Column(Integer, primary_key=True)
    user_id = Column(Integer, ForeignKey("users.id"), nullable=False, unique=True)
    customer_code = Column(String, nullable=False, unique=True, index=True)
    account_number = Column(String, nullable=False)
    account_name = Column(String, nullable=True)
    bank_name = Column(String, nullable=True)
    created_at = Column(DateTime, default=lambda: datetime.now(timezone.utc))


class Payment(Base):
    """One row per incoming Paystack payment. The unique reference blocks duplicates."""
    __tablename__ = "payments"
    id = Column(Integer, primary_key=True)
    user_id = Column(Integer, ForeignKey("users.id"), nullable=False, index=True)
    reference = Column(String, nullable=False, unique=True, index=True)
    amount_kobo = Column(BigInteger, nullable=False)
    status = Column(String, nullable=False, default="received")  # received, held_kyc, processed
    created_at = Column(DateTime, default=lambda: datetime.now(timezone.utc))