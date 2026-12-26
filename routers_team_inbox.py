"""User feedback for the team, notes from the community manager to admins, and feed polls."""
from datetime import datetime, timedelta

from flask import g, jsonify, request
from sqlalchemy import JSON, Boolean, Column, DateTime, Integer, String, func

import models
from activity import record
from auth import require_auth, require_admin
from routers_admin import admin_bp
from routers_community import community_bp, _person, _users, _z


class FeedbackState(models.Base):
    __tablename__ = "feedback_states"
    feedback_id = Column(Integer, primary_key=True, autoincrement=False)
    status = Column(String(10), nullable=False)  # handled | escalated


class TeamNote(models.Base):
    __tablename__ = "team_notes"
    id = Column(Integer, primary_key=True)
    from_id = Column(Integer, nullable=False)
    feedback_id = Column(Integer, nullable=True)
    message = Column(String(500), nullable=False)
    urgent = Column(Boolean, default=False)
    done = Column(Boolean, default=False)
    reply = Column(String(500), nullable=True)
    replied_by = Column(Integer, nullable=True)
    created_at = Column(DateTime, server_default=func.now())


class Poll(models.Base):
    __tablename__ = "polls"
    id = Column(Integer, primary_key=True)
    question = Column(String(150), nullable=False)
    options = Column(JSON, nullable=False)
    active = Column(Boolean, default=True)
    expires_at = Column(DateTime, nullable=False)
    created_by = Column(Integer, nullable=False)
    created_at = Column(DateTime, server_default=func.now())


class PollVote(models.Base):
    __tablename__ = "poll_votes"
    poll_id = Column(Integer, primary_key=True, autoincrement=False)
    user_id = Column(Integer, primary_key=True, autoincrement=False)
    choice = Column(Integer, nullable=False)


def _notify(db, user_id, title, body, link):
    db.add(models.Notification(user_id=user_id, type="system", title=title, body=body, link=link))


# ---------- feedback ----------

def _mark(db, feedback_id, status):
    row = db.query(FeedbackState).filter(FeedbackState.feedback_id == feedback_id).first()
    if row:
        row.status = status
    else:
        db.add(FeedbackState(feedback_id=feedback_id, status=status))


@admin_bp.get("/community/feedback")
@require_auth
@require_admin
def team_feedback():
    db, F = g.db, models.Feedback
    kind = request.args.get("filter", "new")
    month = datetime.utcnow() - timedelta(days=30)
    average, count = db.query(func.avg(F.rating), func.count(F.id)).filter(F.created_at >= month).first()
    stars = dict(db.query(F.rating, func.count(F.id)).filter(F.created_at >= month).group_by(F.rating).all())
    query = db.query(F)
    if kind == "new":
        query = query.filter(F.id.notin_(db.query(FeedbackState.feedback_id)))
    elif kind == "low":
        query = query.filter(F.rating <= 2)
    rows = query.order_by(F.id.desc()).limit(60).all()
    states = {}
    if rows:
        states = {s.feedback_id: s.status for s in
                  db.query(FeedbackState).filter(FeedbackState.feedback_id.in_([r.id for r in rows])).all()}
    people = _users(db, [r.user_id for r in rows])
    return jsonify({
        "average": round(float(average), 1) if average else None,
        "count": count or 0,
        "stars": {str(n): stars.get(n, 0) for n in range(1, 6)},
        "items": [{"id": r.id, "rating": r.rating, "comment": r.comment, "created_at": _z(r.created_at),
                   "status": states.get(r.id, "new"), "user": _person(people[r.user_id])}
                  for r in rows if r.user_id in people],
    })


@admin_bp.post("/community/feedback/<int:feedback_id>/thank")
@require_auth
@require_admin
def team_feedback_thank(feedback_id):
    db = g.db
    fb = db.query(models.Feedback).filter(models.Feedback.id == feedback_id).first()
    if not fb:
        return jsonify({"detail": "Feedback not found"}), 404
    if db.query(FeedbackState).filter(FeedbackState.feedback_id == fb.id, FeedbackState.status == "handled").first():
        return jsonify({"success": True})
    message = str((request.get_json(silent=True) or {}).get("message") or "").strip()[:250]
    _notify(db, fb.user_id, "Thanks for your feedback",
            message or "We read what you sent. Thank you for helping make CREET better.", "/notifications")
    _mark(db, fb.id, "handled")
    record(db, g.current_user.id, "feedback_answered", f"feedback #{fb.id}", fb.user_id)
    db.commit()
    return jsonify({"success": True})


# ---------- notes to admins ----------

@admin_bp.post("/community/notes")
@require_auth
@require_admin
def team_note_send():
    db = g.db
    data = request.get_json(silent=True) or {}
    message = str(data.get("message") or "").strip()[:500]
    feedback_id = data.get("feedback_id")
    urgent = bool(data.get("urgent"))
    if feedback_id is not None:
        fb = db.query(models.Feedback).filter(models.Feedback.id == feedback_id).first() if isinstance(feedback_id, int) else None
        if not fb:
            return jsonify({"detail": "Feedback not found"}), 404
        quote = f"{fb.rating}/5: {fb.comment or 'no comment'}"
        message = (f"{message} | " if message else "") + quote
        message = message[:500]
        _mark(db, fb.id, "escalated")
    if not message:
        return jsonify({"detail": "Write a message first"}), 422
    db.add(TeamNote(from_id=g.current_user.id, feedback_id=feedback_id, message=message, urgent=urgent))
    for (admin_id,) in db.query(models.User.id).filter(models.User.is_admin.is_(True)).all():
        if admin_id != g.current_user.id:
            _notify(db, admin_id, "Urgent from your team" if urgent else "Note from your team",
                    f"{g.current_user.full_name}: {message[:120]}", "/admin/feedback")
    record(db, g.current_user.id, "sent_to_admins", message[:120])
    db.commit()
    return jsonify({"success": True})


@admin_bp.get("/community/notes")
@require_auth
@require_admin
def team_notes():
    db = g.db
    query = db.query(TeamNote)
    if not g.current_user.is_admin:
        query = query.filter(TeamNote.from_id == g.current_user.id)
    rows = query.order_by(TeamNote.done.asc(), TeamNote.urgent.desc(), TeamNote.id.desc()).limit(60).all()
    people = _users(db, [r.from_id for r in rows] + [r.replied_by for r in rows])
    return jsonify({"notes": [{
        "id": r.id, "message": r.message, "urgent": bool(r.urgent), "done": bool(r.done), "reply": r.reply,
        "from": people[r.from_id].full_name if r.from_id in people else "Team",
        "replied_by": people[r.replied_by].full_name if r.replied_by in people else None,
        "created_at": _z(r.created_at),
    } for r in rows]})


@admin_bp.post("/community/notes/<int:note_id>/reply")
@require_auth
@require_admin
def team_note_reply(note_id):
    if not g.current_user.is_admin:
        return jsonify({"detail": "Only an admin can reply"}), 403
    db = g.db
    note = db.query(TeamNote).filter(TeamNote.id == note_id).first()
    if not note:
        return jsonify({"detail": "Note not found"}), 404
    reply = str((request.get_json(silent=True) or {}).get("reply") or "").strip()[:500]
    note.done = True
    note.reply = reply or note.reply
    note.replied_by = g.current_user.id
    if note.from_id != g.current_user.id:
        _notify(db, note.from_id, "An admin answered your note", (reply or "Marked as done")[:200], "/staff/community")
    db.commit()
    return jsonify({"success": True})


# ---------- polls ----------

def live_poll(db, user_id):
    poll = db.query(Poll).filter(Poll.active.is_(True), Poll.expires_at > datetime.utcnow()).order_by(Poll.id.desc()).first()
    if not poll:
        return None
    counts = dict(db.query(PollVote.choice, func.count(PollVote.user_id))
                  .filter(PollVote.poll_id == poll.id).group_by(PollVote.choice).all())
    mine = db.query(PollVote.choice).filter(PollVote.poll_id == poll.id, PollVote.user_id == user_id).first()
    return {"id": poll.id, "question": poll.question, "options": poll.options,
            "votes": [counts.get(i, 0) for i in range(len(poll.options))],
            "mine": mine[0] if mine else None, "ends_at": _z(poll.expires_at)}


@community_bp.post("/poll/<int:poll_id>/vote")
@require_auth
def vote(poll_id):
    db = g.db
    me = g.current_user.id
    poll = db.query(Poll).filter(Poll.id == poll_id, Poll.active.is_(True), Poll.expires_at > datetime.utcnow()).first()
    if not poll:
        return jsonify({"detail": "This poll has ended"}), 404
    choice = (request.get_json(silent=True) or {}).get("choice")
    if not isinstance(choice, int) or not 0 <= choice < len(poll.options):
        return jsonify({"detail": "Choose an option"}), 422
    if not db.query(PollVote).filter(PollVote.poll_id == poll.id, PollVote.user_id == me).first():
        db.add(PollVote(poll_id=poll.id, user_id=me, choice=choice))
        db.commit()
    return jsonify({"poll": live_poll(db, me)})


@admin_bp.post("/community/poll")
@require_auth
@require_admin
def poll_start():
    db = g.db
    data = request.get_json(silent=True) or {}
    question = str(data.get("question") or "").strip()[:150]
    raw = data.get("options") if isinstance(data.get("options"), list) else []
    options = [str(o).strip()[:60] for o in raw if str(o).strip()][:4]
    days = data.get("days")
    if not question or len(options) < 2:
        return jsonify({"detail": "Write a question and at least two options"}), 422
    if days not in (1, 3, 7, 14):
        return jsonify({"detail": "Choose how long"}), 422
    db.query(Poll).filter(Poll.active.is_(True)).update({Poll.active: False}, synchronize_session=False)
    db.add(Poll(question=question, options=options, created_by=g.current_user.id,
                expires_at=datetime.utcnow() + timedelta(days=days)))
    record(db, g.current_user.id, "poll_started", question[:120])
    db.commit()
    return jsonify({"success": True})


@admin_bp.delete("/community/poll")
@require_auth
@require_admin
def poll_end():
    g.db.query(Poll).filter(Poll.active.is_(True)).update({Poll.active: False}, synchronize_session=False)
    record(g.db, g.current_user.id, "poll_ended", "")
    g.db.commit()
    return jsonify({"success": True})
