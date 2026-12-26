"""Community manager tools: welcome newcomers, spot quiet posts, pin, spotlight and set weekly topics."""
from datetime import datetime, timedelta

from flask import Blueprint, g, jsonify, request
from sqlalchemy import Boolean, Column, DateTime, Integer, String, func

import models
from activity import StaffAction, record
from auth import require_auth, require_admin
from routers_admin import admin_bp
from serializers import is_badge_verified

community_bp = Blueprint("community", __name__, url_prefix="/api/community")

WELCOME = "Welcome to CREET! Say hello on the feed and tell people what you do or what you need."


class CommunityItem(models.Base):
    __tablename__ = "community_items"
    id = Column(Integer, primary_key=True)
    kind = Column(String(12), nullable=False)  # pin | spotlight | prompt
    target_id = Column(Integer, nullable=True)  # post id or user id
    title = Column(String(100), nullable=True)
    body = Column(String(300), nullable=True)
    active = Column(Boolean, default=True)
    created_by = Column(Integer, nullable=False)
    expires_at = Column(DateTime, nullable=True)
    created_at = Column(DateTime, server_default=func.now())


def _z(value):
    return value.isoformat() + "Z" if value else None


def _person(u):
    return {"id": u.id, "username": u.username, "full_name": u.full_name, "avatar": u.avatar,
            "role": u.role, "verified": is_badge_verified(u)}


def _users(db, ids):
    ids = {i for i in ids if i}
    if not ids:
        return {}
    return {u.id: u for u in db.query(models.User).filter(models.User.id.in_(ids)).all()}


def _live(db):
    """The current pin, spotlight and topic."""
    now = datetime.utcnow()
    rows = (db.query(CommunityItem).filter(CommunityItem.active.is_(True))
            .order_by(CommunityItem.id.desc()).all())
    found = {}
    for row in rows:
        if row.kind not in found and (not row.expires_at or row.expires_at > now):
            found[row.kind] = row
    out = {"pinned": None, "spotlight": None, "prompt": None}
    pin, star, prompt = found.get("pin"), found.get("spotlight"), found.get("prompt")
    if pin:
        post = db.query(models.Post).filter(models.Post.id == pin.target_id).first()
        if post:
            author = _users(db, [post.author_id]).get(post.author_id)
            if author:
                out["pinned"] = {"post_id": post.id, "content": (post.content or "")[:240], "author": _person(author)}
    if star:
        u = _users(db, [star.target_id]).get(star.target_id)
        if u and u.account_status != "suspended":
            out["spotlight"] = {"user": _person(u), "note": star.body or ""}
    if prompt:
        out["prompt"] = {"title": prompt.title, "body": prompt.body or "", "ends_at": _z(prompt.expires_at)}
    return out


@community_bp.get("")
@require_auth
def community_now():
    from routers_team_inbox import live_poll
    return jsonify(dict(_live(g.db), poll=live_poll(g.db, g.current_user.id)))


def _count_by_author(db, model, since):
    return dict(db.query(model.author_id, func.count(model.id))
                .filter(model.created_at >= since).group_by(model.author_id).all())


def _poll_now(db):
    from routers_team_inbox import live_poll
    return live_poll(db, g.current_user.id)


@admin_bp.get("/community/overview")
@require_auth
@require_admin
def community_overview():
    db, U, P, C = g.db, models.User, models.Post, models.PostComment
    now = datetime.utcnow()
    week = now - timedelta(days=7)
    day = (now + timedelta(hours=1)).replace(hour=0, minute=0, second=0, microsecond=0) - timedelta(hours=1)

    newcomers = (db.query(U).filter(U.created_at >= week, U.is_admin.isnot(True))
                 .order_by(U.id.desc()).limit(50).all())
    ids = [u.id for u in newcomers]
    welcomed, posted = set(), set()
    if ids:
        welcomed = {r[0] for r in db.query(StaffAction.target_id)
                    .filter(StaffAction.action == "welcomed", StaffAction.target_id.in_(ids)).all()}
        posted = {r[0] for r in db.query(P.author_id).filter(P.author_id.in_(ids)).all()}

    recent = db.query(P).filter(P.created_at >= week).order_by(P.id.desc()).limit(200).all()
    answered = set()
    if recent:
        answered = {r[0] for r in db.query(C.post_id).filter(C.post_id.in_([p.id for p in recent])).all()}
    quiet = [p for p in recent if p.id not in answered][:20]

    posts = _count_by_author(db, P, week)
    comments = _count_by_author(db, C, week)
    scores = {i: posts.get(i, 0) * 3 + comments.get(i, 0) for i in set(posts) | set(comments)}
    best = sorted(scores, key=scores.get, reverse=True)[:10]
    people = _users(db, best + [p.author_id for p in quiet])

    return jsonify({
        "stats": {
            "new_members": db.query(func.count(U.id)).filter(U.created_at >= week).scalar() or 0,
            "posts_today": db.query(func.count(P.id)).filter(P.created_at >= day).scalar() or 0,
            "comments_today": db.query(func.count(C.id)).filter(C.created_at >= day).scalar() or 0,
            "active_members": len(scores),
        },
        "newcomers": [dict(_person(u), joined=_z(u.created_at), welcomed=u.id in welcomed, posted=u.id in posted)
                      for u in newcomers],
        "quiet_posts": [{"id": p.id, "content": (p.content or "Photo or video")[:200], "created_at": _z(p.created_at),
                         "author": _person(people[p.author_id])} for p in quiet if p.author_id in people],
        "top_members": [dict(_person(people[i]), posts=posts.get(i, 0), comments=comments.get(i, 0))
                        for i in best if i in people],
        "live": dict(_live(db), poll=_poll_now(db)),
        "welcome_message": WELCOME,
    })


@admin_bp.post("/community/welcome")
@require_auth
@require_admin
def community_welcome():
    db, U = g.db, models.User
    data = request.get_json(silent=True) or {}
    message = str(data.get("message") or "").strip()[:250] or WELCOME
    try:
        ids = [int(i) for i in (data.get("user_ids") or [])][:50]
    except (TypeError, ValueError):
        return jsonify({"detail": "Choose who to welcome"}), 422
    if not ids:
        return jsonify({"detail": "Choose who to welcome"}), 422
    week = datetime.utcnow() - timedelta(days=8)
    users = db.query(U).filter(U.id.in_(ids), U.created_at >= week).all()
    done = {r[0] for r in db.query(StaffAction.target_id)
            .filter(StaffAction.action == "welcomed", StaffAction.target_id.in_(ids)).all()}
    sent = 0
    for u in users:
        if u.id in done:
            continue
        db.add(models.Notification(user_id=u.id, type="system", title="Welcome to CREET", body=message, link="/feed"))
        record(db, g.current_user.id, "welcomed", f"@{u.username}", u.id)
        sent += 1
    db.commit()
    return jsonify({"sent": sent})


def _replace(db, kind, **fields):
    db.query(CommunityItem).filter(CommunityItem.kind == kind, CommunityItem.active.is_(True)).update(
        {CommunityItem.active: False}, synchronize_session=False)
    db.add(CommunityItem(kind=kind, created_by=g.current_user.id, **fields))


@admin_bp.post("/community/pin")
@require_auth
@require_admin
def community_pin():
    db = g.db
    post_id = (request.get_json(silent=True) or {}).get("post_id")
    post = db.query(models.Post).filter(models.Post.id == post_id).first() if isinstance(post_id, int) else None
    if not post:
        return jsonify({"detail": "Post not found"}), 404
    _replace(db, "pin", target_id=post.id)
    record(db, g.current_user.id, "post_pinned", (post.content or "")[:80], post.author_id)
    db.commit()
    return jsonify({"success": True})


@admin_bp.post("/community/spotlight")
@require_auth
@require_admin
def community_spotlight():
    db = g.db
    data = request.get_json(silent=True) or {}
    username = str(data.get("username") or "").strip().lstrip("@").lower()
    note = str(data.get("note") or "").strip()[:200]
    u = db.query(models.User).filter(func.lower(models.User.username) == username).first()
    if not u:
        return jsonify({"detail": "No user with that username"}), 404
    _replace(db, "spotlight", target_id=u.id, body=note, expires_at=datetime.utcnow() + timedelta(days=7))
    db.add(models.Notification(user_id=u.id, type="system", title="You're in the spotlight",
                               body="CREET is featuring you on the feed this week.", link="/feed"))
    record(db, g.current_user.id, "spotlight", f"@{u.username}", u.id)
    db.commit()
    return jsonify({"success": True})


@admin_bp.post("/community/prompt")
@require_auth
@require_admin
def community_prompt():
    db = g.db
    data = request.get_json(silent=True) or {}
    title = str(data.get("title") or "").strip()[:100]
    body = str(data.get("body") or "").strip()[:300]
    days = data.get("days")
    if not title:
        return jsonify({"detail": "Give the topic a title"}), 422
    if days not in (1, 3, 7, 14):
        return jsonify({"detail": "Choose how long"}), 422
    _replace(db, "prompt", title=title, body=body, expires_at=datetime.utcnow() + timedelta(days=days))
    record(db, g.current_user.id, "topic_started", title)
    db.commit()
    return jsonify({"success": True})


@admin_bp.delete("/community/live/<kind>")
@require_auth
@require_admin
def community_remove(kind):
    name = {"pinned": "pin", "spotlight": "spotlight", "prompt": "prompt"}.get(kind)
    if not name:
        return jsonify({"detail": "Unknown item"}), 404
    g.db.query(CommunityItem).filter(CommunityItem.kind == name).update(
        {CommunityItem.active: False}, synchronize_session=False)
    record(g.db, g.current_user.id, "community_removed", kind)
    g.db.commit()
    return jsonify({"success": True})
