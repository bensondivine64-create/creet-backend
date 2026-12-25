"""Online users, growth numbers and post moderation for the admin area."""
from datetime import datetime, timedelta

from flask import jsonify, g, request
from sqlalchemy import func

import models
from activity import record
from auth import require_auth, require_admin
from routers_admin import admin_bp

ONLINE_SECONDS = 180


def _utc(value):
    return value.isoformat() + "Z" if value else None


def _today_start():
    """Midnight in Nigeria (UTC+1), written as UTC."""
    local = datetime.utcnow() + timedelta(hours=1)
    return local.replace(hour=0, minute=0, second=0, microsecond=0) - timedelta(hours=1)


@admin_bp.post("/ping")
@require_auth
def ping():
    g.db.query(models.User).filter(models.User.id == g.current_user.id).update(
        {models.User.last_active: datetime.utcnow()}, synchronize_session=False)
    g.db.commit()
    return jsonify({"success": True})


@admin_bp.get("/online")
@require_auth
@require_admin
def online_users():
    User = models.User
    since = datetime.utcnow() - timedelta(seconds=ONLINE_SECONDS)
    online = g.db.query(User).filter(User.last_active >= since).order_by(User.last_active.desc()).limit(200).all()
    recent = (g.db.query(User).filter(User.last_active < since, User.last_active >= _today_start())
              .order_by(User.last_active.desc()).limit(100).all())

    def row(u):
        return {"id": u.id, "username": u.username, "full_name": u.full_name, "avatar": u.avatar,
                "role": u.role, "last_active": _utc(u.last_active), "hidden": bool(u.hide_online_status)}

    return jsonify({
        "online_count": g.db.query(func.count(User.id)).filter(User.last_active >= since).scalar() or 0,
        "today_count": g.db.query(func.count(User.id)).filter(User.last_active >= _today_start()).scalar() or 0,
        "online": [row(u) for u in online],
        "recent": [row(u) for u in recent],
    })


@admin_bp.get("/insights")
@require_auth
@require_admin
def insights():
    db = g.db
    today = _today_start()
    week = today - timedelta(days=6)

    def count(model, *where):
        return db.query(func.count(model.id)).filter(*where).scalar() or 0

    days = [0] * 7
    for (made,) in db.query(models.User.created_at).filter(models.User.created_at >= week).all():
        index = (made - week).days
        if 0 <= index < 7:
            days[index] += 1
    roles = dict(db.query(models.User.role, func.count(models.User.id)).group_by(models.User.role).all())
    return jsonify({
        "users": count(models.User),
        "posts": count(models.Post),
        "messages": count(models.Message),
        "listings": count(models.Listing),
        "new_users_today": count(models.User, models.User.created_at >= today),
        "new_users_week": count(models.User, models.User.created_at >= week),
        "posts_today": count(models.Post, models.Post.created_at >= today),
        "messages_today": count(models.Message, models.Message.created_at >= today),
        "roles": {str(k): v for k, v in roles.items()},
        "signups": [{"day": (week + timedelta(days=i, hours=1)).strftime("%a"), "count": n} for i, n in enumerate(days)],
    })


@admin_bp.get("/posts")
@require_auth
@require_admin
def admin_posts():
    db = g.db
    search = request.args.get("search", "").strip()
    query = db.query(models.Post, models.User).join(models.User, models.User.id == models.Post.author_id)
    if search:
        like = f"%{search}%"
        query = query.filter(models.Post.content.ilike(like) | models.User.username.ilike(like)
                             | models.User.full_name.ilike(like))
    rows = query.order_by(models.Post.id.desc()).limit(50).all()
    return jsonify({"posts": [{
        "id": p.id, "content": p.content, "image_url": p.image_url, "video_url": p.video_url,
        "created_at": _utc(p.created_at), "full_name": u.full_name, "username": u.username,
    } for p, u in rows]})


@admin_bp.delete("/posts/<int:post_id>")
@require_auth
@require_admin
def admin_delete_post(post_id):
    db = g.db
    post = db.query(models.Post).filter(models.Post.id == post_id).first()
    if not post:
        return jsonify({"detail": "Post not found"}), 404
    db.query(models.PostLike).filter(models.PostLike.post_id == post.id).delete(synchronize_session=False)
    db.query(models.PostComment).filter(models.PostComment.post_id == post.id).delete(synchronize_session=False)
    record(db, g.current_user.id, "post_removed", post.content, post.author_id)
    db.delete(post)
    db.commit()
    return jsonify({"success": True})
