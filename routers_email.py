import os
import time
import threading
from datetime import datetime, timedelta

import requests
from flask import Blueprint, jsonify, g, request
from sqlalchemy import Column, Integer, String, Text, DateTime, func

import models
from auth import require_auth, require_admin
from database import engine, SessionLocal
from email_util import RESEND_API_KEY, RESEND_FROM_EMAIL, _with_logo

email_bp = Blueprint("adminemail", __name__, url_prefix="/api/email")

# Resend's free plan allows 100 a day; the rest is kept for signup and reset codes.
DAILY_LIMIT = int(os.getenv("EMAIL_DAILY_LIMIT", "70"))
_sending = threading.Lock()


class EmailCampaign(models.Base):
    __tablename__ = "email_campaigns"
    id = Column(Integer, primary_key=True)
    subject = Column(String(150), nullable=False)
    message = Column(Text, nullable=False)
    created_at = Column(DateTime, default=datetime.utcnow)


class EmailQueue(models.Base):
    __tablename__ = "email_queue"
    id = Column(Integer, primary_key=True)
    campaign_id = Column(Integer, index=True, nullable=False)
    email = Column(String(255), nullable=False)
    status = Column(String(10), default="pending", index=True)
    sent_at = Column(DateTime, nullable=True)


EmailCampaign.__table__.create(bind=engine, checkfirst=True)
EmailQueue.__table__.create(bind=engine, checkfirst=True)


def _recipients(db, role):
    query = db.query(models.User).filter(
        models.User.account_status == "active",
        models.User.email_confirmed == True,  # noqa: E712  (not the blue badge)
        models.User.notify_announcements.isnot(False),  # never chosen counts as on
    )
    if role in {"buyer", "freelancer", "vendor"}:
        query = query.filter(models.User.role == role)
    return query


def _left_today(db):
    since = datetime.utcnow() - timedelta(hours=24)
    used = db.query(EmailQueue).filter(EmailQueue.status == "sent", EmailQueue.sent_at >= since).count()
    return max(0, DAILY_LIMIT - used)


def _deliver(to, subject, message):
    """Returns the HTTP status from Resend (0 if it could not be reached)."""
    footer = "You get this because you have a CREET account. Turn these off in Settings > Notifications."
    text = f"{message}\n\n--\n{footer}"
    payload = {"from": RESEND_FROM_EMAIL, "to": [to], "subject": subject, "text": text}
    html = None
    if html:
        payload["html"] = html
    try:
        res = requests.post(
            "https://api.resend.com/emails",
            headers={"Authorization": f"Bearer {RESEND_API_KEY}"},
            json=payload,
            timeout=10,
        )
        if res.status_code >= 300:
            print(f"[BROADCAST] {res.status_code}: {res.text[:200]}")
        return res.status_code
    except requests.RequestException as e:
        print(f"[BROADCAST] {e}")
        return 0


def _run(campaign_id):
    db = SessionLocal()
    try:
        campaign = db.query(EmailCampaign).filter(EmailCampaign.id == campaign_id).first()
        rows = (
            db.query(EmailQueue)
            .filter(EmailQueue.campaign_id == campaign_id, EmailQueue.status == "pending")
            .limit(_left_today(db))
            .all()
        )
        for row in rows:
            code = _deliver(row.email, campaign.subject, campaign.message)
            if code in (429, 0):
                break  # limit reached or no network: stays pending
            row.status = "sent" if code < 300 else "failed"
            row.sent_at = datetime.utcnow()
            db.commit()
            time.sleep(0.3)
    finally:
        db.close()
        _sending.release()


def _start(campaign_id):
    if not _sending.acquire(blocking=False):
        return False
    threading.Thread(target=_run, args=(campaign_id,), daemon=True).start()
    return True


def _clean(data):
    return (data.get("subject") or "").strip()[:150], (data.get("message") or "").strip()[:5000]


@email_bp.get("/overview")
@require_auth
@require_admin
def overview():
    db = g.db
    counts = {}
    for cid, status, n in db.query(EmailQueue.campaign_id, EmailQueue.status, func.count()).group_by(EmailQueue.campaign_id, EmailQueue.status):
        counts.setdefault(cid, {})[status] = n
    history = db.query(EmailCampaign).order_by(EmailCampaign.id.desc()).limit(20).all()
    return jsonify({
        "left_today": _left_today(db),
        "sending": _sending.locked(),
        "reach": {
            "all": db.query(models.User).count(),
            "unverified": db.query(models.User).filter(models.User.email_confirmed.isnot(True)).count(),
            "off": db.query(models.User).filter(models.User.notify_announcements.is_(False)).count(),
        },
        "audience": {r: _recipients(db, r).count() for r in ["", "buyer", "freelancer", "vendor"]},
        "history": [{
            "id": c.id,
            "subject": c.subject,
            "created_at": c.created_at.isoformat() + "Z",
            "sent": counts.get(c.id, {}).get("sent", 0),
            "failed": counts.get(c.id, {}).get("failed", 0),
            "pending": counts.get(c.id, {}).get("pending", 0),
        } for c in history],
    })


@email_bp.post("/test")
@require_auth
@require_admin
def send_test():
    subject, message = _clean(request.get_json(force=True) or {})
    if not subject or not message:
        return jsonify({"detail": "Add a subject and a message"}), 422
    code = _deliver(g.current_user.email, f"[TEST] {subject}", message)
    if not 200 <= code < 300:
        return jsonify({"detail": f"Resend did not accept it (code {code})"}), 502
    return jsonify({"to": g.current_user.email})


@email_bp.post("/send")
@require_auth
@require_admin
def send_all():
    data = request.get_json(force=True) or {}
    subject, message = _clean(data)
    if not subject or not message:
        return jsonify({"detail": "Add a subject and a message"}), 422
    if _sending.locked():
        return jsonify({"detail": "Another email is still sending"}), 409
    db = g.db
    users = _recipients(db, data.get("role") or "").all()
    if not users:
        return jsonify({"detail": "Nobody to send to"}), 422
    campaign = EmailCampaign(subject=subject, message=message)
    db.add(campaign)
    db.flush()
    for u in users:
        db.add(EmailQueue(campaign_id=campaign.id, email=u.email))
    db.commit()
    _start(campaign.id)
    return jsonify({"total": len(users)})


@email_bp.post("/<int:campaign_id>/continue")
@require_auth
@require_admin
def resume(campaign_id):
    if not _left_today(g.db):
        return jsonify({"detail": "Daily limit reached, try again tomorrow"}), 429
    if not _start(campaign_id):
        return jsonify({"detail": "An email is already sending"}), 409
    return jsonify({"success": True})


@email_bp.get("/insights")
@require_auth
@require_admin
def insights():
    db = g.db
    today = datetime.utcnow().date()
    days = [today - timedelta(days=i) for i in range(6, -1, -1)]
    since = datetime.combine(days[0], datetime.min.time())
    signups = {d: 0 for d in days}
    for (created,) in db.query(models.User.created_at).filter(models.User.created_at >= since):
        if created.date() in signups:
            signups[created.date()] += 1
    return jsonify({
        "signups": [{"date": d.isoformat(), "count": signups[d]} for d in days],
        "roles": dict(db.query(models.User.role, func.count()).group_by(models.User.role).all()),
    })


@email_bp.get("/users-export")
@require_auth
@require_admin
def users_export():
    def safe(value):
        text = str(value or "")
        return "'" + text if text[:1] in "=+-@" else text

    return jsonify({"rows": [
        [safe(u.full_name), safe(u.username), safe(u.email), u.role, u.account_status,
         u.created_at.date().isoformat() if u.created_at else ""]
        for u in g.db.query(models.User).order_by(models.User.id)
    ]})
