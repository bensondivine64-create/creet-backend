import re
from datetime import datetime

import cloudinary.uploader
from flask import Blueprint, request, jsonify, g
from sqlalchemy import text

import models
import support_queue
from auth import require_auth
from cloud_storage import upload_image
from database import engine
from routers_blocks import is_blocked_either_way
from routers_support import _get_or_create_conversation
from serializers import is_badge_verified, presence_for

chat_bp = Blueprint("chat", __name__, url_prefix="/api/chat")

VOICE = "\U0001F3A4 Voice message"
PHOTO = "\U0001F4F7 Photo"


def _migrate():
    if engine.dialect.name != "postgresql":
        return
    cols = (("audio_url", "VARCHAR(500)"), ("audio_seconds", "INTEGER"),
            ("audio_peaks", "VARCHAR(400)"), ("reply_to_id", "INTEGER"))
    with engine.begin() as c:
        for table in ("messages", "support_messages"):
            for name, kind in cols:
                c.execute(text(f"ALTER TABLE {table} ADD COLUMN IF NOT EXISTS {name} {kind}"))
        c.execute(text("ALTER TABLE support_messages ADD COLUMN IF NOT EXISTS image_url VARCHAR(500)"))
        # "awaiting_escalation_confirm" is longer than the old 20 characters
        c.execute(text("ALTER TABLE support_conversations ALTER COLUMN status TYPE VARCHAR(40)"))


_migrate()


def _iso(d):
    if not d:
        return None
    return d.isoformat() + ("" if d.tzinfo else "Z")


def _preview(m):
    if m.audio_url:
        return VOICE
    if m.image_url:
        return m.content if m.content and m.content != PHOTO else PHOTO
    return (m.content or "")[:140]


def _base(m, by_id, name_of):
    q = by_id.get(m.reply_to_id) if m.reply_to_id else None
    return {
        "id": m.id,
        "content": m.content or "",
        "image_url": m.image_url,
        "audio_url": m.audio_url,
        "audio_seconds": m.audio_seconds,
        "audio_peaks": m.audio_peaks,
        "created_at": _iso(m.created_at),
        "reply": {"id": q.id, "name": name_of(q), "text": _preview(q)} if q else None,
    }


def _size(f):
    f.stream.seek(0, 2)
    n = f.stream.tell()
    f.stream.seek(0)
    return n


def _read_form(folder):
    """Returns (fields, error). Uploads any photo or voice note."""
    fields = {"content": (request.form.get("content") or "").strip()[:4000]}
    reply = request.form.get("reply_to") or ""
    if reply.isdigit():
        fields["reply_to_id"] = int(reply)
    image = request.files.get("image")
    audio = request.files.get("audio")
    if image and image.filename:
        ext = image.filename.rsplit(".", 1)[-1].lower()
        if ext not in ("jpg", "jpeg", "png", "webp"):
            return None, "Allowed formats: jpg, jpeg, png, webp"
        if _size(image) > 8 * 1024 * 1024:
            return None, "Image must be under 8MB"
        fields["image_url"] = upload_image(image, folder=folder)
    elif audio and audio.filename:
        if _size(audio) > 10 * 1024 * 1024:
            return None, "Voice note is too long"
        res = cloudinary.uploader.upload(audio, resource_type="video", folder=folder + "/voice")
        # deliver as mp3 so every phone can play it
        fields["audio_url"] = res["secure_url"].rsplit(".", 1)[0] + ".mp3"
        seconds = request.form.get("seconds") or ""
        fields["audio_seconds"] = max(1, min(int(seconds), 300)) if seconds.isdigit() else 1
        fields["audio_peaks"] = re.sub(r"[^0-9,]", "", request.form.get("peaks") or "")[:400]
        fields["content"] = VOICE
    elif not fields["content"]:
        return None, "Message cannot be empty"
    return fields, None


# ---------- normal chat ----------
def _conversation(conv_id):
    conv = g.db.query(models.Conversation).filter(models.Conversation.id == conv_id).first()
    if not conv or g.current_user.id not in (conv.user_a_id, conv.user_b_id):
        return None
    return conv


def _users(conv):
    rows = g.db.query(models.User).filter(models.User.id.in_([conv.user_a_id, conv.user_b_id])).all()
    return {u.id: u for u in rows}


def _chat_dict(m, by_id, users):
    def name_of(x):
        u = users.get(x.sender_id)
        return u.full_name if u else ""
    sender = users.get(m.sender_id)
    return {**_base(m, by_id, name_of), "sender_username": sender.username if sender else ""}


@chat_bp.get("/<int:conv_id>")
@require_auth
def get_chat(conv_id):
    conv = _conversation(conv_id)
    if not conv:
        return jsonify({"detail": "Conversation not found"}), 404
    me = g.current_user.id
    if conv.user_a_id == me:
        conv.user_a_last_read = datetime.utcnow()
    else:
        conv.user_b_last_read = datetime.utcnow()
    g.db.commit()
    users = _users(conv)
    rows = (g.db.query(models.Message).filter(models.Message.conversation_id == conv_id)
            .order_by(models.Message.id.desc()).limit(200).all())
    rows.reverse()
    by_id = {m.id: m for m in rows}
    other = users.get(conv.user_b_id if conv.user_a_id == me else conv.user_a_id)
    participant = {
        "username": other.username, "full_name": other.full_name, "avatar": other.avatar,
        "verified": is_badge_verified(other), **presence_for(other),
    } if other else None
    other_read = conv.user_b_last_read if conv.user_a_id == me else conv.user_a_last_read
    messages = []
    for m in rows:
        d = _chat_dict(m, by_id, users)
        d["read"] = bool(other_read and m.created_at and m.created_at.replace(tzinfo=None) <= other_read.replace(tzinfo=None))
        messages.append(d)
    return jsonify({"messages": messages, "participant": participant})


@chat_bp.post("/<int:conv_id>")
@require_auth
def post_chat(conv_id):
    conv = _conversation(conv_id)
    if not conv:
        return jsonify({"detail": "Conversation not found"}), 404
    me = g.current_user.id
    other_id = conv.user_b_id if conv.user_a_id == me else conv.user_a_id
    if is_blocked_either_way(g.db, me, other_id):
        return jsonify({"detail": "You can't message this user"}), 403
    fields, error = _read_form("creet/messages")
    if error:
        return jsonify({"detail": error}), 422
    msg = models.Message(conversation_id=conv_id, sender_id=me, **fields)
    g.db.add(msg)
    g.db.commit()
    return jsonify({"success": True})


# ---------- support chat ----------
def _support_messages(conversation_id):
    rows = (g.db.query(models.SupportMessage)
            .filter(models.SupportMessage.conversation_id == conversation_id)
            .order_by(models.SupportMessage.id.asc()).all())
    by_id = {m.id: m for m in rows}
    names = {"user": "User", "ai": "CREET Support (AI)", "agent": "CREET Support", "system": "CREET"}
    return [{**_base(m, by_id, lambda x: names.get(x.sender_type, "CREET")), "sender_type": m.sender_type}
            for m in rows]


def _add_support(conversation_id, sender_type, **fields):
    g.db.add(models.SupportMessage(conversation_id=conversation_id, sender_type=sender_type, **fields))
    g.db.commit()


def _end(convo, note):
    convo.status = "ai"
    convo.unresolved_count = 0
    (g.db.query(models.SupportTicket)
     .filter(models.SupportTicket.conversation_id == convo.id, models.SupportTicket.status != "resolved")
     .update({"status": "resolved"}, synchronize_session=False))
    _add_support(convo.id, "system", content=note)


@chat_bp.get("/support")
@require_auth
def get_support():
    convo = _get_or_create_conversation(g.db, g.current_user)
    ticket = (g.db.query(models.SupportTicket).filter(models.SupportTicket.conversation_id == convo.id)
              .order_by(models.SupportTicket.id.desc()).first())
    agent, place = None, None
    if convo.status == "human" and ticket and ticket.status != "resolved":
        support_queue.dispatch(g.db)
        if ticket.assigned_agent_id:
            holder = g.db.query(models.User).filter(models.User.id == ticket.assigned_agent_id).first()
            agent = support_queue.first_name(holder)
        else:
            place = support_queue.position(g.db, ticket)
    return jsonify({"status": convo.status, "messages": _support_messages(convo.id),
                    "agent": agent, "queue_position": place,
                    "ticket_id": ticket.id if ticket and ticket.status != "resolved" else None})


@chat_bp.post("/support")
@require_auth
def post_support_media():
    convo = _get_or_create_conversation(g.db, g.current_user)
    fields, error = _read_form("creet/support")
    if error:
        return jsonify({"detail": error}), 422
    if not fields.get("audio_url") and not fields.get("image_url"):
        return jsonify({"detail": "Attach a photo or voice note"}), 422
    if fields.get("image_url") and not fields["content"]:
        fields["content"] = PHOTO
    _add_support(convo.id, "user", **fields)
    if convo.status != "human":
        _add_support(convo.id, "ai", content=(
            "I received it, but I can't listen to voice notes or view photos. "
            "Type your question, or send \"talk to human support\" so a person can check it."))
    return jsonify({"success": True})


@chat_bp.post("/support/end")
@require_auth
def end_support():
    convo = _get_or_create_conversation(g.db, g.current_user)
    if convo.status != "ai":
        _end(convo, "You left human support. CREET AI is here to help.")
    return jsonify({"success": True})


# ---------- admin ----------
def _ticket(ticket_id):
    t = g.db.query(models.SupportTicket).filter(models.SupportTicket.id == ticket_id).first()
    if not t:
        return None, None
    convo = g.db.query(models.SupportConversation).filter(
        models.SupportConversation.id == t.conversation_id).first()
    return t, convo


@chat_bp.route("/admin/<int:ticket_id>", methods=["GET", "POST"])
@require_auth
def admin_ticket(ticket_id):
    if not staff_allowed():
        return jsonify({"detail": "Admin access required"}), 403
    t, convo = _ticket(ticket_id)
    if not convo:
        return jsonify({"detail": "Ticket not found"}), 404
    support_queue.heartbeat(g.current_user.id)
    if request.method == "GET":
        holder = t.assigned_agent_id
        other = None
        if (holder and holder != g.current_user.id and support_queue.is_online(holder)
                and not g.current_user.is_admin):
            other = support_queue.first_name(g.db.query(models.User).filter(models.User.id == holder).first())
        user = g.db.query(models.User).filter(models.User.id == t.user_id).first()
        return jsonify({"status": t.status, "name": user.full_name if user else "User",
                        "username": user.username if user else "", "messages": _support_messages(convo.id),
                        "handled_by": other, "mine": holder == g.current_user.id})
    holder = support_queue.claim(g.db, t, g.current_user)
    if holder:
        return jsonify({"detail": f"{holder} is handling this chat"}), 409
    fields, error = _read_form("creet/support")
    if error:
        return jsonify({"detail": error}), 422
    if fields.get("image_url") and not fields["content"]:
        fields["content"] = PHOTO
    _add_support(convo.id, "agent", **fields)
    convo.status = "human"
    t.status = "in_progress"
    g.db.commit()
    return jsonify({"success": True})


@chat_bp.post("/admin/<int:ticket_id>/end")
@require_auth
def admin_end(ticket_id):
    if not staff_allowed():
        return jsonify({"detail": "Admin access required"}), 403
    t, convo = _ticket(ticket_id)
    if not convo:
        return jsonify({"detail": "Ticket not found"}), 404
    holder = support_queue.claim(g.db, t, g.current_user)
    if holder:
        return jsonify({"detail": f"{holder} is handling this chat"}), 409
    _end(convo, "Support closed this chat. CREET AI is here if you need more help.")
    return jsonify({"success": True})


@chat_bp.post("/admin/<int:ticket_id>/release")
@require_auth
def admin_release(ticket_id):
    if not staff_allowed():
        return jsonify({"detail": "Admin access required"}), 403
    t, convo = _ticket(ticket_id)
    if not convo:
        return jsonify({"detail": "Ticket not found"}), 404
    if t.assigned_agent_id == g.current_user.id:
        support_queue.release(g.db, t, g.current_user.id)
    return jsonify({"success": True})


# ---------- message anyone from their profile ----------
@chat_bp.route("/start", methods=["POST"])
@require_auth
def start_chat():
    username = str((request.get_json(silent=True) or {}).get("username") or "").strip()
    other = g.db.query(models.User).filter(models.User.username == username).first()
    if not other:
        return jsonify({"detail": "User not found"}), 404
    me = g.current_user.id
    if other.id == me:
        return jsonify({"detail": "You cannot message yourself"}), 400
    if is_blocked_either_way(g.db, me, other.id):
        return jsonify({"detail": "You cannot message this user"}), 403
    C = models.Conversation
    conv = (g.db.query(C)
            .filter(((C.user_a_id == me) & (C.user_b_id == other.id)) |
                    ((C.user_a_id == other.id) & (C.user_b_id == me)))
            .order_by(C.listing_id.isnot(None), C.id).first())
    if not conv:
        conv = C(user_a_id=me, user_b_id=other.id)
        g.db.add(conv)
        g.db.commit()
    return jsonify({"conversation_id": conv.id})


# ---------- typing / recording indicator ----------
with engine.begin() as _c:
    _c.execute(text("CREATE TABLE IF NOT EXISTS chat_activity (conversation_id INTEGER, user_id INTEGER, "
                    "kind VARCHAR(12), at TIMESTAMP, PRIMARY KEY (conversation_id, user_id))"))


@chat_bp.post("/<int:conv_id>/activity")
@require_auth
def chat_activity(conv_id):
    conv = _conversation(conv_id)
    if not conv:
        return jsonify({"detail": "Conversation not found"}), 404
    me = g.current_user.id
    other = conv.user_b_id if conv.user_a_id == me else conv.user_a_id
    data = request.get_json(silent=True) or {}
    kind = data.get("kind") if data.get("kind") in ("typing", "recording") else ""
    now = datetime.utcnow()
    if (kind or data.get("stopped")) and not is_blocked_either_way(g.db, me, other):
        g.db.execute(text(
            "INSERT INTO chat_activity (conversation_id, user_id, kind, at) VALUES (:c, :u, :k, :at) "
            "ON CONFLICT (conversation_id, user_id) DO UPDATE SET kind = :k, at = :at"),
            {"c": conv_id, "u": me, "k": kind, "at": now})
        g.db.commit()
    row = g.db.execute(text("SELECT kind, at FROM chat_activity WHERE conversation_id = :c AND user_id = :u"),
                       {"c": conv_id, "u": other}).first()
    theirs = ""
    if row and row[0] and isinstance(row[1], datetime) and (now - row[1].replace(tzinfo=None)).total_seconds() < 7:
        theirs = row[0]
    return jsonify({"other": theirs})


# creet staff roles
from staff import allowed as staff_allowed  # noqa: E402
