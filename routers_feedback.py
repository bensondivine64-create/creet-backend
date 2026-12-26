from datetime import datetime, timedelta

from flask import Blueprint, request, jsonify, g
import models
from auth import require_auth

feedback_bp = Blueprint("feedback", __name__, url_prefix="/api/feedback")


@feedback_bp.post("")
@require_auth
def submit_feedback():
    db = g.db
    data = request.get_json(force=True) or {}
    rating = data.get("rating")
    comment = (data.get("comment") or "").strip()[:1000]

    if not isinstance(rating, int) or rating < 1 or rating > 5:
        return jsonify({"detail": "Rating must be 1-5"}), 422

    day = datetime.utcnow() - timedelta(days=1)
    if db.query(models.Feedback.id).filter(models.Feedback.user_id == g.current_user.id,
                                           models.Feedback.created_at >= day).count() >= 5:
        return jsonify({"detail": "You've sent a lot today. Try again tomorrow."}), 429

    fb = models.Feedback(user_id=g.current_user.id, rating=rating, comment=comment or None)
    db.add(fb)
    if rating <= 2:
        # tell the community managers quickly when someone is unhappy
        from staff import StaffRole, _table
        _table(db)
        for (uid,) in db.query(StaffRole.user_id).filter(StaffRole.role == "community").all():
            db.add(models.Notification(user_id=uid, type="system", title="Unhappy feedback",
                                       body=f"{rating}/5: {comment[:120] or 'no comment'}", link="/staff/community"))
    db.commit()
    return jsonify({"success": True})
