import json
from datetime import datetime

from sqlalchemy import create_engine, event, inspect, text, update
from sqlalchemy.orm import sessionmaker, Session
from app.config import settings
from app.models import Base, DeviceDisplayConfig, Pairing, PaymentIntent, Session as PhotoSession, Setting, utcnow

connect_args = {}
if settings.DATABASE_URL.startswith("sqlite"):
    connect_args["check_same_thread"] = False

engine = create_engine(
    settings.DATABASE_URL,
    connect_args=connect_args,
    pool_pre_ping=True
)

if settings.DATABASE_URL.startswith("sqlite"):
    @event.listens_for(engine, "connect")
    def set_sqlite_pragma(dbapi_connection, connection_record):
        cursor = dbapi_connection.cursor()
        cursor.execute("PRAGMA foreign_keys=ON")
        cursor.close()

SessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=engine)

def get_db():
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()

def init_db():
    """Create all tables and seed default settings if not exists."""
    Base.metadata.create_all(bind=engine)
    migrate_session_pricing(engine)
    
    defaults = {
        "price_per_session_vnd": str(settings.DEFAULT_PRICE_PER_SESSION_VND),
        "shots": str(settings.DEFAULT_SHOTS),
        "countdown_first_s": str(settings.DEFAULT_COUNTDOWN_FIRST_S),
        "countdown_next_s": str(settings.DEFAULT_COUNTDOWN_NEXT_S),
        "max_sessions_per_pairing": str(settings.DEFAULT_MAX_SESSIONS_PER_PAIRING),
        "topup_min_vnd": str(settings.DEFAULT_TOPUP_MIN_VND),
        "topup_max_vnd": str(settings.DEFAULT_TOPUP_MAX_VND),
        "guest_retention_hours": str(settings.DEFAULT_GUEST_RETENTION_HOURS),
        "pairing_code_ttl_s": str(settings.DEFAULT_PAIRING_CODE_TTL_S),
        "pairing_idle_timeout_min": str(settings.DEFAULT_PAIRING_IDLE_TIMEOUT_MIN),
        "hold_ttl_min": str(settings.DEFAULT_HOLD_TTL_MIN),
        "otp_ttl_s": str(settings.DEFAULT_OTP_TTL_S),
        "direct_pay_ttl_min": str(settings.DEFAULT_DIRECT_PAY_TTL_MIN),
    }
    
    with SessionLocal() as db:
        for k, v in defaults.items():
            existing = db.query(Setting).filter(Setting.key == k).first()
            if not existing:
                db.add(Setting(key=k, value=v))
        db.flush()
        migrate_shared_session_price(db)
        db.commit()

def get_setting_int(db: Session, key: str, default: int) -> int:
    record = db.query(Setting).filter(Setting.key == key).first()
    if record:
        try:
            return int(record.value)
        except ValueError:
            pass
    return default

def get_setting_str(db: Session, key: str, default: str) -> str:
    record = db.query(Setting).filter(Setting.key == key).first()
    if record:
        return record.value
    return default


def migrate_session_pricing(bind):
    """Add nullable snapshot columns for existing SQLite and PostgreSQL installs."""
    columns = {
        "device_display_configs": {"price_per_session_vnd": "BIGINT"},
        "payment_intents": {"unit_price_vnd": "BIGINT", "purchased_sessions": "INTEGER"},
        "pairings": {"unit_price_vnd": "BIGINT"},
        "sessions": {
            "held_price_vnd": "BIGINT",
            "direct_payment_id": "VARCHAR REFERENCES payment_intents(id)",
        },
    }
    with bind.begin() as conn:
        if conn.dialect.name == "postgresql":
            conn.execute(text("SELECT pg_advisory_xact_lock(712389401)"))
        inspector = inspect(conn)
        for table, additions in columns.items():
            existing = {column["name"] for column in inspector.get_columns(table)}
            for name, sql_type in additions.items():
                if name not in existing:
                    conn.execute(text(f"ALTER TABLE {table} ADD COLUMN {name} {sql_type}"))


def default_session_price(db: Session) -> int:
    price = get_setting_int(db, SESSION_PRICE_KEY, settings.DEFAULT_PRICE_PER_SESSION_VND)
    return min(MAX_SESSION_PRICE_VND, max(1, price))


SESSION_PRICE_KEY = "price_per_session_vnd"
SESSION_PRICE_REVISION_KEY = "session_price_revision"
MAX_SESSION_PRICE_VND = 1_000_000_000


def session_price_config(db: Session) -> tuple[int, int, datetime | None]:
    rows = dict(db.query(Setting.key, Setting.value).filter(
        Setting.key.in_((SESSION_PRICE_KEY, SESSION_PRICE_REVISION_KEY)),
    ).all())
    try:
        price = int(rows.get(SESSION_PRICE_KEY, settings.DEFAULT_PRICE_PER_SESSION_VND))
    except ValueError:
        price = settings.DEFAULT_PRICE_PER_SESSION_VND
    price = min(MAX_SESSION_PRICE_VND, max(1, price))
    revision = json.loads(rows.get(SESSION_PRICE_REVISION_KEY, "{}"))
    updated_at = revision.get("updated_at")
    return price, revision.get("revision", 0), datetime.fromisoformat(updated_at) if updated_at else None


def lock_session_price(db: Session) -> Setting:
    if db.get_bind().dialect.name == "sqlite":
        db.execute(update(Setting).where(Setting.key == SESSION_PRICE_KEY).values(value=Setting.value))
    return db.get(Setting, SESSION_PRICE_KEY, with_for_update=True, populate_existing=True)


def update_session_price(db: Session, price_row: Setting, price: int) -> None:
    if price == default_session_price(db):
        return
    revision_row = db.get(Setting, SESSION_PRICE_REVISION_KEY)
    revision = json.loads(revision_row.value)["revision"] if revision_row else 0
    if revision_row is None:
        revision_row = Setting(key=SESSION_PRICE_REVISION_KEY)
        db.add(revision_row)
    revision_row.value = json.dumps({"revision": revision + 1, "updated_at": utcnow().isoformat()})
    price_row.value = str(price)


def migrate_shared_session_price(db: Session) -> None:
    """Adopt the latest booth price once and retain legacy payment quotes."""
    price_row = lock_session_price(db)
    if db.get(Setting, SESSION_PRICE_REVISION_KEY):
        return

    previous_price = default_session_price(db)
    db.query(PhotoSession).filter(
        PhotoSession.status == "started", PhotoSession.held_price_vnd.is_(None),
    ).update({PhotoSession.held_price_vnd: previous_price})
    db.query(PaymentIntent).filter(
        PaymentIntent.kind == "direct_pay", PaymentIntent.unit_price_vnd.is_(None),
    ).update({PaymentIntent.unit_price_vnd: previous_price})
    db.query(Pairing).filter(
        Pairing.planned_sessions.is_not(None), Pairing.unit_price_vnd.is_(None),
    ).update({Pairing.unit_price_vnd: previous_price})

    latest_config = db.query(DeviceDisplayConfig).filter(
        DeviceDisplayConfig.price_per_session_vnd.between(1, MAX_SESSION_PRICE_VND)
    ).order_by(DeviceDisplayConfig.updated_at.desc(), DeviceDisplayConfig.device_id).first()
    if latest_config and latest_config.price_per_session_vnd != previous_price:
        update_session_price(db, price_row, latest_config.price_per_session_vnd)
    else:
        db.add(Setting(key=SESSION_PRICE_REVISION_KEY, value='{"revision": 0}'))


def lock_row(db: Session, model, row_id: str):
    if db.get_bind().dialect.name == "sqlite":
        # SQLite serializes writes. Acquire the write lock before reading the row.
        db.execute(update(model).where(model.id == row_id).values(id=model.id))
    return db.get(model, row_id, with_for_update=True, populate_existing=True)
