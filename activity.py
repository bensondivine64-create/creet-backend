"""A record of what the team does, so management can check it."""
from sqlalchemy import Column, DateTime, Integer, String
from sqlalchemy.sql import func

import models


class StaffAction(models.Base):
    __tablename__ = "staff_actions"
    id = Column(Integer, primary_key=True)
    actor_id = Column(Integer, nullable=False)
    action = Column(String(40), nullable=False)
    target_id = Column(Integer, nullable=True)  # the user affected, if any
    detail = Column(String(255), nullable=True)
    created_at = Column(DateTime, server_default=func.now())


def record(db, actor_id, action, detail="", target_id=None):
    """Adds to the current change; the caller commits."""
    db.add(StaffAction(actor_id=actor_id, action=action, detail=(detail or "")[:255], target_id=target_id))
