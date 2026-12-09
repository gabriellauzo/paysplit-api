"""In-app notifications. Email is sent separately by email_client."""
from sqlalchemy.orm import Session

import models


def notify(db: Session, user_id: int, kind: str, title: str, message: str) -> None:
    try:
        db.add(models.Notification(user_id=user_id, kind=kind, title=title[:100], message=message[:300]))
        db.commit()
    except Exception as exc:   # a notification failure must never break a payment flow
        db.rollback()
        print(f"Notification failed: {exc.__class__.__name__}")