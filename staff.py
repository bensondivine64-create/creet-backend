"""Staff roles: customer support, app management and community manager. Only full admins give them."""
from flask import g, jsonify, request
from sqlalchemy import Column, Integer, String, func

import models
from activity import record
from auth import require_auth, require_admin
from routers_admin import admin_bp


class StaffRole(models.Base):
    __tablename__ = "staff_roles"
    user_id = Column(Integer, primary_key=True, autoincrement=False)
    role = Column(String(20), nullable=False)


# what each role may use: (methods, address). Anything not listed stays admin only.
RULES = {
    "support": [
        (None, "/api/support/admin/tickets"),
        (("GET",), "/api/support/admin/articles"),
        (None, "/api/chat/admin"),
        (None, "/api/reports/admin"),
    ],
    "app": [
        (None, "/api/admin/console"),
        (None, "/api/admin/community"),
        (("GET", "DELETE"), "/api/admin/listings"),
        (("GET", "DELETE"), "/api/admin/posts"),
        (("GET",), "/api/admin/online"),
        (("GET",), "/api/admin/insights"),
        (None, "/api/reports/admin"),
        (None, "/api/branding/announce"),
        (None, "/api/branding/logo"),
        (("GET",), "/api/branding/platform"),
    ],
    # engagement and moderation only: no emails, badges or suspensions
    "community": [
        (None, "/api/admin/community"),
        (("GET", "DELETE"), "/api/admin/console/comments"),
        (("GET", "DELETE"), "/api/admin/posts"),
        (None, "/api/reports/admin"),
    ],
}

_ready = False


def _table(db):
    global _ready
    if not _ready:
        StaffRole.__table__.create(bind=db.get_bind(), checkfirst=True)
        _ready = True


def role_of(db, user_id):
    _table(db)
    row = db.query(StaffRole).filter(StaffRole.user_id == user_id).first()
    return row.role if row else None


def staff_ok():
    user = getattr(g, "current_user", None)
    if not user or request.method == "OPTIONS":
        return False
    path = request.path.rstrip("/")
    for methods, base in RULES.get(role_of(g.db, user.id), []):
        if (path == base or path.startswith(base + "/")) and (methods is None or request.method in methods):
            return True
    return False


def allowed():
    user = getattr(g, "current_user", None)
    return bool(user and user.is_admin) or staff_ok()


@admin_bp.get("/staff/me")
@require_auth
def my_staff_role():
    return jsonify({"role": role_of(g.db, g.current_user.id)})


def _seen(user):
    return {"avatar": user.avatar, "last_active": user.last_active.isoformat() + "Z" if user.last_active else None}


@admin_bp.get("/staff")
@require_auth
@require_admin
def list_staff():
    _table(g.db)
    rows = (g.db.query(StaffRole, models.User).join(models.User, models.User.id == StaffRole.user_id)
            .order_by(models.User.full_name).all())
    return jsonify({"staff": [{"username": u.username, "full_name": u.full_name, "role": r.role, **_seen(u)} for r, u in rows]})


@admin_bp.post("/staff")
@require_auth
@require_admin
def set_staff():
    data = request.get_json(silent=True) or {}
    username = str(data.get("username", "")).strip().lstrip("@").lower()
    role = str(data.get("role", ""))
    if role not in ("", "support", "app", "community"):
        return jsonify({"detail": "Unknown role"}), 422
    user = g.db.query(models.User).filter(func.lower(models.User.username) == username).first()
    if not user:
        return jsonify({"detail": "No user with that username"}), 404
    if role and user.is_admin:
        return jsonify({"detail": "That person is already an admin"}), 422
    _table(g.db)
    row = g.db.query(StaffRole).filter(StaffRole.user_id == user.id).first()
    if not role:
        if row:
            g.db.delete(row)
    elif row:
        row.role = role
    else:
        g.db.add(StaffRole(user_id=user.id, role=role))
    record(g.db, g.current_user.id, "role_given" if role else "role_removed", f"@{user.username} {role}", user.id)
    g.db.commit()
    return jsonify({"success": True})
