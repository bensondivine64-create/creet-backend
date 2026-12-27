from sqlalchemy import func
import os
import secrets
import time
from datetime import datetime, timedelta, date
from flask import Blueprint, request, jsonify, g, make_response

import models
from database import SessionLocal
from auth import hash_password, verify_password, create_token, generate_otp, is_valid_email, require_auth
from serializers import user_to_dict
from email_util import send_email
from recaptcha import verify_recaptcha
from google_auth import verify_google_token
from suspension import is_suspended, suspended_response

auth_bp = Blueprint("auth", __name__, url_prefix="/api/auth")

def _set_session_cookie(response, token):
    response.set_cookie(
        "creet_session",
        token,
        httponly=True,
        secure=True,
        samesite="None",
        max_age=7 * 24 * 60 * 60,
        path="/",
    )
    return response


VALID_SIGNUP_ROLES = {"buyer", "freelancer", "vendor"}
OTP_EXPIRE_MINUTES = 10
MAX_LOGIN_ATTEMPTS = 5
LOCKOUT_MINUTES = 15


def make_unique_username(db, base: str) -> str:
    base = "".join(ch for ch in base.lower() if ch.isalnum()) or "user"
    candidate = base
    while db.query(models.User).filter(models.User.username == candidate).first():
        candidate = f"{base}{secrets.randbelow(9999)}"
    return candidate


def is_primary_admin_email(email: str) -> bool:
    primary_admin_email = os.getenv("PRIMARY_ADMIN_EMAIL", "").strip().lower()
    return bool(primary_admin_email) and email == primary_admin_email


_checks = {}  # email -> recent signup checks


@auth_bp.post("/signup-check")
def signup_check():
    """For a phone that lost the reply to a signup: was the account made?"""
    data = request.get_json(force=True) or {}
    email = str(data.get("email", "")).strip().lower()
    cutoff = datetime.utcnow() - timedelta(minutes=15)
    recent = [t for t in _checks.get(email, []) if t > cutoff]
    if len(recent) >= 12:
        return jsonify({"created": False})
    _checks[email] = recent + [datetime.utcnow()]

    db = SessionLocal()
    try:
        user = db.query(models.User).filter(func.lower(models.User.email) == email).first()
        # only for the person who knows the password, and only before the account is verified
        created = bool(user and not user.email_confirmed and verify_password(str(data.get("password", "")), user.password_hash))
        return jsonify({"created": created})
    finally:
        db.close()


@auth_bp.post("/signup")
def signup():
    started = time.time()
    data = request.get_json(force=True) or {}
    username = data.get("username", "").strip()
    email = data.get("email", "").strip().lower()
    password = data.get("password", "")
    full_name = data.get("full_name", "").strip()
    role = data.get("role", "")
    phone_number = data.get("phone_number", "").strip()
    referral_source = data.get("referral_source", "").strip()
    date_of_birth_str = data.get("date_of_birth", "")
    recaptcha_token = data.get("recaptcha_token")

    human = verify_recaptcha(recaptcha_token)
    print(f"[SIGNUP] recaptcha {time.time() - started:.1f}s", flush=True)
    if not human:
        return jsonify({"detail": "reCAPTCHA verification failed"}), 400
    if len(username) < 3:
        return jsonify({"detail": "Username must be at least 3 characters"}), 422
    if not is_valid_email(email):
        return jsonify({"detail": "Invalid email"}), 422
    if len(password) < 8:
        return jsonify({"detail": "Password must be at least 8 characters"}), 422
    if not full_name:
        return jsonify({"detail": "Full name is required"}), 422
    if role not in VALID_SIGNUP_ROLES:
        return jsonify({"detail": "Invalid role"}), 400
    if not phone_number:
        return jsonify({"detail": "Phone number is required"}), 422
    parsed_dob = None
    if date_of_birth_str:
        try:
            parsed_dob = date.fromisoformat(date_of_birth_str)
        except ValueError:
            return jsonify({"detail": "Invalid date of birth"}), 422
    else:
        return jsonify({"detail": "Date of birth is required"}), 422

    db = SessionLocal()
    try:
        existing = db.query(models.User).filter(func.lower(models.User.email) == email).first()
        # An unfinished signup (same email and password, never verified) just gets a new code.
        retry = bool(existing and not existing.email_confirmed and verify_password(password, existing.password_hash))
        if existing and not retry:
            return jsonify({"detail": "An account already uses this email"}), 409
        if not retry and db.query(models.User).filter(models.User.username == username).first():
            return jsonify({"detail": "That username is taken"}), 409

        is_admin = is_primary_admin_email(email)

        if retry:
            user = existing
        else:
            user = models.User(
                username=username,
                email=email,
                password_hash=hash_password(password),
                full_name=full_name,
                role=role,
                phone_number=phone_number,
                referral_source=referral_source or None,
                date_of_birth=parsed_dob,
                is_admin=is_admin,
                email_confirmed=is_admin,
            )
            db.add(user)
            db.commit()
            db.refresh(user)

        if not is_admin:
            code = generate_otp()
            otp = models.OtpCode(
                email=email,
                code=code,
                purpose="verify",
                expires_at=datetime.utcnow() + timedelta(minutes=OTP_EXPIRE_MINUTES),
            )
            db.add(otp)
            db.commit()
            send_email(email, "Verify your CREET account", f"Your verification code is: {code}")

        print(f"[SIGNUP] finished in {time.time() - started:.1f}s", flush=True)
        return jsonify({"success": True, "message": "Check your email to verify your account.", "email": email})
    finally:
        db.close()


@auth_bp.post("/login")
def login():
    data = request.get_json(force=True) or {}
    email = data.get("email", "").strip().lower()
    password = data.get("password", "")
    recaptcha_token = data.get("recaptcha_token")

    if not verify_recaptcha(recaptcha_token):
        return jsonify({"detail": "reCAPTCHA verification failed"}), 400

    db = SessionLocal()
    try:
        user = db.query(models.User).filter(func.lower(models.User.email) == str(email or "").strip().lower()).first()
        if not user:
            return jsonify({"detail": "Incorrect email or password"}), 401

        if user.locked_until and user.locked_until > datetime.utcnow():
            return jsonify({"detail": "Too many failed attempts. Try again later."}), 429

        if not verify_password(password, user.password_hash):
            user.failed_login_attempts = (user.failed_login_attempts or 0) + 1
            if user.failed_login_attempts >= MAX_LOGIN_ATTEMPTS:
                user.locked_until = datetime.utcnow() + timedelta(minutes=LOCKOUT_MINUTES)
            db.commit()
            return jsonify({"detail": "Incorrect email or password"}), 401

        if not user.email_confirmed:
            return jsonify({"detail": "Account not verified — check your email"}), 403

        if is_suspended(db, user):
            return suspended_response(user)

        user.failed_login_attempts = 0
        user.locked_until = None
        db.commit()

        token = create_token(user.id, user.role)
        resp = make_response(jsonify({"access_token": token, "user": user_to_dict(user)}))
        return _set_session_cookie(resp, token)
    finally:
        db.close()


@auth_bp.post("/google")
def google_login():
    data = request.get_json(force=True) or {}
    credential = data.get("credential", "")
    role = data.get("role", "")

    info = verify_google_token(credential)
    if not info or not info.get("email_verified"):
        return jsonify({"detail": "Could not verify Google account"}), 400

    email = info["email"].lower()

    db = SessionLocal()
    try:
        user = db.query(models.User).filter(func.lower(models.User.email) == str(email or "").strip().lower()).first()
        is_new_user = False

        if not user:
            if role not in VALID_SIGNUP_ROLES:
                return jsonify({"detail": "Choose an account type to continue"}), 400

            is_admin = is_primary_admin_email(email)
            username = make_unique_username(db, email.split("@")[0])
            user = models.User(
                username=username,
                email=email,
                password_hash=hash_password(secrets.token_urlsafe(32)),
                full_name=info["full_name"],
                role=role,
                is_admin=is_admin,
                email_confirmed=True,
            )
            db.add(user)
            db.commit()
            db.refresh(user)
            is_new_user = True

        if is_suspended(db, user):
            return suspended_response(user)

        token = create_token(user.id, user.role)
        body = user_to_dict(user)
        # Signals to the frontend that this account still needs phone/DOB/referral
        # collected — fields the password-based signup form gathers but Google
        # sign-in bypasses. Only true immediately after account creation.
        body["needs_signup_details"] = is_new_user and not user.phone_number
        resp = make_response(jsonify({"access_token": token, "user": body}))
        return _set_session_cookie(resp, token)
    finally:
        db.close()


@auth_bp.get("/me")
@require_auth
def get_me():
    return jsonify(user_to_dict(g.current_user))


@auth_bp.post("/me/complete-signup-details")
@require_auth
def complete_signup_details():
    db = g.db
    user = g.current_user
    data = request.get_json(force=True) or {}

    phone_number = data.get("phone_number", "").strip()
    referral_source = data.get("referral_source", "").strip()
    date_of_birth_str = data.get("date_of_birth", "")

    if not phone_number:
        return jsonify({"detail": "Phone number is required"}), 422
    if not date_of_birth_str:
        return jsonify({"detail": "Date of birth is required"}), 422
    try:
        parsed_dob = date.fromisoformat(date_of_birth_str)
    except ValueError:
        return jsonify({"detail": "Invalid date of birth"}), 422

    user.phone_number = phone_number
    user.referral_source = referral_source or None
    user.date_of_birth = parsed_dob
    db.commit()

    return jsonify(user_to_dict(user))


@auth_bp.post("/logout")
def logout():
    resp = make_response(jsonify({"success": True}))
    resp.set_cookie("creet_session", "", expires=0, path="/", secure=True, samesite="None", httponly=True)
    return resp


@auth_bp.post("/verify-otp")
def verify_otp():
    data = request.get_json(force=True) or {}
    email = data.get("email", "").strip().lower()
    code = data.get("code", "")

    db = SessionLocal()
    try:
        otp = (
            db.query(models.OtpCode)
            .filter(
                func.lower(models.OtpCode.email) == str(email or "").strip().lower(),
                models.OtpCode.code == code,
                models.OtpCode.purpose == "verify",
                models.OtpCode.used == False,  # noqa: E712
                models.OtpCode.expires_at > datetime.utcnow(),
            )
            .first()
        )
        if not otp:
            return jsonify({"detail": "Invalid or expired code"}), 400

        user = db.query(models.User).filter(func.lower(models.User.email) == str(email or "").strip().lower()).first()
        if not user:
            return jsonify({"detail": "Account not found"}), 404

        if is_suspended(db, user):
            return suspended_response(user)

        user.email_confirmed = True
        otp.used = True
        db.commit()

        token = create_token(user.id, user.role)
        resp = make_response(jsonify({"access_token": token, "user": user_to_dict(user)}))
        return _set_session_cookie(resp, token)
    finally:
        db.close()


@auth_bp.post("/resend-otp")
def resend_otp():
    data = request.get_json(force=True) or {}
    email = data.get("email", "").strip().lower()

    db = SessionLocal()
    try:
        code = generate_otp()
        otp = models.OtpCode(
            email=email,
            code=code,
            purpose="verify",
            expires_at=datetime.utcnow() + timedelta(minutes=OTP_EXPIRE_MINUTES),
        )
        db.add(otp)
        db.commit()
        send_email(email, "Your CREET verification code", f"Your verification code is: {code}")
        return jsonify({"success": True})
    finally:
        db.close()


_reset_wrong = {}  # email -> times of wrong reset codes
_reset_sent = {}   # email -> when the last code was emailed


def _recent_wrong(email):
    cutoff = datetime.utcnow() - timedelta(minutes=15)
    _reset_wrong[email] = [t for t in _reset_wrong.get(email, []) if t > cutoff]
    return len(_reset_wrong[email])


@auth_bp.post("/forgot-password")
def forgot_password():
    data = request.get_json(force=True) or {}
    email = data.get("email", "").strip().lower()

    db = SessionLocal()
    try:
        user = db.query(models.User).filter(func.lower(models.User.email) == str(email or "").strip().lower()).first()
        last = _reset_sent.get(email)
        if user and not (last and datetime.utcnow() - last < timedelta(seconds=60)):
            _reset_sent[email] = datetime.utcnow()
            code = generate_otp()
            otp = models.OtpCode(
                email=email,
                code=code,
                purpose="reset",
                expires_at=datetime.utcnow() + timedelta(minutes=OTP_EXPIRE_MINUTES),
            )
            db.add(otp)
            db.commit()
            send_email(email, "Reset your CREET password", f"Your reset code is: {code}")
        return jsonify({"success": True, "message": "If that email has an account, a reset code is on its way."})
    finally:
        db.close()


@auth_bp.post("/reset-password")
def reset_password():
    data = request.get_json(force=True) or {}
    email = data.get("email", "").strip().lower()
    code = data.get("code", "")
    new_password = data.get("new_password", "")

    if len(new_password) < 8:
        return jsonify({"detail": "Password must be at least 8 characters"}), 422

    if _recent_wrong(email) >= 6:
        return jsonify({"detail": "Too many wrong codes. Try again in 15 minutes."}), 429

    db = SessionLocal()
    try:
        otp = (
            db.query(models.OtpCode)
            .filter(
                func.lower(models.OtpCode.email) == str(email or "").strip().lower(),
                models.OtpCode.code == code,
                models.OtpCode.purpose == "reset",
                models.OtpCode.used == False,  # noqa: E712
                models.OtpCode.expires_at > datetime.utcnow(),
            )
            .first()
        )
        if not otp:
            _reset_wrong.setdefault(email, []).append(datetime.utcnow())
            return jsonify({"detail": "Invalid or expired code"}), 400

        user = db.query(models.User).filter(func.lower(models.User.email) == str(email or "").strip().lower()).first()
        if not user:
            return jsonify({"detail": "Account not found"}), 404

        user.password_hash = hash_password(new_password)
        otp.used = True
        db.commit()
        return jsonify({"success": True, "message": "Password updated"})
    finally:
        db.close()


@auth_bp.put("/me/notifications")
@require_auth
def update_notification_prefs():
    db = g.db
    user = g.current_user
    data = request.get_json(force=True) or {}

    if "notify_messages" in data:
        user.notify_messages = bool(data["notify_messages"])
    if "notify_announcements" in data:
        user.notify_announcements = bool(data["notify_announcements"])
    if "notify_listing_activity" in data:
        user.notify_listing_activity = bool(data["notify_listing_activity"])

    db.commit()
    return jsonify(user_to_dict(user))


@auth_bp.post("/me/change-password")
@require_auth
def change_password():
    db = g.db
    user = g.current_user
    data = request.get_json(force=True) or {}

    current_password = data.get("current_password", "")
    new_password = data.get("new_password", "")

    if not verify_password(current_password, user.password_hash):
        return jsonify({"detail": "Current password is incorrect"}), 401
    if len(new_password) < 8:
        return jsonify({"detail": "New password must be at least 8 characters"}), 422

    user.password_hash = hash_password(new_password)
    db.commit()
    return jsonify({"success": True})


@auth_bp.post("/me/delete-account")
@require_auth
def delete_account():
    db = g.db
    user = g.current_user

    data = request.get_json(force=True) or {}

    password = data.get("password", "")
    if not verify_password(password, user.password_hash):
        return jsonify({"detail": "Incorrect password"}), 401

    uid = user.id

    listing_ids = [
        row.id for row in db.query(models.Listing.id).filter(models.Listing.seller_id == uid).all()
    ]

    conversation_ids = [
        row.id for row in db.query(models.Conversation.id).filter(
            (models.Conversation.user_a_id == uid) | (models.Conversation.user_b_id == uid)
        ).all()
    ]

    if conversation_ids:
        db.query(models.Message).filter(models.Message.conversation_id.in_(conversation_ids)).delete(synchronize_session=False)
    db.query(models.Message).filter(models.Message.sender_id == uid).delete(synchronize_session=False)

    db.query(models.Conversation).filter(
        (models.Conversation.user_a_id == uid) | (models.Conversation.user_b_id == uid)
    ).delete(synchronize_session=False)

    if listing_ids:
        db.query(models.Conversation).filter(models.Conversation.listing_id.in_(listing_ids)).update(
            {models.Conversation.listing_id: None}, synchronize_session=False
        )

    db.query(models.Comment).filter(models.Comment.author_id == uid).delete(synchronize_session=False)
    if listing_ids:
        db.query(models.Comment).filter(models.Comment.listing_id.in_(listing_ids)).delete(synchronize_session=False)

    db.query(models.Notification).filter(
        (models.Notification.user_id == uid) | (models.Notification.actor_id == uid)
    ).delete(synchronize_session=False)

    db.query(models.Connection).filter(
        (models.Connection.requester_id == uid) | (models.Connection.recipient_id == uid)
    ).delete(synchronize_session=False)

    db.query(models.Block).filter(
        (models.Block.blocker_id == uid) | (models.Block.blocked_id == uid)
    ).delete(synchronize_session=False)

    db.query(models.Report).filter(models.Report.reporter_id == uid).delete(synchronize_session=False)

    db.query(models.PremiumPayment).filter(models.PremiumPayment.user_id == uid).delete(synchronize_session=False)

    db.query(models.AdminAiLog).filter(models.AdminAiLog.admin_id == uid).delete(synchronize_session=False)

    db.query(models.Listing).filter(models.Listing.seller_id == uid).delete(synchronize_session=False)

    db.delete(user)
    db.commit()
    return jsonify({"success": True})