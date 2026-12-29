"""Feed posts that anyone (and search engines) may read, with an opt out."""
from flask import Blueprint, jsonify, g, request
from sqlalchemy import Column, Integer

import models
from auth import require_auth
from database import engine, SessionLocal

public_bp = Blueprint("public", __name__, url_prefix="/api/public")


class PostSearchOptOut(models.Base):
    __tablename__ = "post_search_opt_outs"
    user_id = Column(Integer, primary_key=True, autoincrement=False)


PostSearchOptOut.__table__.create(bind=engine, checkfirst=True)


def _visible(db):
    hidden = db.query(PostSearchOptOut.user_id)
    return (
        db.query(models.Post, models.User)
        .join(models.User, models.User.id == models.Post.author_id)
        .filter(
            models.User.account_status == "active",
            models.User.email_confirmed == True,  # noqa: E712
            ~models.User.id.in_(hidden),
        )
    )


def _public(post, author):
    # only what a search engine needs; no likes, emails or ids of people
    return {
        "id": post.id,
        "content": post.content,
        "image_url": post.image_url,
        "created_at": post.created_at.isoformat() + "Z" if post.created_at else None,
        "author": {"username": author.username, "full_name": author.full_name},
    }


@public_bp.get("/posts")
def public_posts():
    limit = max(1, min(request.args.get("limit", 30, type=int), 500))
    db = SessionLocal()
    try:
        rows = _visible(db).order_by(models.Post.created_at.desc()).limit(limit).all()
        return jsonify({"posts": [_public(p, u) for p, u in rows]})
    finally:
        db.close()


@public_bp.get("/posts/<int:post_id>")
def public_post(post_id):
    db = SessionLocal()
    try:
        row = _visible(db).filter(models.Post.id == post_id).first()
        if not row:
            return jsonify({"detail": "Post not found"}), 404
        return jsonify(_public(*row))
    finally:
        db.close()


@public_bp.get("/search-visibility")
@require_auth
def get_visibility():
    row = g.db.query(PostSearchOptOut).filter(PostSearchOptOut.user_id == g.current_user.id).first()
    return jsonify({"visible": row is None})


@public_bp.post("/search-visibility")
@require_auth
def set_visibility():
    visible = bool((request.get_json(force=True) or {}).get("visible"))
    query = g.db.query(PostSearchOptOut).filter(PostSearchOptOut.user_id == g.current_user.id)
    if visible:
        query.delete(synchronize_session=False)
    elif not query.first():
        g.db.add(PostSearchOptOut(user_id=g.current_user.id))
    g.db.commit()
    return jsonify({"visible": visible})


@public_bp.get("/index")
def public_index():
    """Every person and live listing, so search engines can find all of them."""
    db = SessionLocal()
    try:
        people = (
            db.query(models.User.username, models.User.full_name, models.User.role, models.User.location)
            .filter(
                models.User.account_status == "active",
                models.User.email_confirmed == True,  # noqa: E712
                models.User.profile_completed == True,  # noqa: E712
            )
            .order_by(models.User.full_name)
            .limit(20000)
            .all()
        )
        listings = (
            db.query(models.Listing.id, models.Listing.created_at)
            .join(models.User, models.User.id == models.Listing.seller_id)
            .filter(models.Listing.status == "active", models.User.account_status == "active")
            .order_by(models.Listing.created_at.desc())
            .limit(20000)
            .all()
        )
        return jsonify({
            "people": [{"username": u, "full_name": n, "role": r, "location": loc} for u, n, r, loc in people],
            "listings": [{"id": i, "created_at": c.isoformat() + "Z" if c else None} for i, c in listings],
        })
    finally:
        db.close()
