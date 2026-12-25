"""A suspended account cannot sign in or use CREET until the time is up."""
from datetime import datetime

from flask import jsonify


def is_suspended(db, user):
    """True while the ban runs. A finished temporary ban is lifted here."""
    if user.account_status != "suspended":
        return False
    if user.suspension_until and user.suspension_until <= datetime.utcnow():
        user.account_status = "active"
        user.suspension_type = None
        user.suspension_until = None
        db.commit()
        return False
    return True


def suspended_response(user):
    until = user.suspension_until
    return jsonify({
        "detail": "Your account has been suspended.",
        "error_code": "account_suspended",
        "until": until.isoformat() + "Z" if until else None,
        "reason": user.suspension_reason,
    }), 403
