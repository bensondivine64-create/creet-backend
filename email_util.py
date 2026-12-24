import os
import threading
import requests
from dotenv import load_dotenv

load_dotenv()

RESEND_API_KEY = os.getenv("RESEND_API_KEY", "")
RESEND_FROM_EMAIL = os.getenv("RESEND_FROM_EMAIL", "CREET <hello@creet.name.ng>")


def _with_logo(body: str, html: str = None):
    """Puts the app logo (uploaded in Admin) at the top of an email."""
    try:
        from database import SessionLocal
        from routers_branding import AppBranding
        db = SessionLocal()
        try:
            row = db.query(AppBranding).first()
            url = row.logo_url if row else None
        finally:
            db.close()
    except Exception as e:
        print(f"[EMAIL LOGO] {e}")
        return html
    if not url:
        return html
    logo = url.replace("/image/upload/", "/image/upload/w_144,h_144,c_pad,f_png/")
    header = (
        '<div style="text-align:center;padding:24px 0 12px">'
        f'<img src="{logo}" alt="CREET" width="72" height="72" style="border-radius:16px"></div>'
    )
    if not html:
        from html import escape
        html = (
            '<div style="font-family:Arial,sans-serif;font-size:15px;line-height:1.6;padding:0 20px 24px">'
            + escape(body).replace("\n", "<br>") + "</div>"
        )
    start = html.lower().find("<body")
    if start == -1:
        return header + html
    end = html.index(">", start) + 1
    return html[:end] + header + html[end:]


def _send_now(to: str, subject: str, body: str, html: str = None):
    if not RESEND_API_KEY:
        print(f"\n[DEV EMAIL] To: {to}\nSubject: {subject}\n{body}\n")
        return
    payload = {"from": RESEND_FROM_EMAIL, "to": [to], "subject": subject, "text": body}
    html = _with_logo(body, html)
    if html:
        payload["html"] = html
    try:
        requests.post(
            "https://api.resend.com/emails",
            headers={"Authorization": f"Bearer {RESEND_API_KEY}"},
            json=payload,
            timeout=10,
        )
    except requests.RequestException as e:
        print(f"[EMAIL ERROR] Could not send to {to}: {e}")


def send_email(to: str, subject: str, body: str, html: str = None):
    """Fire-and-forget: the actual network call to Resend runs on a background
    thread so callers (signup, OTP resend, password reset, etc.) don't block
    the HTTP response waiting on an external API round trip."""
    thread = threading.Thread(target=_send_now, args=(to, subject, body, html), daemon=True)
    thread.start()
