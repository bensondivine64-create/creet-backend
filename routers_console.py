"""Numbers and controls for the App management console (admins and app management staff)."""
import time
from datetime import datetime, timedelta

from flask import g, jsonify, request
from sqlalchemy import func, or_

import models
from activity import StaffAction, record
from auth import require_auth, require_admin
from routers_admin import admin_bp
from serializers import is_badge_verified

DURATIONS = {"1h": 1, "6h": 6, "24h": 24, "7d": 168, "30d": 720, "forever": None}
ONLINE_SECONDS = 180
_cache = {"at": 0, "data": None}


def _z(value):
    return value.isoformat() + "Z" if value else None


def _today():
    """Midnight in Nigeria (UTC+1), written as UTC."""
    local = datetime.utcnow() + timedelta(hours=1)
    return local.replace(hour=0, minute=0, second=0, microsecond=0) - timedelta(hours=1)


def _count(db, model, *where):
    return db.query(func.count(model.id)).filter(*where).scalar() or 0


def _per_day(db, model, start):
    days = [0] * 14
    for (made,) in db.query(model.created_at).filter(model.created_at >= start).all():
        i = (made - start).days
        if 0 <= i < 14:
            days[i] += 1
    return days


def _people(db, ids):
    ids = {i for i in ids if i}
    if not ids:
        return {}
    return {u.id: u for u in db.query(models.User).filter(models.User.id.in_(ids)).all()}


def _suspended():
    U = models.User
    return (U.account_status == "suspended") & or_(U.suspension_until.is_(None), U.suspension_until > datetime.utcnow())


@admin_bp.get("/console/overview")
@require_auth
@require_admin
def console_overview():
    if _cache["data"] and time.time() - _cache["at"] < 20:
        return jsonify(_cache["data"])
    db, U = g.db, models.User
    today = _today()
    start = today - timedelta(days=13)
    now = datetime.utcnow()
    signups = _per_day(db, U, start)
    posts = _per_day(db, models.Post, start)
    messages = _per_day(db, models.Message, start)
    listings = _per_day(db, models.Listing, start)
    labels = [(start + timedelta(days=i, hours=1)).strftime("%d %b") for i in range(14)]
    data = {
        "users": _count(db, U),
        "new_today": signups[-1],
        "new_week": sum(signups[-7:]),
        "previous_week": sum(signups[:7]),
        "online": _count(db, U, U.last_active >= now - timedelta(seconds=ONLINE_SECONDS)),
        "active_today": _count(db, U, U.last_active >= today),
        "active_week": _count(db, U, U.last_active >= today - timedelta(days=6)),
        "verified": _count(db, U, U.is_verified.is_(True)),
        "premium": _count(db, U, U.is_premium.is_(True)),
        "suspended": _count(db, U, _suspended()),
        "unconfirmed": _count(db, U, U.email_confirmed.is_(False)),
        "posts": _count(db, models.Post),
        "listings": _count(db, models.Listing),
        "messages": _count(db, models.Message),
        "pending_reports": _count(db, models.Report, models.Report.status == "pending"),
        "support_open": _count(db, models.SupportTicket, models.SupportTicket.status != "resolved"),
        "roles": {str(k): v for k, v in db.query(U.role, func.count(U.id)).group_by(U.role).all()},
        "countries": [{"name": c, "count": n} for c, n in db.query(U.country, func.count(U.id))
                      .filter(U.country.isnot(None)).group_by(U.country)
                      .order_by(func.count(U.id).desc()).limit(5).all()],
        "series": {"labels": labels, "signups": signups, "posts": posts, "messages": messages, "listings": listings},
        "updated_at": _z(now),
    }
    _cache.update(at=time.time(), data=data)
    return jsonify(data)


def _row(u):
    now = datetime.utcnow()
    suspended = u.account_status == "suspended" and (not u.suspension_until or u.suspension_until > now)
    return {
        "id": u.id, "username": u.username, "full_name": u.full_name, "email": u.email, "avatar": u.avatar,
        "role": u.role, "is_admin": bool(u.is_admin), "is_verified": bool(u.is_verified),
        "badge": is_badge_verified(u), "premium": bool(u.is_premium), "suspended": suspended,
        "until": _z(u.suspension_until) if suspended else None,
        "online": bool(u.last_active and (now - u.last_active).total_seconds() < ONLINE_SECONDS),
        "last_active": _z(u.last_active), "created_at": _z(u.created_at),
    }


@admin_bp.get("/console/users")
@require_auth
@require_admin
def console_users():
    db, U = g.db, models.User
    q = request.args.get("q", "").strip().lstrip("@")
    kind = request.args.get("filter", "all")
    offset = max(0, request.args.get("offset", 0, type=int))
    query = db.query(U)
    if q:
        like = f"%{q}%"
        query = query.filter(or_(U.full_name.ilike(like), U.username.ilike(like), U.email.ilike(like)))
    if kind in ("buyer", "freelancer", "vendor"):
        query = query.filter(U.role == kind)
    elif kind == "verified":
        query = query.filter(U.is_verified.is_(True))
    elif kind == "suspended":
        query = query.filter(_suspended())
    elif kind == "online":
        query = query.filter(U.last_active >= datetime.utcnow() - timedelta(seconds=ONLINE_SECONDS))
    elif kind == "new":
        query = query.filter(U.created_at >= _today() - timedelta(days=6))
    total = query.count()
    rows = query.order_by(U.id.desc()).offset(offset).limit(30).all()
    return jsonify({"users": [_row(u) for u in rows], "total": total})


def _history(db, rows):
    people = _people(db, [r.actor_id for r in rows])
    return [{"action": r.action, "detail": r.detail, "created_at": _z(r.created_at),
             "by": people[r.actor_id].full_name if r.actor_id in people else "Team"} for r in rows]


@admin_bp.get("/console/users/<int:user_id>")
@require_auth
@require_admin
def console_user(user_id):
    db = g.db
    u = db.query(models.User).filter(models.User.id == user_id).first()
    if not u:
        return jsonify({"detail": "User not found"}), 404
    StaffAction.__table__.create(bind=db.get_bind(), checkfirst=True)
    rows = db.query(StaffAction).filter(StaffAction.target_id == u.id).order_by(StaffAction.id.desc()).limit(10).all()
    data = _row(u)
    data.update({
        "reason": u.suspension_reason if data["suspended"] else None,
        "times_suspended": u.suspension_count or 0,
        "country": u.country, "phone": u.phone_number, "email_confirmed": bool(u.email_confirmed),
        "listings": _count(db, models.Listing, models.Listing.seller_id == u.id),
        "posts": _count(db, models.Post, models.Post.author_id == u.id),
        "reports": _count(db, models.Report, models.Report.target_type == "user", models.Report.target_id == u.id),
        "history": _history(db, rows),
    })
    return jsonify(data)


def _target(user_id):
    """The user to act on, or an error. Staff cannot act on admins or other staff."""
    from staff import role_of
    u = g.db.query(models.User).filter(models.User.id == user_id).first()
    if not u:
        return None, (jsonify({"detail": "User not found"}), 404)
    if u.id == g.current_user.id:
        return None, (jsonify({"detail": "You can't do this to your own account"}), 400)
    if u.is_admin:
        return None, (jsonify({"detail": "Admins can't be changed here"}), 403)
    if not g.current_user.is_admin and role_of(g.db, u.id):
        return None, (jsonify({"detail": "Only an admin can change a team member"}), 403)
    return u, None


@admin_bp.post("/console/users/<int:user_id>/badge")
@require_auth
@require_admin
def console_badge(user_id):
    u, error = _target(user_id)
    if error:
        return error
    on = bool((request.get_json(silent=True) or {}).get("on"))
    u.is_verified = on
    record(g.db, g.current_user.id, "badge_given" if on else "badge_removed", f"@{u.username}", u.id)
    if on:
        g.db.add(models.Notification(user_id=u.id, type="system", title="You're verified",
                                     body="Your account now has the CREET verification badge.", link="/profile"))
    g.db.commit()
    _cache["at"] = 0
    return jsonify(_row(u))


@admin_bp.post("/console/users/<int:user_id>/suspend")
@require_auth
@require_admin
def console_suspend(user_id):
    u, error = _target(user_id)
    if error:
        return error
    data = request.get_json(silent=True) or {}
    duration = data.get("duration")
    reason = str(data.get("reason") or "").strip()[:200]
    if duration not in DURATIONS:
        return jsonify({"detail": "Choose how long"}), 422
    if not reason:
        return jsonify({"detail": "Give a reason"}), 422
    hours = DURATIONS[duration]
    u.account_status = "suspended"
    u.suspension_type = "temporary" if hours else "serious"
    u.suspension_until = datetime.utcnow() + timedelta(hours=hours) if hours else None
    u.suspension_reason = reason
    u.suspension_count = (u.suspension_count or 0) + 1
    record(g.db, g.current_user.id, "suspended", f"@{u.username} ({duration}): {reason}", u.id)
    g.db.commit()
    _cache["at"] = 0
    return jsonify(_row(u))


@admin_bp.post("/console/users/<int:user_id>/unsuspend")
@require_auth
@require_admin
def console_unsuspend(user_id):
    u, error = _target(user_id)
    if error:
        return error
    u.account_status = "active"
    u.suspension_type = None
    u.suspension_until = None
    record(g.db, g.current_user.id, "restored", f"@{u.username}", u.id)
    g.db.commit()
    _cache["at"] = 0
    return jsonify(_row(u))


COMMENTS = {"post": models.PostComment, "listing": models.Comment}


@admin_bp.get("/console/comments")
@require_auth
@require_admin
def console_comments():
    db = g.db
    rows = []
    for kind, model in COMMENTS.items():
        rows += [(kind, c) for c in db.query(model).order_by(model.id.desc()).limit(40).all()]
    rows.sort(key=lambda r: r[1].created_at or datetime.min, reverse=True)
    people = _people(db, [c.author_id for _, c in rows])
    return jsonify({"comments": [{
        "id": c.id, "kind": kind, "content": c.content, "created_at": _z(c.created_at),
        "parent_id": c.post_id if kind == "post" else c.listing_id,
        "author": people[c.author_id].username if c.author_id in people else "deleted",
        "author_id": c.author_id,
    } for kind, c in rows[:50]]})


@admin_bp.delete("/console/comments/<kind>/<int:comment_id>")
@require_auth
@require_admin
def console_delete_comment(kind, comment_id):
    model = COMMENTS.get(kind)
    c = g.db.query(model).filter(model.id == comment_id).first() if model else None
    if not c:
        return jsonify({"detail": "Comment not found"}), 404
    record(g.db, g.current_user.id, "comment_deleted", c.content, c.author_id)
    g.db.delete(c)
    g.db.commit()
    return jsonify({"success": True})


@admin_bp.get("/console/activity")
@require_auth
@require_admin
def console_activity():
    db = g.db
    kind = request.args.get("type", "all")
    events = []

    def add(type_, text, when, user_id=None):
        events.append({"type": type_, "text": text, "created_at": _z(when), "user_id": user_id})

    if kind in ("all", "users"):
        for u in db.query(models.User).order_by(models.User.id.desc()).limit(30).all():
            add("users", f"{u.full_name} joined as {u.role}", u.created_at, u.id)
    if kind in ("all", "content"):
        posts = db.query(models.Post).order_by(models.Post.id.desc()).limit(30).all()
        listings = db.query(models.Listing).order_by(models.Listing.id.desc()).limit(30).all()
        people = _people(db, [p.author_id for p in posts] + [l.seller_id for l in listings])
        for p in posts:
            name = people[p.author_id].full_name if p.author_id in people else "Someone"
            add("content", f"{name} posted: {(p.content or 'a photo or video')[:80]}", p.created_at, p.author_id)
        for l in listings:
            name = people[l.seller_id].full_name if l.seller_id in people else "Someone"
            add("content", f"{name} added a {l.kind}: {l.title[:80]}", l.created_at, l.seller_id)
    if kind in ("all", "reports"):
        for r in db.query(models.Report).order_by(models.Report.id.desc()).limit(30).all():
            add("reports", f"Report on a {r.target_type}: {r.reason}", r.created_at)
    if kind in ("all", "team"):
        StaffAction.__table__.create(bind=db.get_bind(), checkfirst=True)
        rows = db.query(StaffAction).order_by(StaffAction.id.desc()).limit(40).all()
        for r, h in zip(rows, _history(db, rows)):
            add("team", f"{h['by']}: {r.action.replace('_', ' ')} {r.detail or ''}", r.created_at, r.target_id)
    events.sort(key=lambda e: e["created_at"] or "", reverse=True)
    return jsonify({"events": events[:60]})
