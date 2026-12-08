from datetime import datetime, timezone
from sqlalchemy import Column, Integer, BigInteger, String, DateTime, ForeignKey
from database import Base
from sqlalchemy import (Column, Integer, BigInteger, String, DateTime,
                        ForeignKey, UniqueConstraint, CheckConstraint)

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
    user_id = Column(Integer, ForeignKey("users.id"), nullable=False)
    name = Column(String, nullable=False)
    category = Column(String, nullable=False)
    bank_name = Column(String, nullable=False)
    account_number = Column(String, nullable=False)
    account_name = Column(String, nullable=True)
    narration = Column(String, nullable=True)

class SplitRule(Base):
    __tablename__ = "split_rules"
    id = Column(Integer, primary_key=True)
    user_id = Column(Integer, ForeignKey("users.id"), nullable=False)
    name = Column(String, nullable=False)
    wallet_id = Column(Integer, ForeignKey("wallets.id"), nullable=True)
    beneficiary_id = Column(Integer, ForeignKey("beneficiaries.id"), nullable=True)
    method = Column(String, nullable=False)   # "fixed" or "percentage"
    value = Column(BigInteger, nullable=False)
    priority = Column(Integer, nullable=False)
    status = Column(String, nullable=False, default="draft")
    created_at = Column(DateTime, default=lambda: datetime.now(timezone.utc))

    __table_args__ = (
        UniqueConstraint("wallet_id"),
        UniqueConstraint("beneficiary_id"),
        CheckConstraint("(wallet_id IS NULL) != (beneficiary_id IS NULL)"),
    )