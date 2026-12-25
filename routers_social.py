"""Post views, comment likes, comment replies and single post pages."""
from flask import request, jsonify, g
from sqlalchemy import Column, Integer, func

import models
from auth import require_auth
from routers_blocks import is_blocked_either_way
from routers_network import network_bp, _comment_to_dict, _serialize_posts


class PostView(models.Base):
    __tablename__ = "post_views"
    post_id = Column(Integer, primary_key=True, autoincrement=False)
    user_id = Column(Integer, primary_key=True, autoincrement=False)


class CommentLike(models.Base):
    __tablename__ = "comment_likes"
    comment_id = Column(Integer, primary_key=True, autoincrement=False)
    user_id = Column(Integer, primary_key=True, autoincrement=False)


class CommentReply(models.Base):
    __tablename__ = "comment_replies"
    comment_id = Column(Integer, primary_key=True, autoincrement=False)
    parent_id = Column(Integer, nullable=False, index=True)


_ready = False


def ready(db):
    """Creates the new tables the first time they are needed."""
    global _ready
    if _ready:
        return
    for model in (PostView, CommentLike, CommentReply):
        model.__table__.create(bind=db.get_bind(), checkfirst=True)
    _ready = True


def view_counts(db, ids):
    """People who saw each post. Anyone who liked or commented has seen it."""
    if not ids:
        return {}
    seen = db.query(PostView.post_id.label("p"), PostView.user_id.label("u")).filter(PostView.post_id.in_(ids))
    liked = db.query(models.PostLike.post_id, models.PostLike.user_id).filter(models.PostLike.post_id.in_(ids))
    commented = db.query(models.PostComment.post_id, models.PostComment.author_id).filter(models.PostComment.post_id.in_(ids))
    people = seen.union(liked, commented).subquery()
    return dict(db.query(people.c.p, func.count()).group_by(people.c.p).all())


def add_views(db, posts):
    for p in posts:
        p["view_count"] = 0
    try:
        ready(db)
        counts = view_counts(db, [p["id"] for p in posts])
        for p in posts:
            p["view_count"] = counts.get(p["id"], 0)
    except Exception as e:  # never break the feed because of view counts
        db.rollback()
        print("views:", e)


@network_bp.post("/posts/views")
@require_auth
def record_views():
    db = g.db
    me = g.current_user.id
    raw = (request.get_json(silent=True) or {}).get("ids") or []
    ids = {i for i in raw[:50] if isinstance(i, int)}
    ready(db)
    if ids:
        seen = {r[0] for r in db.query(PostView.post_id).filter(PostView.user_id == me, PostView.post_id.in_(ids)).all()}
        real = {r[0] for r in db.query(models.Post.id).filter(models.Post.id.in_(ids)).all()}
        for post_id in real - seen:
            db.add(PostView(post_id=post_id, user_id=me))
        try:
            db.commit()
        except Exception:  # the same view arrived twice
            db.rollback()
    return jsonify({"success": True, "views": view_counts(db, list(ids))})


@network_bp.get("/posts/<int:post_id>")
@require_auth
def get_one_post(post_id):
    db = g.db
    me = g.current_user.id
    post = db.query(models.Post).filter(models.Post.id == post_id).first()
    if not post or (post.author_id != me and is_blocked_either_way(db, me, post.author_id)):
        return jsonify({"detail": "Post not found"}), 404
    author = db.query(models.User).filter(models.User.id == post.author_id).first()
    found = _serialize_posts(db, [post], {post.author_id: author}, me)
    if not found:
        return jsonify({"detail": "Post not found"}), 404
    return jsonify({"post": found[0]})


@network_bp.get("/posts/<int:post_id>/thread")
@require_auth
def get_thread(post_id):
    db = g.db
    me = g.current_user.id
    ready(db)
    rows = (db.query(models.PostComment).filter(models.PostComment.post_id == post_id)
            .order_by(models.PostComment.id.asc()).limit(500).all())
    ids = [c.id for c in rows]
    authors = {u.id: u for u in db.query(models.User).filter(models.User.id.in_({c.author_id for c in rows})).all()} if rows else {}
    likes, liked, parents = {}, set(), {}
    if ids:
        likes = dict(db.query(CommentLike.comment_id, func.count(CommentLike.user_id))
                     .filter(CommentLike.comment_id.in_(ids)).group_by(CommentLike.comment_id).all())
        liked = {r[0] for r in db.query(CommentLike.comment_id)
                 .filter(CommentLike.comment_id.in_(ids), CommentLike.user_id == me).all()}
        parents = {r.comment_id: r.parent_id for r in db.query(CommentReply).filter(CommentReply.comment_id.in_(ids)).all()}
    return jsonify({"comments": [
        {**_comment_to_dict(c, authors[c.author_id]), "parent_id": parents.get(c.id),
         "like_count": likes.get(c.id, 0), "liked": c.id in liked}
        for c in rows if c.author_id in authors
    ]})


@network_bp.post("/posts/<int:post_id>/thread")
@require_auth
def add_to_thread(post_id):
    db = g.db
    me = g.current_user
    ready(db)
    post = db.query(models.Post).filter(models.Post.id == post_id).first()
    if not post:
        return jsonify({"detail": "Post not found"}), 404
    if post.author_id != me.id and is_blocked_either_way(db, me.id, post.author_id):
        return jsonify({"detail": "You can't comment on this post"}), 403
    data = request.get_json(silent=True) or {}
    content = str(data.get("content") or "").strip()
    if not content:
        return jsonify({"detail": "Comment can't be empty"}), 422
    if len(content) > 1000:
        return jsonify({"detail": "Comment is too long"}), 422

    parent = None
    if isinstance(data.get("parent_id"), int):
        parent = db.query(models.PostComment).filter(
            models.PostComment.id == data["parent_id"], models.PostComment.post_id == post_id).first()
        if not parent:
            return jsonify({"detail": "That comment is gone"}), 404

    comment = models.PostComment(post_id=post_id, author_id=me.id, content=content)
    db.add(comment)
    db.flush()
    root = None
    if parent:
        # replies stay one level deep, under the first comment
        above = db.query(CommentReply).filter(CommentReply.comment_id == parent.id).first()
        root = above.parent_id if above else parent.id
        db.add(CommentReply(comment_id=comment.id, parent_id=root))

    def notify(user_id, title, verb):
        db.add(models.Notification(user_id=user_id, type="reply", title=title,
                                   body=f'{me.full_name} {verb}: "{content[:80]}"',
                                   link=f"/post/{post_id}", actor_id=me.id))

    if parent and parent.author_id != me.id:
        notify(parent.author_id, "New reply", "replied")
    if post.author_id != me.id and not (parent and parent.author_id == post.author_id):
        notify(post.author_id, "New comment", "commented")
    db.commit()
    db.refresh(comment)
    return jsonify({"success": True, "comment": {
        **_comment_to_dict(comment, me), "parent_id": root, "like_count": 0, "liked": False}})


@network_bp.post("/post-comments/<int:comment_id>/like")
@require_auth
def like_comment(comment_id):
    db = g.db
    me = g.current_user.id
    ready(db)
    if not db.query(models.PostComment.id).filter(models.PostComment.id == comment_id).first():
        return jsonify({"detail": "That comment is gone"}), 404
    want = bool((request.get_json(silent=True) or {}).get("liked"))
    mine = db.query(CommentLike).filter(CommentLike.comment_id == comment_id, CommentLike.user_id == me)
    if want and not mine.first():
        db.add(CommentLike(comment_id=comment_id, user_id=me))
    elif not want:
        mine.delete(synchronize_session=False)
    try:
        db.commit()
    except Exception:
        db.rollback()
    count = db.query(CommentLike).filter(CommentLike.comment_id == comment_id).count()
    return jsonify({"liked": want, "like_count": count})
