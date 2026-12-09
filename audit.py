"""Append-only audit trail. Never put personal data (emails, ID numbers) in `detail`."""
from sqlalchemy.orm import Session

import models


def log(db: Session, action: str, user_id: int | None = None, detail: str | None = None) -> None:
    try:
        db.add(models.AuditLog(user_id=user_id, action=action, detail=(detail or "")[:300] or None))
        db.commit()
    except Exception as exc:   # an audit failure must never break the main action
        db.rollback()
        print(f"Audit log failed: {exc.__class__.__name__}")