from flask import Blueprint, jsonify, g, request
from sqlalchemy import Column, Integer, String

import models
from auth import require_auth, require_admin
from cloud_storage import upload_image
from database import engine, SessionLocal
from routers_settings import _get_settings

branding_bp = Blueprint("branding", __name__, url_prefix="/api/branding")


class AppBranding(models.Base):
    __tablename__ = "app_branding"
    id = Column(Integer, primary_key=True)
    logo_url = Column(String(500), nullable=True)


AppBranding.__table__.create(bind=engine, checkfirst=True)


def _row(db):
    row = db.query(AppBranding).first()
    if not row:
        row = AppBranding(logo_url=None)
        db.add(row)
        db.commit()
    return row


@branding_bp.get("")
def get_branding():
    db = SessionLocal()
    try:
        row = db.query(AppBranding).first()
        return jsonify({"logo_url": row.logo_url if row else None})
    finally:
        db.close()


@branding_bp.post("/logo")
@require_auth
@require_admin
def set_logo():
    f = request.files.get("image")
    ext = f.filename.rsplit(".", 1)[-1].lower() if f and f.filename else ""
    if ext not in {"png", "jpg", "jpeg", "webp"}:
        return jsonify({"detail": "Use a PNG, JPG or WEBP image"}), 422
    if request.content_length and request.content_length > 5 * 1024 * 1024:
        return jsonify({"detail": "Logo must be under 5MB"}), 413
    row = _row(g.db)
    row.logo_url = upload_image(f, folder="creet/branding")
    g.db.commit()
    return jsonify({"logo_url": row.logo_url})


@branding_bp.delete("/logo")
@require_auth
@require_admin
def remove_logo():
    row = _row(g.db)
    row.logo_url = None
    g.db.commit()
    return jsonify({"logo_url": None})


def _platform(settings):
    return {
        "maintenance_mode": bool(settings.maintenance_mode),
        "banner_active": bool(settings.banner_active),
        "banner_text": settings.banner_text or "",
    }


@branding_bp.get("/platform")
@require_auth
@require_admin
def get_platform():
    return jsonify(_platform(_get_settings(g.db)))


@branding_bp.post("/platform")
@require_auth
@require_admin
def update_platform():
    data = request.get_json(force=True) or {}
    settings = _get_settings(g.db)
    if "maintenance_mode" in data:
        settings.maintenance_mode = bool(data["maintenance_mode"])
    if "banner_active" in data:
        settings.banner_active = bool(data["banner_active"])
    g.db.commit()
    return jsonify(_platform(settings))


@branding_bp.post("/announce")
@require_auth
@require_admin
def announce():
    data = request.get_json(force=True) or {}
    message = (data.get("message") or "").strip()[:250]
    role = data.get("role") or ""
    if not message:
        return jsonify({"detail": "Write a message first"}), 422
    query = g.db.query(models.User)
    if role in {"buyer", "freelancer", "vendor"}:
        query = query.filter(models.User.role == role)
    users = query.all()
    for u in users:
        g.db.add(models.Notification(user_id=u.id, type="announcement", title="Announcement", body=message))
    if data.get("banner"):
        settings = _get_settings(g.db)
        settings.banner_active = True
        settings.banner_text = message
    g.db.commit()
    return jsonify({"sent": len(users)})
