import os
from flask import Blueprint, request, jsonify, g, send_from_directory

import models
from feed_categories import post_in_category
from file_storage import save_upload, uploads_dir
from sqlalchemy import func
from database import SessionLocal
from auth import require_auth
from serializers import is_badge_verified
from routers_blocks import is_blocked_either_way
from cloud_storage import upload_image, upload_video, upload_file
from cache import cache_get, cache_set
from smart_search import rank

network_bp = Blueprint("network", __name__, url_prefix="/api")


def _post_to_dict(post, author, db=None, viewer_id=None, counts=None):
    like_count = 0
    comment_count = 0
    liked_by_me = False
    if counts is not None:
        like_count, comment_count, liked_by_me = counts
    elif db is not None:
        like_count = db.query(models.PostLike).filter(models.PostLike.post_id == post.id).count()
        comment_count = db.query(models.PostComment).filter(models.PostComment.post_id == post.id).count()
        if viewer_id:
            liked_by_me = (
                db.query(models.PostLike)
                .filter(models.PostLike.post_id == post.id, models.PostLike.user_id == viewer_id)
                .first() is not None
            )
    return {
        "id": post.id,
        "content": post.content,
        "image_url": post.image_url,
        "video_url": getattr(post, "video_url", None),
        "file_url": getattr(post, "file_url", None),
        "file_name": getattr(post, "file_name", None),
        "created_at": post.created_at.isoformat() if post.created_at else None,
        "like_count": like_count,
        "comment_count": comment_count,
        "liked_by_me": liked_by_me,
        "author": {
            "username": author.username,
            "full_name": author.full_name,
            "avatar": author.avatar,
            "role": author.role,
            "verified": is_badge_verified(author),
        },
    }


def _serialize_posts(db, posts, authors, viewer_id=None):
    if not posts:
        return []
    ids = [p.id for p in posts]
    like_counts = dict(
        db.query(models.PostLike.post_id, func.count(models.PostLike.id))
        .filter(models.PostLike.post_id.in_(ids)).group_by(models.PostLike.post_id).all()
    )
    comment_counts = dict(
        db.query(models.PostComment.post_id, func.count(models.PostComment.id))
        .filter(models.PostComment.post_id.in_(ids)).group_by(models.PostComment.post_id).all()
    )
    liked = set()
    if viewer_id:
        liked = {
            r[0] for r in db.query(models.PostLike.post_id)
            .filter(models.PostLike.post_id.in_(ids), models.PostLike.user_id == viewer_id).all()
        }
    out = []
    for p in posts:
        a = authors.get(p.author_id)
        if a:
            out.append(_post_to_dict(p, a, counts=(like_counts.get(p.id, 0), comment_counts.get(p.id, 0), p.id in liked)))
    from routers_social import add_views
    add_views(db, out)
    return out


@network_bp.post("/follow/<int:user_id>")
@require_auth
def follow_user(user_id):
    db = g.db
    me = g.current_user

    if user_id == me.id:
        return jsonify({"detail": "You can't follow yourself"}), 400

    target = db.query(models.User).filter(models.User.id == user_id).first()
    if not target:
        return jsonify({"detail": "User not found"}), 404

    if not is_badge_verified(target):
        return jsonify({"detail": "Only verified accounts can be followed"}), 403

    if is_blocked_either_way(db, me.id, user_id):
        return jsonify({"detail": "You can't follow this user"}), 403

    existing = (
        db.query(models.Follow)
        .filter(models.Follow.follower_id == me.id, models.Follow.followed_id == user_id)
        .first()
    )
    if existing:
        return jsonify({"success": True, "following": True})

    follow = models.Follow(follower_id=me.id, followed_id=user_id)
    db.add(follow)
    if not db.query(models.Notification).filter(models.Notification.user_id == user_id, models.Notification.actor_id == me.id, models.Notification.title == "New follower").first():
        db.add(models.Notification(user_id=user_id, type="system", title="New follower", body=f"{me.full_name} started following you", link=f"/u/{me.username}", actor_id=me.id))
    db.commit()
    return jsonify({"success": True, "following": True})


@network_bp.delete("/follow/<int:user_id>")
@require_auth
def unfollow_user(user_id):
    db = g.db
    me = g.current_user

    db.query(models.Follow).filter(
        models.Follow.follower_id == me.id, models.Follow.followed_id == user_id
    ).delete(synchronize_session=False)
    db.commit()
    return jsonify({"success": True, "following": False})


@network_bp.get("/follow/status/<int:user_id>")
@require_auth
def follow_status(user_id):
    db = g.db
    me = g.current_user

    following = (
        db.query(models.Follow)
        .filter(models.Follow.follower_id == me.id, models.Follow.followed_id == user_id)
        .first()
        is not None
    )
    follower_count = db.query(models.Follow).filter(models.Follow.followed_id == user_id).count()
    following_count = db.query(models.Follow).filter(models.Follow.follower_id == user_id).count()

    return jsonify({
        "following": following,
        "follower_count": follower_count,
        "following_count": following_count,
    })


ALLOWED_POST_IMAGE_EXTENSIONS = {"jpg", "jpeg", "png", "webp"}


def _allowed_post_image(filename):
    return "." in filename and filename.rsplit(".", 1)[1].lower() in ALLOWED_POST_IMAGE_EXTENSIONS


@network_bp.post("/posts/upload-image")
@require_auth
def upload_post_image():
    f = request.files.get("image")
    if not f or not f.filename:
        return jsonify({"detail": "No image provided"}), 422
    if not _allowed_post_image(f.filename):
        return jsonify({"detail": "Allowed formats: jpg, jpeg, png, webp"}), 422

    url = upload_image(f, folder="creet/posts")
    return jsonify({"url": url})


ALLOWED_POST_VIDEO_EXTENSIONS = {"mp4", "webm", "mov"}
MAX_POST_VIDEO_BYTES = 30 * 1024 * 1024


@network_bp.post("/posts/upload-video")
@require_auth
def upload_post_video():
    f = request.files.get("video")
    if not f or not f.filename:
        return jsonify({"detail": "No video provided"}), 422
    ext = f.filename.rsplit(".", 1)[-1].lower() if "." in f.filename else ""
    if ext not in ALLOWED_POST_VIDEO_EXTENSIONS:
        return jsonify({"detail": "Allowed formats: mp4, webm, mov"}), 422
    if request.content_length and request.content_length > MAX_POST_VIDEO_BYTES + 1024 * 1024:
        return jsonify({"detail": "Video must be under 30MB"}), 413
    url = upload_video(f, folder="creet/posts")
    return jsonify({"url": url})


ALLOWED_POST_FILE_EXTENSIONS = {"pdf", "doc", "docx", "xls", "xlsx", "ppt", "pptx", "txt", "csv", "zip"}
MAX_POST_FILE_BYTES = 15 * 1024 * 1024


@network_bp.get("/files/<path:filename>")
def serve_file(filename):
    resp = send_from_directory(
        uploads_dir(),
        filename,
        as_attachment=not filename.lower().endswith(".pdf"),
        download_name=filename.split("_", 1)[-1],
    )
    resp.headers["X-Content-Type-Options"] = "nosniff"
    resp.headers["Cache-Control"] = "public, max-age=86400"
    return resp


@network_bp.post("/posts/upload-file")
@require_auth
def upload_post_file():
    f = request.files.get("file")
    if not f or not f.filename:
        return jsonify({"detail": "No file provided"}), 422
    name = os.path.basename(f.filename)
    ext = name.rsplit(".", 1)[-1].lower() if "." in name else ""
    if ext not in ALLOWED_POST_FILE_EXTENSIONS:
        return jsonify({"detail": "Allowed files: PDF, Word, Excel, PowerPoint, TXT, CSV, ZIP"}), 422
    if request.content_length and request.content_length > MAX_POST_FILE_BYTES + 1024 * 1024:
        return jsonify({"detail": "File must be under 15MB"}), 413
    try:
        stored = save_upload(f, name)
    except ValueError as e:
        return jsonify({"detail": str(e)}), 413
    url = f"/api/files/{stored}"
    return jsonify({"url": url, "name": name[:200]})


@network_bp.post("/posts")
@require_auth
def create_post():
    db = g.db
    me = g.current_user
    data = request.get_json(force=True) or {}

    content = (data.get("content") or "").strip()
    if not content:
        return jsonify({"detail": "Post can't be empty"}), 422
    if len(content) > 2000:
        return jsonify({"detail": "Post is too long"}), 422

    image_url = data.get("image_url") or None
    video_url = data.get("video_url") or None
    file_url = data.get("file_url") or None
    if file_url and not (file_url.startswith("/api/files/") or file_url.startswith("https://res.cloudinary.com/")):
        file_url = None
    file_name = (data.get("file_name") or "")[:255] or None

    post = models.Post(author_id=me.id, content=content, image_url=image_url, video_url=video_url, file_url=file_url, file_name=file_name)
    db.add(post)
    db.commit()
    db.refresh(post)

    return jsonify({"success": True, "post": _post_to_dict(post, me, db=db, viewer_id=me.id)})


@network_bp.delete("/posts/<int:post_id>")
@require_auth
def delete_post(post_id):
    db = g.db
    me = g.current_user

    post = db.query(models.Post).filter(models.Post.id == post_id).first()
    if not post:
        return jsonify({"detail": "Post not found"}), 404
    if post.author_id != me.id:
        return jsonify({"detail": "You don't own this post"}), 403

    db.query(models.PostLike).filter(models.PostLike.post_id == post.id).delete(synchronize_session=False)
    db.query(models.PostComment).filter(models.PostComment.post_id == post.id).delete(synchronize_session=False)
    db.query(models.PostLike).filter(models.PostLike.post_id == post.id).delete(synchronize_session=False)
    db.query(models.PostComment).filter(models.PostComment.post_id == post.id).delete(synchronize_session=False)
    db.delete(post)
    db.commit()
    return jsonify({"success": True})


@network_bp.get("/posts/feed")
@require_auth
def get_network_feed():
    db = g.db
    me_id = g.current_user.id
    viewer_categories = set(g.current_user.categories or [])
    limit = min(int(request.args.get("limit", 20)), 50)
    offset = int(request.args.get("offset", 0))

    followed_ids = {
        row.followed_id
        for row in db.query(models.Follow.followed_id).filter(models.Follow.follower_id == me_id).all()
    }

    total = db.query(func.count(models.Post.id)).scalar() or 0
    category = request.args.get("category")
    candidates = db.query(models.Post).order_by(models.Post.created_at.desc()).limit(2000 if category else 300).all()
    author_ids = {p.author_id for p in candidates}
    authors = {
        u.id: u for u in db.query(models.User).filter(models.User.id.in_(author_ids)).all()
    } if author_ids else {}

    def score(post):
        author = authors.get(post.author_id)
        if not author:
            return (-1, post.created_at)
        is_followed = author.id in followed_ids
        category_match = bool(viewer_categories & set(author.categories or []))
        if is_followed and category_match:
            return (3, post.created_at)
        if is_followed:
            return (2, post.created_at)
        if category_match:
            return (1, post.created_at)
        return (0, post.created_at)

    if category:
        scored = [p for p in candidates if post_in_category(p, authors.get(p.author_id), category)]
        total = len(scored)
    else:
        scored = sorted(candidates, key=score, reverse=True)
    page = scored[offset:offset + limit]
    return jsonify({"posts": _serialize_posts(db, page, authors, me_id), "total": total})


@network_bp.get("/people/search")
@require_auth
def search_people():
    from sqlalchemy import or_
    db = g.db
    me = g.current_user
    q = (request.args.get("q") or "").strip()[:60]
    role = request.args.get("role") or ""
    limit = min(int(request.args.get("limit", 20)), 40)

    blocked = set()
    for b in db.query(models.Block).filter(or_(models.Block.blocker_id == me.id, models.Block.blocked_id == me.id)).all():
        blocked.add(b.blocked_id if b.blocker_id == me.id else b.blocker_id)

    query = db.query(models.User).filter(
        models.User.id != me.id,
        models.User.profile_completed == True,  # noqa: E712
    )
    if blocked:
        query = query.filter(models.User.id.notin_(blocked))
    if role in ("freelancer", "vendor", "buyer"):
        query = query.filter(models.User.role == role)
    if q:
        like = f"%{q}%"
        query = query.filter(or_(
            models.User.full_name.ilike(like),
            models.User.username.ilike(like),
            models.User.location.ilike(like),
            models.User.short_bio.ilike(like),
        ))
    rows = query.order_by(models.User.is_verified.desc(), models.User.created_at.desc()).limit(limit).all()
    return jsonify({"users": [{
        "id": u.id,
        "username": u.username,
        "full_name": u.full_name,
        "avatar": u.avatar,
        "role": u.role,
        "short_bio": u.short_bio,
        "location": u.location,
        "verified": is_badge_verified(u),
    } for u in rows]})


@network_bp.get("/who-to-follow")
@require_auth
def who_to_follow():
    db = g.db
    me = g.current_user
    limit = min(int(request.args.get("limit", 10)), 30)

    already_following = {
        row.followed_id
        for row in db.query(models.Follow.followed_id).filter(models.Follow.follower_id == me.id).all()
    }
    exclude_ids = already_following | {me.id}

    candidates = (
        db.query(models.User)
        .filter(
            models.User.id.notin_(exclude_ids) if exclude_ids else True,
            (models.User.is_verified == True) | (models.User.is_admin == True) | (models.User.is_premium == True),  # noqa: E712
        )
        .order_by(models.User.created_at.desc())
        .limit(limit)
        .all()
    )

    results = []
    for u in candidates:
        if not is_badge_verified(u):
            continue
        results.append({
            "id": u.id,
            "username": u.username,
            "full_name": u.full_name,
            "avatar": u.avatar,
            "role": u.role,
            "short_bio": u.short_bio,
            "verified": True,
        })

    return jsonify({"users": results})


@network_bp.post("/posts/<int:post_id>/like")
@require_auth
def like_post(post_id):
    db = g.db
    me = g.current_user

    post = db.query(models.Post).filter(models.Post.id == post_id).first()
    if not post:
        return jsonify({"detail": "Post not found"}), 404

    existing = (
        db.query(models.PostLike)
        .filter(models.PostLike.post_id == post_id, models.PostLike.user_id == me.id)
        .first()
    )
    if not existing:
        db.add(models.PostLike(post_id=post_id, user_id=me.id))
        if post.author_id != me.id:
            snippet = (post.content or "")[:60]
            like_body = f'{me.full_name} liked your post: "{snippet}"'
            already = (
                db.query(models.Notification)
                .filter(
                    models.Notification.user_id == post.author_id,
                    models.Notification.actor_id == me.id,
                    models.Notification.title == "New like",
                    models.Notification.body == like_body,
                )
                .first()
            )
            if not already:
                db.add(models.Notification(user_id=post.author_id, type="reply", title="New like", body=like_body, link="/feed", actor_id=me.id))
        db.commit()

    like_count = db.query(models.PostLike).filter(models.PostLike.post_id == post_id).count()
    return jsonify({"success": True, "liked": True, "like_count": like_count})


@network_bp.delete("/posts/<int:post_id>/like")
@require_auth
def unlike_post(post_id):
    db = g.db
    me = g.current_user

    db.query(models.PostLike).filter(
        models.PostLike.post_id == post_id, models.PostLike.user_id == me.id
    ).delete(synchronize_session=False)
    db.commit()

    like_count = db.query(models.PostLike).filter(models.PostLike.post_id == post_id).count()
    return jsonify({"success": True, "liked": False, "like_count": like_count})


def _comment_to_dict(c, author):
    return {
        "id": c.id,
        "content": c.content,
        "created_at": c.created_at.isoformat() if c.created_at else None,
        "author": {
            "username": author.username,
            "full_name": author.full_name,
            "avatar": author.avatar,
            "verified": is_badge_verified(author),
        },
    }


@network_bp.get("/posts/<int:post_id>/comments")
def get_post_comments(post_id):
    db = SessionLocal()
    try:
        rows = (
            db.query(models.PostComment)
            .filter(models.PostComment.post_id == post_id)
            .order_by(models.PostComment.created_at.asc())
            .all()
        )
        ids = {c.author_id for c in rows}
        authors = {u.id: u for u in db.query(models.User).filter(models.User.id.in_(ids)).all()} if ids else {}
        results = []
        for c in rows:
            author = authors.get(c.author_id)
            if author:
                results.append(_comment_to_dict(c, author))
        return jsonify({"comments": results})
    finally:
        db.close()


@network_bp.post("/posts/<int:post_id>/comments")
@require_auth
def add_post_comment(post_id):
    db = g.db
    me = g.current_user

    post = db.query(models.Post).filter(models.Post.id == post_id).first()
    if not post:
        return jsonify({"detail": "Post not found"}), 404

    data = request.get_json(force=True) or {}
    content = (data.get("content") or "").strip()
    if not content:
        return jsonify({"detail": "Comment can't be empty"}), 422
    if len(content) > 1000:
        return jsonify({"detail": "Comment is too long"}), 422

    comment = models.PostComment(post_id=post_id, author_id=me.id, content=content)
    db.add(comment)
    if post.author_id != me.id:
        db.add(models.Notification(user_id=post.author_id, type="reply", title="New comment", body=f'{me.full_name} commented: "{content[:80]}"', link="/feed", actor_id=me.id))
    db.commit()
    db.refresh(comment)

    return jsonify({"success": True, "comment": _comment_to_dict(comment, me)})


@network_bp.get("/posts/user/<string:username>")
def get_user_posts(username):
    db = SessionLocal()
    try:
        author = db.query(models.User).filter(models.User.username == username).first()
        if not author:
            return jsonify({"detail": "User not found"}), 404

        rows = (
            db.query(models.Post)
            .filter(models.Post.author_id == author.id)
            .order_by(models.Post.created_at.desc())
            .limit(50)
            .all()
        )
        return jsonify({"posts": _serialize_posts(db, rows, {author.id: author}, None)})
    finally:
        db.close()


def _post_index(db):
    """The searchable text of the newest posts, kept for a short while."""
    index = cache_get("searchindex:posts")
    if index is not None:
        return index
    rows = (db.query(models.Post.id, models.Post.author_id, models.Post.content)
            .order_by(models.Post.created_at.desc()).limit(1000).all())
    ids = {r.author_id for r in rows}
    names = {}
    if ids:
        for u in db.query(models.User.id, models.User.full_name, models.User.username).filter(models.User.id.in_(ids)).all():
            names[u.id] = f"{u.full_name or ''} {u.username or ''}"
    index = [{"id": r.id, "author": r.author_id, "title": (r.content or "")[:600], "seller": names.get(r.author_id, "")}
             for r in rows]
    cache_set("searchindex:posts", index, ttl_seconds=30)
    return index


@network_bp.get("/posts/search")
@require_auth
def search_posts():
    from sqlalchemy import or_
    db = g.db
    me_id = g.current_user.id
    q = (request.args.get("q") or "").strip()[:60]
    if len(q) < 2:
        return jsonify({"posts": []})
    blocked = set()
    for block in db.query(models.Block).filter(or_(models.Block.blocker_id == me_id, models.Block.blocked_id == me_id)).all():
        blocked.add(block.blocked_id if block.blocker_id == me_id else block.blocker_id)
    index = [p for p in _post_index(db) if p["author"] not in blocked]
    ids = rank(index, q, prices=False)[:40]
    found = {p.id: p for p in db.query(models.Post).filter(models.Post.id.in_(ids)).all()} if ids else {}
    rows = [found[i] for i in ids if i in found]
    author_ids = {p.author_id for p in rows}
    authors = {u.id: u for u in db.query(models.User).filter(models.User.id.in_(author_ids)).all()} if author_ids else {}
    return jsonify({"posts": _serialize_posts(db, rows, authors, me_id)})


import routers_social  # noqa: E402,F401  (views, replies, comment likes)
