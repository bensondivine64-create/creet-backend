from flask import Flask
from flask_cors import CORS

from database import Base, engine
import models
from routers_auth import auth_bp
from routers_listings import listings_bp
from routers_profile import profile_bp
from routers_comments import comments_bp
from routers_notifications import notifications_bp
from routers_messages import messages_bp
from routers_admin import admin_bp
from routers_reports import reports_bp
from routers_settings import settings_bp
from routers_connections import connections_bp
from routers_payments import payments_bp
from routers_support import support_bp
from routers_feedback import feedback_bp
from routers_ads import ads_bp
from routers_blocks import blocks_bp
from routers_network import network_bp
from welcome_email import start_welcome_email_scheduler
from jobs import start_job_scheduler

Base.metadata.create_all(bind=engine)

app = Flask(__name__)


@app.after_request
def shrink_response(resp):
    # send data compressed so it loads faster on slow networks
    import gzip
    from flask import request
    if (resp.status_code == 200 and resp.mimetype == "application/json" and not resp.direct_passthrough
            and "gzip" in request.headers.get("Accept-Encoding", "") and "Content-Encoding" not in resp.headers):
        body = resp.get_data()
        if len(body) > 800:
            resp.set_data(gzip.compress(body, 5))
            resp.headers["Content-Encoding"] = "gzip"
            resp.headers.add("Vary", "Accept-Encoding")
    return resp


CORS(app, origins=["http://localhost:3000", "http://localhost:3001", "https://creet.name.ng", "https://www.creet.name.ng"], supports_credentials=True, max_age=86400)

app.register_blueprint(auth_bp)
app.register_blueprint(listings_bp)
app.register_blueprint(profile_bp)
app.register_blueprint(comments_bp)
app.register_blueprint(notifications_bp)
app.register_blueprint(messages_bp)
app.register_blueprint(admin_bp)
app.register_blueprint(reports_bp)
app.register_blueprint(settings_bp)
app.register_blueprint(connections_bp)
app.register_blueprint(payments_bp)
app.register_blueprint(support_bp)
app.register_blueprint(feedback_bp)
app.register_blueprint(ads_bp)
app.register_blueprint(blocks_bp)
app.register_blueprint(network_bp)
from routers_public import public_bp
app.register_blueprint(public_bp)
from routers_branding import branding_bp
app.register_blueprint(branding_bp)
from routers_email import email_bp
app.register_blueprint(email_bp)
from routers_chat import chat_bp
app.register_blueprint(chat_bp)
from routers_community import community_bp
app.register_blueprint(community_bp)


@app.get("/api/health/speed")
def health_speed():
    """How long one trip from this server to the database takes."""
    import time
    from sqlalchemy import text
    with engine.connect() as c:
        c.execute(text("SELECT 1"))  # open the connection first
        start = time.time()
        for _ in range(3):
            c.execute(text("SELECT 1"))
        return {"database_ms": round((time.time() - start) / 3 * 1000)}


@app.get("/api/health")
def health():
    return {"status": "ok"}


import os
if os.environ.get("WERKZEUG_RUN_MAIN") != "true":
    start_welcome_email_scheduler()
    start_job_scheduler()
    from keep_awake import start_keep_awake
    start_keep_awake()
    from speed_indexes import start_speed_indexes
    start_speed_indexes()

if __name__ == "__main__":
    app.run(host="0.0.0.0", port=8000, debug=True)
