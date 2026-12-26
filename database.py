import os
import time
from sqlalchemy import create_engine, event, exc
from sqlalchemy.ext.declarative import declarative_base
from sqlalchemy.orm import sessionmaker
from dotenv import load_dotenv

load_dotenv()

DATABASE_URL = os.getenv("DATABASE_URL", "sqlite:///./creet.db")

if DATABASE_URL.startswith("sqlite"):
    connect_args = {"check_same_thread": False}
elif DATABASE_URL.startswith("mysql"):
    connect_args = {"ssl": {}}
else:
    connect_args = {}

if DATABASE_URL.startswith(("postgres://", "postgresql://")):
    import ssl
    DATABASE_URL = "postgresql+pg8000://" + DATABASE_URL.split("://", 1)[1]
    ctx = ssl.create_default_context()
    ctx.check_hostname = False
    ctx.verify_mode = ssl.CERT_NONE  # encrypted, certificate not verified
    # without a time limit a dropped connection can leave a request waiting for ever
    connect_args = {"ssl_context": ctx, "timeout": 30}

engine = create_engine(DATABASE_URL, connect_args=connect_args, pool_recycle=280, pool_size=6, max_overflow=6, pool_timeout=20)


@event.listens_for(engine, "checkin")
def _rested(dbapi_connection, record):
    record.info["rested_at"] = time.time()


@event.listens_for(engine, "checkout")
def _check_if_rested(dbapi_connection, record, proxy):
    """A test query on every request costs a full trip to the database, so only test after a rest."""
    if time.time() - record.info.get("rested_at", time.time()) < 30:
        return
    try:
        cursor = dbapi_connection.cursor()
        cursor.execute("SELECT 1")
        cursor.close()
        dbapi_connection.rollback()
    except Exception as e:
        raise exc.DisconnectionError() from e  # the pool opens a fresh one

SessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=engine)
Base = declarative_base()


def get_db():
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()
