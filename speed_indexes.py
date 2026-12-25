"""Database indexes so lists stay fast as data grows. Safe to run on every start."""
import threading

from sqlalchemy import text

from database import engine

INDEXES = [
    ("notifications", "user_id, created_at"),
    ("messages", "conversation_id, id"),
    ("conversations", "user_a_id"),
    ("conversations", "user_b_id"),
    ("listings", "kind, status, created_at"),
    ("listings", "seller_id"),
    ("comments", "listing_id"),
    ("posts", "author_id"),
    ("post_likes", "post_id"),
    ("post_comments", "post_id"),
    ("follows", "follower_id"),
    ("follows", "followed_id"),
    ("support_messages", "conversation_id, id"),
    ("support_conversations", "user_id"),
    ("support_tickets", "conversation_id"),
    ("support_tickets", "status"),
]


def _create():
    if engine.dialect.name not in ("postgresql", "sqlite"):
        return
    for table, cols in INDEXES:
        name = "ix_fast_" + table + "_" + cols.replace(", ", "_")
        try:
            with engine.begin() as c:
                c.execute(text(f"CREATE INDEX IF NOT EXISTS {name} ON {table} ({cols})"))
        except Exception as e:
            print(f"[INDEX] {name}: {e}")


def start_speed_indexes():
    threading.Thread(target=_create, daemon=True).start()
