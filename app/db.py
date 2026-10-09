from contextlib import contextmanager

from sqlalchemy import create_engine, event
from sqlalchemy.orm import DeclarativeBase, Session, sessionmaker

from app import paths


class Base(DeclarativeBase):
    pass


_engine = None
_SessionLocal: sessionmaker | None = None


def get_engine():
    global _engine, _SessionLocal
    if _engine is None:
        paths.data_dir().mkdir(parents=True, exist_ok=True)
        _engine = create_engine(
            f"sqlite:///{paths.db_path()}",
            connect_args={"check_same_thread": False},
        )

        @event.listens_for(_engine, "connect")
        def _set_sqlite_pragma(dbapi_connection, _):
            cursor = dbapi_connection.cursor()
            cursor.execute("PRAGMA foreign_keys=ON")
            # The app writes from several threads at once — the request handler,
            # the job worker and the scheduler. In SQLite's default rollback
            # journal a writer blocks readers and any contending write fails
            # INSTANTLY with "database is locked". WAL lets readers carry on
            # during a write, and busy_timeout makes a contending writer wait
            # its turn (up to 15s) instead of erroring out.
            cursor.execute("PRAGMA journal_mode=WAL")
            cursor.execute("PRAGMA busy_timeout=15000")
            cursor.execute("PRAGMA synchronous=NORMAL")
            cursor.close()

        _SessionLocal = sessionmaker(bind=_engine, expire_on_commit=False)
    return _engine


# Columns added after a table first shipped; create_all won't add them to an
# existing SQLite db, so we ALTER TABLE here. (table, column, DDL)
_COLUMN_MIGRATIONS = [
    ("listings", "offer_id", "ALTER TABLE listings ADD COLUMN offer_id VARCHAR(80) DEFAULT ''"),
    ("items", "material", "ALTER TABLE items ADD COLUMN material VARCHAR(60) DEFAULT ''"),
    ("items", "country_of_origin",
     "ALTER TABLE items ADD COLUMN country_of_origin VARCHAR(60) DEFAULT ''"),
    ("items", "quantity_sold", "ALTER TABLE items ADD COLUMN quantity_sold INTEGER DEFAULT 0"),
    ("items", "verified", "ALTER TABLE items ADD COLUMN verified BOOLEAN DEFAULT 0"),
    ("items", "verified_at", "ALTER TABLE items ADD COLUMN verified_at DATETIME"),
    ("items", "custom_sku", "ALTER TABLE items ADD COLUMN custom_sku VARCHAR(60) DEFAULT ''"),
    ("items", "hidden", "ALTER TABLE items ADD COLUMN hidden BOOLEAN DEFAULT 0"),
    ("items", "in_review", "ALTER TABLE items ADD COLUMN in_review BOOLEAN DEFAULT 0"),
    ("items", "photos_updated_at", "ALTER TABLE items ADD COLUMN photos_updated_at DATETIME"),
    ("items", "needs_relist", "ALTER TABLE items ADD COLUMN needs_relist BOOLEAN DEFAULT 0"),
    ("items", "photos_replaced", "ALTER TABLE items ADD COLUMN photos_replaced BOOLEAN DEFAULT 0"),
    ("items", "cost", "ALTER TABLE items ADD COLUMN cost NUMERIC(10, 2)"),
    ("photos", "ebay_url", "ALTER TABLE photos ADD COLUMN ebay_url VARCHAR(400) DEFAULT ''"),
    ("listings", "sold_units", "ALTER TABLE listings ADD COLUMN sold_units INTEGER DEFAULT 0"),
    ("items", "price_dropped_at", "ALTER TABLE items ADD COLUMN price_dropped_at DATETIME"),
    ("items", "takedown_reason", "ALTER TABLE items ADD COLUMN takedown_reason VARCHAR(120) DEFAULT ''"),
    ("listings", "missing_since", "ALTER TABLE listings ADD COLUMN missing_since DATETIME"),
    ("items", "lot_id", "ALTER TABLE items ADD COLUMN lot_id INTEGER"),
    ("listings", "seller_account",
     "ALTER TABLE listings ADD COLUMN seller_account VARCHAR(64) DEFAULT ''"),
    ("listings", "account_id",
     "ALTER TABLE listings ADD COLUMN account_id INTEGER "
     "REFERENCES vinted_accounts(id) ON DELETE SET NULL"),
    ("vinted_sales", "account_id",
     "ALTER TABLE vinted_sales ADD COLUMN account_id INTEGER "
     "REFERENCES vinted_accounts(id) ON DELETE SET NULL"),
    ("jobs", "payload", "ALTER TABLE jobs ADD COLUMN payload VARCHAR(120) DEFAULT ''"),
    ("items", "vinted_specifics",
     "ALTER TABLE items ADD COLUMN vinted_specifics TEXT DEFAULT ''"),
    ("items", "ready_to_list",
     "ALTER TABLE items ADD COLUMN ready_to_list BOOLEAN DEFAULT 0"),
    ("items", "title_ebay",
     "ALTER TABLE items ADD COLUMN title_ebay VARCHAR(80) DEFAULT ''"),
    ("items", "title_vinted",
     "ALTER TABLE items ADD COLUMN title_vinted VARCHAR(100) DEFAULT ''"),
    ("jobs", "account_id",
     "ALTER TABLE jobs ADD COLUMN account_id INTEGER "
     "REFERENCES vinted_accounts(id) ON DELETE SET NULL"),
]


def _migrate(engine) -> None:
    from sqlalchemy import text

    with engine.begin() as conn:
        for table, column, ddl in _COLUMN_MIGRATIONS:
            cols = [row[1] for row in conn.execute(text(f"PRAGMA table_info({table})"))]
            if cols and column not in cols:
                conn.execute(text(ddl))


def init_db() -> None:
    from app import models  # noqa: F401  (register tables)

    engine = get_engine()
    Base.metadata.create_all(engine)
    _migrate(engine)

    # Make sure there's always one Vinted account row, seeded from config.yaml,
    # and that pre-multi-account listings belong to it.
    from app.accounts import bootstrap_accounts
    bootstrap_accounts()


def get_session():
    """FastAPI dependency."""
    get_engine()
    session: Session = _SessionLocal()
    try:
        yield session
    finally:
        session.close()


@contextmanager
def session_scope():
    """Session for background threads (Vinted tasks, scheduler jobs)."""
    get_engine()
    session: Session = _SessionLocal()
    try:
        yield session
        session.commit()
    except Exception:
        session.rollback()
        raise
    finally:
        session.close()


def reset_engine_for_tests() -> None:
    global _engine, _SessionLocal
    if _engine is not None:
        _engine.dispose()
    _engine = None
    _SessionLocal = None
