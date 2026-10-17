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
    comment = (data.get("comment") or "").strip()

    if not isinstance(rating, int) or rating < 1 or rating > 5:
        return jsonify({"detail": "Rating must be 1-5"}), 422

    fb = models.Feedback(user_id=g.current_user.id, rating=rating, comment=comment or None)
    db.add(fb)
    db.commit()
    return jsonify({"success": True})
