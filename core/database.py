import json
import logging
import re
import sqlite3
import threading
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterator


logger = logging.getLogger(__name__)

BASE_DIR = Path(__file__).resolve().parent.parent
DATA_DIR = BASE_DIR / "data"
DB_PATH = DATA_DIR / "edge.db"

DATA_DIR.mkdir(parents=True, exist_ok=True)

DATABASE_TIMEOUT_SECONDS = 30.0
DATABASE_BUSY_TIMEOUT_MS = 30_000
SCHEMA_VERSION = 2

_IDENTIFIER_PATTERN = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
_PRAGMA_LOCK = threading.Lock()
_WAL_CONFIGURED = False


def _validate_identifier(value: str) -> str:
    """Validate an internal SQLite table or column identifier."""
    normalized = str(value or "").strip()
    if not _IDENTIFIER_PATTERN.fullmatch(normalized):
        raise ValueError(f"Unsafe SQLite identifier: {value!r}")
    return normalized


def _configure_connection(conn: sqlite3.Connection) -> None:
    """Apply connection-level SQLite safety and concurrency settings."""
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute(f"PRAGMA busy_timeout = {DATABASE_BUSY_TIMEOUT_MS}")
    conn.execute("PRAGMA synchronous = NORMAL")
    conn.execute("PRAGMA temp_store = MEMORY")


def _ensure_wal_mode(conn: sqlite3.Connection) -> None:
    """Enable WAL once per application process."""
    global _WAL_CONFIGURED

    if _WAL_CONFIGURED:
        return

    with _PRAGMA_LOCK:
        if _WAL_CONFIGURED:
            return

        row = conn.execute("PRAGMA journal_mode = WAL").fetchone()
        journal_mode = str(row[0] if row else "").lower()

        if journal_mode != "wal":
            logger.warning(
                "SQLite requested WAL mode but reported journal_mode=%s",
                journal_mode or "unknown",
            )

        _WAL_CONFIGURED = True


def get_connection(*, read_only: bool = False) -> sqlite3.Connection:
    """
    Return a fully configured SQLite connection.

    Existing Nexora modules can continue calling get_connection() unchanged.
    """
    DATA_DIR.mkdir(parents=True, exist_ok=True)

    if read_only:
        if not DB_PATH.exists():
            raise FileNotFoundError(f"Database does not exist: {DB_PATH}")

        conn = sqlite3.connect(
            f"file:{DB_PATH.as_posix()}?mode=ro",
            timeout=DATABASE_TIMEOUT_SECONDS,
            uri=True,
            check_same_thread=False,
        )
    else:
        conn = sqlite3.connect(
            DB_PATH,
            timeout=DATABASE_TIMEOUT_SECONDS,
            check_same_thread=False,
        )

    _configure_connection(conn)

    if not read_only:
        _ensure_wal_mode(conn)

    return conn


@contextmanager
def database_transaction(
    *,
    immediate: bool = False,
) -> Iterator[sqlite3.Connection]:
    """
    Provide a safe transaction boundary with automatic rollback.

    Use immediate=True for balance or position updates that must reserve
    SQLite's write lock before reading mutable state.
    """
    conn = get_connection()

    try:
        conn.execute("BEGIN IMMEDIATE" if immediate else "BEGIN")
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def add_column_if_missing(
    cur: sqlite3.Cursor,
    table_name: str,
    column_name: str,
    column_definition: str,
) -> None:
    table = _validate_identifier(table_name)
    column = _validate_identifier(column_name)

    cur.execute(f'PRAGMA table_info("{table}")')
    columns = [row["name"] for row in cur.fetchall()]

    if column not in columns:
        cur.execute(
            f'ALTER TABLE "{table}" ADD COLUMN "{column}" {column_definition}'
        )


def _safe_float(value: Any, default: float = 0.0) -> float:
    try:
        if value is None:
            return default

        return float(value)

    except (TypeError, ValueError):
        return default


def _safe_int(value: Any, default: int = 0) -> int:
    try:
        if value is None:
            return default

        return int(float(value))

    except (TypeError, ValueError):
        return default


def _json_dumps(value: Any) -> str:
    """
    Serialize database metadata safely.

    default=str prevents unusual values such as datetime objects
    from crashing snapshot storage.
    """
    try:
        return json.dumps(value, default=str)

    except (TypeError, ValueError):
        return json.dumps({})


def init_db() -> None:
    """
    Initialize Nexora and apply its baseline schema migration once.

    Existing databases without schema_migrations are upgraded on the first
    startup after this file is installed. Future startups skip the repeated
    table-by-table column scans.
    """
    conn = get_connection()

    try:
        cur = conn.cursor()

        cur.execute(
            """
            CREATE TABLE IF NOT EXISTS schema_migrations (
                version INTEGER PRIMARY KEY,
                description TEXT NOT NULL,
                applied_at INTEGER NOT NULL
            )
            """
        )

        migration = cur.execute(
            """
            SELECT version
            FROM schema_migrations
            WHERE version = ?
            """,
            (1,),
        ).fetchone()

        if migration is None:
            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS markets (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    condition_id TEXT UNIQUE,
                    question TEXT,
                    slug TEXT,
                    active INTEGER,
                    closed INTEGER,
                    volume REAL,
                    liquidity REAL,
                    raw_json TEXT,
                    created_at INTEGER,
                    updated_at INTEGER
                )
                """
            )

            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS market_snapshots (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    condition_id TEXT,
                    volume REAL,
                    liquidity REAL,
                    timestamp INTEGER
                )
                """
            )

            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS wallets (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    wallet_address TEXT UNIQUE,
                    total_trades INTEGER DEFAULT 0,
                    wins INTEGER DEFAULT 0,
                    losses INTEGER DEFAULT 0,
                    win_rate REAL DEFAULT 0,
                    roi REAL DEFAULT 0,
                    score REAL DEFAULT 0,
                    first_seen INTEGER,
                    last_seen INTEGER
                )
                """
            )

            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS trades (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    trade_id TEXT UNIQUE,
                    wallet_address TEXT,
                    condition_id TEXT,
                    market_slug TEXT,
                    side TEXT,
                    outcome TEXT,
                    price REAL,
                    size REAL,
                    timestamp INTEGER,
                    raw_json TEXT
                )
                """
            )

            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS signals (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    signal_uuid TEXT UNIQUE,
                    condition_id TEXT,
                    market_slug TEXT,
                    outcome TEXT,
                    side TEXT,
                    status TEXT DEFAULT 'NEW',
                    confidence REAL DEFAULT 0,
                    conviction_score REAL DEFAULT 0,
                    pressure_score REAL DEFAULT 0,
                    convergence_score REAL DEFAULT 0,
                    opposition_penalty REAL DEFAULT 0,
                    wallet_count INTEGER DEFAULT 0,
                    avg_wallet_score REAL DEFAULT 0,
                    total_size REAL DEFAULT 0,
                    avg_entry REAL DEFAULT 0,
                    created_at INTEGER,
                    updated_at INTEGER,
                    resolved_at INTEGER,
                    raw_json TEXT
                )
                """
            )

            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS signal_events (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    signal_uuid TEXT,
                    event_type TEXT,
                    old_status TEXT,
                    new_status TEXT,
                    old_confidence REAL,
                    new_confidence REAL,
                    details_json TEXT,
                    created_at INTEGER
                )
                """
            )

            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS decision_history (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,

                    signal_uuid TEXT NOT NULL,
                    condition_id TEXT,
                    market_slug TEXT,

                    recommended_outcome TEXT,
                    trade_side TEXT,
                    signal_status TEXT,

                    decision_score REAL DEFAULT 0,
                    grade TEXT,
                    action TEXT,
                    confidence_label TEXT,
                    heat TEXT,

                    entry_price REAL DEFAULT 0,
                    entry_value REAL DEFAULT 0,

                    wallet_quality REAL DEFAULT 0,
                    wallet_participation REAL DEFAULT 0,
                    wallet_count INTEGER DEFAULT 0,

                    signal_confidence REAL DEFAULT 0,
                    pressure_score REAL DEFAULT 0,
                    convergence_score REAL DEFAULT 0,
                    opposition_score REAL DEFAULT 0,

                    components_json TEXT,
                    weighted_components_json TEXT,
                    reasons_json TEXT,
                    decision_json TEXT,

                    source_created_at INTEGER,
                    source_updated_at INTEGER,
                    snapshot_created_at INTEGER NOT NULL,

                    resolved_outcome TEXT,
                    was_correct INTEGER,
                    resolved_at INTEGER,

                    UNIQUE(signal_uuid, source_updated_at)
                )
                """
            )

            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS paper_accounts (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    account_name TEXT UNIQUE NOT NULL,
                    starting_bankroll REAL NOT NULL DEFAULT 10000,
                    cash_balance REAL NOT NULL DEFAULT 10000,
                    reserved_balance REAL NOT NULL DEFAULT 0,
                    realized_pnl REAL NOT NULL DEFAULT 0,
                    total_equity REAL NOT NULL DEFAULT 10000,
                    created_at INTEGER NOT NULL,
                    updated_at INTEGER NOT NULL
                )
                """
            )

            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS paper_positions (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    account_id INTEGER NOT NULL,
                    signal_uuid TEXT NOT NULL,
                    condition_id TEXT NOT NULL,
                    market_slug TEXT,
                    outcome TEXT NOT NULL,
                    opportunity_tier TEXT,
                    status TEXT NOT NULL DEFAULT 'OPEN',
                    decision_score REAL DEFAULT 0,
                    entry_value REAL DEFAULT 0,
                    wallet_quality REAL DEFAULT 0,
                    convergence_score REAL DEFAULT 0,
                    pressure_score REAL DEFAULT 0,
                    entry_price REAL NOT NULL,
                    current_price REAL,
                    exit_price REAL,
                    position_size REAL NOT NULL,
                    shares REAL NOT NULL,
                    unrealized_pnl REAL DEFAULT 0,
                    realized_pnl REAL DEFAULT 0,
                    roi_pct REAL DEFAULT 0,
                    opened_at INTEGER NOT NULL,
                    updated_at INTEGER NOT NULL,
                    closed_at INTEGER,
                    winning_outcome TEXT,
                    close_reason TEXT,
                    opportunity_json TEXT,
                    decision_json TEXT,
                    FOREIGN KEY(account_id) REFERENCES paper_accounts(id),
                    UNIQUE(account_id, signal_uuid)
                )
                """
            )

            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS paper_trades (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    account_id INTEGER NOT NULL,
                    position_id INTEGER NOT NULL,
                    signal_uuid TEXT,
                    condition_id TEXT,
                    market_slug TEXT,
                    outcome TEXT,
                    entry_price REAL,
                    exit_price REAL,
                    position_size REAL,
                    shares REAL,
                    realized_pnl REAL,
                    roi_pct REAL,
                    result TEXT,
                    close_reason TEXT,
                    opened_at INTEGER,
                    closed_at INTEGER NOT NULL,
                    FOREIGN KEY(account_id) REFERENCES paper_accounts(id),
                    FOREIGN KEY(position_id) REFERENCES paper_positions(id)
                )
                """
            )

            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS paper_trade_events (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    event_key TEXT UNIQUE NOT NULL,
                    account_id INTEGER,
                    position_id INTEGER,
                    signal_uuid TEXT,
                    condition_id TEXT,
                    market_slug TEXT,
                    outcome TEXT,
                    event_type TEXT NOT NULL,
                    risk_code TEXT,
                    reason TEXT,
                    position_size REAL DEFAULT 0,
                    entry_price REAL DEFAULT 0,
                    exit_price REAL DEFAULT 0,
                    realized_pnl REAL DEFAULT 0,
                    roi_pct REAL DEFAULT 0,
                    details_json TEXT,
                    created_at INTEGER NOT NULL,
                    FOREIGN KEY(account_id) REFERENCES paper_accounts(id),
                    FOREIGN KEY(position_id) REFERENCES paper_positions(id)
                )
                """
            )

            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS paper_equity_snapshots (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    account_id INTEGER NOT NULL,
                    cash_balance REAL NOT NULL,
                    reserved_balance REAL NOT NULL,
                    open_position_value REAL NOT NULL,
                    realized_pnl REAL NOT NULL,
                    unrealized_pnl REAL NOT NULL,
                    total_equity REAL NOT NULL,
                    snapshot_created_at INTEGER NOT NULL,
                    FOREIGN KEY(account_id) REFERENCES paper_accounts(id)
                )
                """
            )

            # Existing-table migrations
            add_column_if_missing(
                cur,
                "markets",
                "resolved",
                "INTEGER DEFAULT 0",
            )
            add_column_if_missing(
                cur,
                "markets",
                "winning_outcome",
                "TEXT",
            )
            add_column_if_missing(
                cur,
                "markets",
                "resolved_at",
                "INTEGER",
            )

            add_column_if_missing(
                cur,
                "trades",
                "resolved",
                "INTEGER DEFAULT 0",
            )
            add_column_if_missing(
                cur,
                "trades",
                "won",
                "INTEGER",
            )
            add_column_if_missing(
                cur,
                "trades",
                "resolved_at",
                "INTEGER",
            )

            add_column_if_missing(
                cur,
                "signals",
                "signal_uuid",
                "TEXT",
            )
            add_column_if_missing(
                cur,
                "signals",
                "outcome",
                "TEXT",
            )
            add_column_if_missing(
                cur,
                "signals",
                "confidence",
                "REAL DEFAULT 0",
            )
            add_column_if_missing(
                cur,
                "signals",
                "conviction_score",
                "REAL DEFAULT 0",
            )
            add_column_if_missing(
                cur,
                "signals",
                "pressure_score",
                "REAL DEFAULT 0",
            )
            add_column_if_missing(
                cur,
                "signals",
                "convergence_score",
                "REAL DEFAULT 0",
            )
            add_column_if_missing(
                cur,
                "signals",
                "opposition_penalty",
                "REAL DEFAULT 0",
            )
            add_column_if_missing(
                cur,
                "signals",
                "avg_wallet_score",
                "REAL DEFAULT 0",
            )
            add_column_if_missing(
                cur,
                "signals",
                "total_size",
                "REAL DEFAULT 0",
            )
            add_column_if_missing(
                cur,
                "signals",
                "resolved_at",
                "INTEGER",
            )
            add_column_if_missing(
                cur,
                "signals",
                "side",
                "TEXT",
            )
            add_column_if_missing(
                cur,
                "signals",
                "status",
                "TEXT DEFAULT 'NEW'",
            )
            add_column_if_missing(
                cur,
                "signals",
                "wallet_count",
                "INTEGER DEFAULT 0",
            )
            add_column_if_missing(
                cur,
                "signals",
                "avg_entry",
                "REAL DEFAULT 0",
            )
            add_column_if_missing(
                cur,
                "signals",
                "created_at",
                "INTEGER",
            )
            add_column_if_missing(
                cur,
                "signals",
                "updated_at",
                "INTEGER",
            )
            add_column_if_missing(
                cur,
                "signals",
                "raw_json",
                "TEXT",
            )

            # Existing indexes
            cur.execute(
                """
                CREATE INDEX IF NOT EXISTS idx_trades_condition
                ON trades(condition_id)
                """
            )
            cur.execute(
                """
                CREATE INDEX IF NOT EXISTS idx_trades_wallet
                ON trades(wallet_address)
                """
            )
            cur.execute(
                """
                CREATE INDEX IF NOT EXISTS idx_trades_timestamp
                ON trades(timestamp)
                """
            )
            cur.execute(
                """
                CREATE INDEX IF NOT EXISTS idx_signals_uuid
                ON signals(signal_uuid)
                """
            )
            cur.execute(
                """
                CREATE INDEX IF NOT EXISTS idx_signals_condition
                ON signals(condition_id)
                """
            )
            cur.execute(
                """
                CREATE INDEX IF NOT EXISTS idx_signals_status
                ON signals(status)
                """
            )
            cur.execute(
                """
                CREATE INDEX IF NOT EXISTS idx_signal_events_uuid
                ON signal_events(signal_uuid)
                """
            )

            # Decision-history indexes
            cur.execute(
                """
                CREATE INDEX IF NOT EXISTS idx_decision_history_signal
                ON decision_history(signal_uuid)
                """
            )
            cur.execute(
                """
                CREATE INDEX IF NOT EXISTS idx_decision_history_condition
                ON decision_history(condition_id)
                """
            )
            cur.execute(
                """
                CREATE INDEX IF NOT EXISTS idx_decision_history_score
                ON decision_history(decision_score DESC)
                """
            )
            cur.execute(
                """
                CREATE INDEX IF NOT EXISTS idx_decision_history_snapshot
                ON decision_history(snapshot_created_at DESC)
                """
            )
            cur.execute(
                """
                CREATE INDEX IF NOT EXISTS idx_decision_history_grade
                ON decision_history(grade)
                """
            )
            cur.execute(
                """
                CREATE INDEX IF NOT EXISTS idx_decision_history_resolved
                ON decision_history(was_correct)
                """
            )

            # Paper-trading indexes
            cur.execute("CREATE INDEX IF NOT EXISTS idx_paper_positions_account ON paper_positions(account_id)")
            cur.execute("CREATE INDEX IF NOT EXISTS idx_paper_positions_status ON paper_positions(status)")
            cur.execute("CREATE INDEX IF NOT EXISTS idx_paper_positions_condition ON paper_positions(condition_id)")
            cur.execute("CREATE INDEX IF NOT EXISTS idx_paper_positions_signal ON paper_positions(signal_uuid)")
            cur.execute("CREATE INDEX IF NOT EXISTS idx_paper_trades_account ON paper_trades(account_id)")
            cur.execute("CREATE INDEX IF NOT EXISTS idx_paper_trades_closed ON paper_trades(closed_at DESC)")
            cur.execute("CREATE INDEX IF NOT EXISTS idx_paper_trade_events_account ON paper_trade_events(account_id)")
            cur.execute("CREATE INDEX IF NOT EXISTS idx_paper_trade_events_position ON paper_trade_events(position_id)")
            cur.execute("CREATE INDEX IF NOT EXISTS idx_paper_trade_events_signal ON paper_trade_events(signal_uuid)")
            cur.execute("CREATE INDEX IF NOT EXISTS idx_paper_trade_events_type ON paper_trade_events(event_type)")
            cur.execute("CREATE INDEX IF NOT EXISTS idx_paper_trade_events_created ON paper_trade_events(created_at DESC)")
            cur.execute("CREATE INDEX IF NOT EXISTS idx_paper_equity_account ON paper_equity_snapshots(account_id, snapshot_created_at DESC)")

            now = int(time.time())
            cur.execute(
                """
                INSERT OR IGNORE INTO paper_accounts (
                    account_name, starting_bankroll, cash_balance, reserved_balance,
                    realized_pnl, total_equity, created_at, updated_at
                )
                VALUES (?, ?, ?, 0, 0, ?, ?, ?)
                """,
                ("Nexora Paper", 10000.0, 10000.0, 10000.0, now, now),
            )
            # Core-hardening composite indexes
            cur.execute(
                """
                CREATE INDEX IF NOT EXISTS idx_market_snapshots_condition_timestamp
                ON market_snapshots(condition_id, timestamp DESC)
                """
            )
            cur.execute(
                """
                CREATE INDEX IF NOT EXISTS idx_market_snapshots_timestamp
                ON market_snapshots(timestamp DESC)
                """
            )
            cur.execute(
                """
                CREATE INDEX IF NOT EXISTS idx_trades_condition_timestamp
                ON trades(condition_id, timestamp DESC)
                """
            )
            cur.execute(
                """
                CREATE INDEX IF NOT EXISTS idx_signals_status_updated
                ON signals(status, updated_at DESC)
                """
            )
            cur.execute(
                """
                CREATE INDEX IF NOT EXISTS idx_paper_positions_account_status
                ON paper_positions(account_id, status)
                """
            )

            cur.execute(
                """
                INSERT INTO schema_migrations (
                    version,
                    description,
                    applied_at
                )
                VALUES (?, ?, ?)
                """,
                (
                    1,
                    "Initial Nexora schema and core database hardening indexes",
                    int(time.time()),
                ),
            )

        maintenance_migration = cur.execute(
            """
            SELECT version
            FROM schema_migrations
            WHERE version = 2
            """
        ).fetchone()

        if maintenance_migration is None:
            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS database_maintenance_runs (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    operation TEXT NOT NULL,
                    status TEXT NOT NULL,
                    cutoff_timestamp INTEGER,
                    requested_max_rows INTEGER DEFAULT 0,
                    affected_rows INTEGER DEFAULT 0,
                    duration_ms REAL DEFAULT 0,
                    details_json TEXT,
                    started_at INTEGER NOT NULL,
                    completed_at INTEGER
                )
                """
            )
            cur.execute(
                """
                CREATE INDEX IF NOT EXISTS idx_database_maintenance_started
                ON database_maintenance_runs(started_at DESC)
                """
            )
            cur.execute(
                """
                INSERT INTO schema_migrations (
                    version,
                    description,
                    applied_at
                )
                VALUES (?, ?, ?)
                """,
                (
                    2,
                    "Database retention and maintenance run tracking",
                    int(time.time()),
                ),
            )

        regime_migration = cur.execute(
            "SELECT version FROM schema_migrations WHERE version = 3"
        ).fetchone()
        if regime_migration is None:
            existing_columns = {
                row["name"]
                for row in cur.execute("PRAGMA table_info(paper_positions)").fetchall()
            }
            regime_columns = {
                "regime_key": "TEXT",
                "regime_label": "TEXT",
                "regime_confidence": "REAL DEFAULT 0",
                "regime_json": "TEXT",
            }
            for column_name, column_type in regime_columns.items():
                if column_name not in existing_columns:
                    cur.execute(
                        f"ALTER TABLE paper_positions ADD COLUMN {column_name} {column_type}"
                    )
            cur.execute(
                "CREATE INDEX IF NOT EXISTS idx_paper_positions_regime ON paper_positions(regime_key, opened_at DESC)"
            )
            cur.execute(
                "INSERT INTO schema_migrations(version, description, applied_at) VALUES (?, ?, ?)",
                (3, "Add entry-time regime labels to paper positions", int(time.time())),
            )

        conn.commit()

    except Exception:
        conn.rollback()
        logger.exception("Nexora database initialization failed")
        raise

    finally:
        conn.close()


def get_database_health(
    *,
    run_integrity_check: bool = False,
) -> dict[str, Any]:
    """
    Return database-health data for a future system endpoint.

    The full integrity check is optional because it can be expensive on a
    multi-gigabyte database.
    """
    conn = get_connection(read_only=True)

    try:
        journal_mode = conn.execute("PRAGMA journal_mode").fetchone()
        foreign_keys = conn.execute("PRAGMA foreign_keys").fetchone()
        page_count = conn.execute("PRAGMA page_count").fetchone()
        page_size = conn.execute("PRAGMA page_size").fetchone()
        freelist_count = conn.execute("PRAGMA freelist_count").fetchone()

        try:
            schema_version = conn.execute(
                "SELECT COALESCE(MAX(version), 0) FROM schema_migrations"
            ).fetchone()
            resolved_schema_version = int(schema_version[0] if schema_version else 0)
        except sqlite3.OperationalError:
            resolved_schema_version = 0

        pages = int(page_count[0] if page_count else 0)
        bytes_per_page = int(page_size[0] if page_size else 0)
        free_pages = int(freelist_count[0] if freelist_count else 0)

        result: dict[str, Any] = {
            "path": str(DB_PATH),
            "exists": DB_PATH.exists(),
            "size_bytes": DB_PATH.stat().st_size if DB_PATH.exists() else 0,
            "journal_mode": str(
                journal_mode[0] if journal_mode else "unknown"
            ).lower(),
            "foreign_keys": bool(
                int(foreign_keys[0] if foreign_keys else 0)
            ),
            "busy_timeout_ms": DATABASE_BUSY_TIMEOUT_MS,
            "page_count": pages,
            "page_size_bytes": bytes_per_page,
            "allocated_bytes": pages * bytes_per_page,
            "free_pages": free_pages,
            "free_bytes": free_pages * bytes_per_page,
            "schema_version": resolved_schema_version,
        }

        if run_integrity_check:
            integrity = conn.execute("PRAGMA integrity_check").fetchone()
            result["integrity_check"] = (
                str(integrity[0]) if integrity else "unknown"
            )

        return result

    finally:
        conn.close()



def _format_bytes(size_bytes: int) -> str:
    """Return a compact human-readable byte count."""
    size = float(max(0, size_bytes))
    units = ("B", "KB", "MB", "GB", "TB")

    for unit in units:
        if size < 1024.0 or unit == units[-1]:
            return f"{size:.2f} {unit}"
        size /= 1024.0

    return f"{size:.2f} TB"


def get_database_report(
    *,
    include_table_rows: bool = False,
    include_integrity_check: bool = False,
) -> dict[str, Any]:
    """
    Build Nexora's database health and capacity report.

    The default report is intentionally lightweight. Exact table row counts
    and a full integrity check are opt-in because both can be expensive on a
    multi-gigabyte SQLite database.
    """
    started_at = time.perf_counter()
    health = get_database_health(
        run_integrity_check=include_integrity_check,
    )

    wal_path = Path(f"{DB_PATH}-wal")
    shm_path = Path(f"{DB_PATH}-shm")

    conn = get_connection(read_only=True)

    try:
        table_rows = conn.execute(
            """
            SELECT name
            FROM sqlite_master
            WHERE type = 'table'
              AND name NOT LIKE 'sqlite_%'
            ORDER BY name
            """
        ).fetchall()

        index_rows = conn.execute(
            """
            SELECT name, tbl_name
            FROM sqlite_master
            WHERE type = 'index'
              AND name NOT LIKE 'sqlite_%'
            ORDER BY tbl_name, name
            """
        ).fetchall()

        tables: list[dict[str, Any]] = [
            {
                "name": str(row["name"]),
                "row_count": None,
                "size_bytes": None,
                "size_human": None,
            }
            for row in table_rows
        ]

        indexes = [
            {
                "name": str(row["name"]),
                "table": str(row["tbl_name"]),
            }
            for row in index_rows
        ]

        # sqlite_stat1 appears only after ANALYZE has been run.
        analyzed = conn.execute(
            """
            SELECT COUNT(*) AS count
            FROM sqlite_master
            WHERE type = 'table' AND name = 'sqlite_stat1'
            """
        ).fetchone()

        analyze_available = bool(int(analyzed["count"] or 0))

        # dbstat provides page-level size attribution and is usually available
        # in standard Python SQLite builds. Failure is non-fatal.
        sizes_available = False

        try:
            size_rows = conn.execute(
                """
                SELECT
                    name,
                    SUM(pgsize) AS size_bytes
                FROM dbstat
                GROUP BY name
                """
            ).fetchall()

            sizes_by_name = {
                str(row["name"]): int(row["size_bytes"] or 0)
                for row in size_rows
            }

            for table in tables:
                size_bytes = sizes_by_name.get(table["name"])

                if size_bytes is not None:
                    table["size_bytes"] = size_bytes
                    table["size_human"] = _format_bytes(size_bytes)

            sizes_available = True

        except sqlite3.DatabaseError:
            logger.info(
                "SQLite dbstat is unavailable; table-size attribution skipped"
            )

        if include_table_rows:
            for table in tables:
                table_name = _validate_identifier(table["name"])
                row = conn.execute(
                    f'SELECT COUNT(*) AS count FROM "{table_name}"'
                ).fetchone()
                table["row_count"] = int(row["count"] or 0)

        tables.sort(
            key=lambda item: (
                item["size_bytes"] is not None,
                item["size_bytes"] or 0,
            ),
            reverse=True,
        )

        database_size = int(health.get("size_bytes") or 0)
        allocated_bytes = int(health.get("allocated_bytes") or 0)
        free_bytes = int(health.get("free_bytes") or 0)
        fragmentation_pct = (
            round((free_bytes / allocated_bytes) * 100, 2)
            if allocated_bytes > 0
            else 0.0
        )

        largest_table = tables[0] if tables else None
        recommendations: list[dict[str, str]] = []

        if str(health.get("journal_mode") or "").lower() != "wal":
            recommendations.append(
                {
                    "severity": "high",
                    "code": "ENABLE_WAL",
                    "message": "SQLite is not currently reporting WAL mode.",
                }
            )

        if not bool(health.get("foreign_keys")):
            recommendations.append(
                {
                    "severity": "high",
                    "code": "ENABLE_FOREIGN_KEYS",
                    "message": "Foreign-key enforcement is disabled on this connection.",
                }
            )

        if database_size >= 2 * 1024**3:
            recommendations.append(
                {
                    "severity": "medium",
                    "code": "ADD_RETENTION_POLICY",
                    "message": (
                        "The database exceeds 2 GB. Snapshot retention and "
                        "aggregation should be enabled next."
                    ),
                }
            )

        if fragmentation_pct >= 20:
            recommendations.append(
                {
                    "severity": "medium",
                    "code": "REVIEW_VACUUM",
                    "message": (
                        f"Approximately {fragmentation_pct}% of allocated pages "
                        "are free. Review incremental or scheduled VACUUM."
                    ),
                }
            )

        if not analyze_available:
            recommendations.append(
                {
                    "severity": "low",
                    "code": "RUN_ANALYZE",
                    "message": (
                        "SQLite planner statistics are not present. Run ANALYZE "
                        "during a maintenance window."
                    ),
                }
            )

        if not recommendations:
            recommendations.append(
                {
                    "severity": "info",
                    "code": "HEALTHY",
                    "message": "No immediate database-health action is required.",
                }
            )

        report = {
            "status": "ok",
            "generated_at": int(time.time()),
            "duration_ms": round(
                (time.perf_counter() - started_at) * 1000,
                2,
            ),
            "database": {
                **health,
                "size_human": _format_bytes(database_size),
                "wal_size_bytes": (
                    wal_path.stat().st_size if wal_path.exists() else 0
                ),
                "wal_size_human": _format_bytes(
                    wal_path.stat().st_size if wal_path.exists() else 0
                ),
                "shm_size_bytes": (
                    shm_path.stat().st_size if shm_path.exists() else 0
                ),
                "shm_size_human": _format_bytes(
                    shm_path.stat().st_size if shm_path.exists() else 0
                ),
                "fragmentation_pct": fragmentation_pct,
                "analyze_statistics_present": analyze_available,
            },
            "inventory": {
                "table_count": len(tables),
                "index_count": len(indexes),
                "table_sizes_available": sizes_available,
                "exact_row_counts_included": include_table_rows,
                "largest_table": largest_table,
            },
            "tables": tables,
            "indexes": indexes,
            "recommendations": recommendations,
        }

        return report

    finally:
        conn.close()

def save_decision_snapshot(
    signal: dict,
    decision: dict,
) -> bool:
    """
    Save one historical Decision Engine snapshot.

    Returns:
        True:
            A new snapshot was inserted.

        False:
            The snapshot already existed or lacked a signal UUID.

    The UNIQUE(signal_uuid, source_updated_at) constraint prevents
    ordinary dashboard refreshes from creating duplicate records.
    """
    if not isinstance(signal, dict):
        return False

    if not isinstance(decision, dict):
        return False

    signal_uuid = str(signal.get("signal_uuid") or "").strip()

    if not signal_uuid:
        return False

    components = decision.get("components", {})

    if not isinstance(components, dict):
        components = {}

    weighted_components = decision.get(
        "weighted_components",
        {},
    )

    if not isinstance(weighted_components, dict):
        weighted_components = {}

    reasons = decision.get("reasons", [])

    if not isinstance(reasons, list):
        reasons = [str(reasons)]

    now = int(time.time())

    source_updated_at = _safe_int(
        signal.get("updated_at"),
        default=_safe_int(
            signal.get("created_at"),
            default=now,
        ),
    )

    source_created_at = _safe_int(
        signal.get("created_at"),
        default=source_updated_at,
    )

    conn = get_connection()

    try:
        cur = conn.cursor()

        cur.execute(
            """
            INSERT OR IGNORE INTO decision_history (
                signal_uuid,
                condition_id,
                market_slug,

                recommended_outcome,
                trade_side,
                signal_status,

                decision_score,
                grade,
                action,
                confidence_label,
                heat,

                entry_price,
                entry_value,

                wallet_quality,
                wallet_participation,
                wallet_count,

                signal_confidence,
                pressure_score,
                convergence_score,
                opposition_score,

                components_json,
                weighted_components_json,
                reasons_json,
                decision_json,

                source_created_at,
                source_updated_at,
                snapshot_created_at
            )
            VALUES (
                ?, ?, ?,
                ?, ?, ?,
                ?, ?, ?, ?, ?,
                ?, ?,
                ?, ?, ?,
                ?, ?, ?, ?,
                ?, ?, ?, ?,
                ?, ?, ?
            )
            """,
            (
                signal_uuid,
                signal.get("condition_id"),
                signal.get("market_slug"),

                decision.get("side")
                or signal.get("outcome"),
                signal.get("side"),
                signal.get("status"),

                _safe_float(
                    decision.get("decision_score")
                    or decision.get("score")
                ),
                decision.get("grade"),
                decision.get("action"),
                decision.get("confidence"),
                decision.get("heat"),

                _safe_float(signal.get("avg_entry")),
                _safe_float(
                    components.get("entry_value")
                ),

                _safe_float(
                    components.get("wallet_quality")
                ),
                _safe_float(
                    components.get(
                        "wallet_participation"
                    )
                ),
                _safe_int(signal.get("wallet_count")),

                _safe_float(
                    components.get("confidence")
                ),
                _safe_float(
                    components.get("pressure")
                ),
                _safe_float(
                    components.get("convergence")
                ),
                _safe_float(
                    components.get("opposition")
                ),

                _json_dumps(components),
                _json_dumps(weighted_components),
                _json_dumps(reasons),
                _json_dumps(decision),

                source_created_at,
                source_updated_at,
                now,
            ),
        )

        inserted = cur.rowcount > 0

        conn.commit()

        return inserted

    finally:
        conn.close()


def save_decision_snapshots(
    signals: list[dict],
) -> dict:
    """
    Save a collection of enriched signals.

    Each signal must already contain:

        signal["decision"]

    Returns insertion statistics for debugging and API visibility.
    """
    inserted = 0
    duplicates_or_skipped = 0

    for signal in signals:
        if not isinstance(signal, dict):
            duplicates_or_skipped += 1
            continue

        decision = signal.get("decision")

        if not isinstance(decision, dict):
            duplicates_or_skipped += 1
            continue

        if save_decision_snapshot(signal, decision):
            inserted += 1
        else:
            duplicates_or_skipped += 1

    return {
        "inserted": inserted,
        "duplicates_or_skipped": duplicates_or_skipped,
        "processed": len(signals),
    }


def get_recent_decision_history(
    limit: int = 50,
) -> list[dict]:
    """
    Return the newest Decision Engine snapshots.
    """
    safe_limit = max(1, min(int(limit), 500))

    conn = get_connection()

    try:
        cur = conn.cursor()

        cur.execute(
            """
            SELECT *
            FROM decision_history
            ORDER BY snapshot_created_at DESC, id DESC
            LIMIT ?
            """,
            (safe_limit,),
        )

        return [
            dict(row)
            for row in cur.fetchall()
        ]

    finally:
        conn.close()


def get_decision_history_count() -> int:
    conn = get_connection()

    try:
        cur = conn.cursor()

        cur.execute(
            """
            SELECT COUNT(*) AS count
            FROM decision_history
            """
        )

        row = cur.fetchone()

        return int(row["count"] or 0)

    finally:
        conn.close()



def save_paper_trade_event(
    *,
    event_type: str,
    event_key: str | None = None,
    account_id: int | None = None,
    position_id: int | None = None,
    signal_uuid: str | None = None,
    condition_id: str | None = None,
    market_slug: str | None = None,
    outcome: str | None = None,
    risk_code: str | None = None,
    reason: str | None = None,
    position_size: float = 0.0,
    entry_price: float = 0.0,
    exit_price: float = 0.0,
    realized_pnl: float = 0.0,
    roi_pct: float = 0.0,
    details: Any = None,
    created_at: int | None = None,
) -> bool:
    """
    Persist one paper-trading or risk event.

    The event_key is unique and makes writes idempotent. When an
    explicit key is not supplied, a deterministic key is built from
    the event identity and timestamp.

    Returns:
        True when a new event was inserted.
        False when the event already existed or was invalid.
    """
    normalized_event_type = str(event_type or "").strip().upper()

    if not normalized_event_type:
        return False

    timestamp = _safe_int(
        created_at,
        default=int(time.time()),
    )

    normalized_signal_uuid = str(signal_uuid or "").strip() or None
    normalized_condition_id = str(condition_id or "").strip() or None
    normalized_market_slug = str(market_slug or "").strip() or None
    normalized_outcome = str(outcome or "").strip() or None
    normalized_risk_code = str(risk_code or "").strip().upper() or None
    normalized_reason = str(reason or "").strip() or None

    if event_key:
        normalized_event_key = str(event_key).strip()
    else:
        identity = (
            normalized_signal_uuid
            or normalized_condition_id
            or normalized_market_slug
            or "unknown"
        )
        normalized_event_key = (
            f"{normalized_event_type}:"
            f"{identity}:"
            f"{_safe_int(position_id)}:"
            f"{timestamp}"
        )

    if not normalized_event_key:
        return False

    conn = get_connection()

    try:
        cur = conn.cursor()

        cur.execute(
            """
            INSERT OR IGNORE INTO paper_trade_events (
                event_key,
                account_id,
                position_id,
                signal_uuid,
                condition_id,
                market_slug,
                outcome,
                event_type,
                risk_code,
                reason,
                position_size,
                entry_price,
                exit_price,
                realized_pnl,
                roi_pct,
                details_json,
                created_at
            )
            VALUES (
                ?, ?, ?, ?, ?, ?, ?, ?, ?, ?,
                ?, ?, ?, ?, ?, ?, ?
            )
            """,
            (
                normalized_event_key,
                account_id,
                position_id,
                normalized_signal_uuid,
                normalized_condition_id,
                normalized_market_slug,
                normalized_outcome,
                normalized_event_type,
                normalized_risk_code,
                normalized_reason,
                _safe_float(position_size),
                _safe_float(entry_price),
                _safe_float(exit_price),
                _safe_float(realized_pnl),
                _safe_float(roi_pct),
                _json_dumps(details or {}),
                timestamp,
            ),
        )

        inserted = cur.rowcount > 0
        conn.commit()

        return inserted

    finally:
        conn.close()


def get_recent_paper_trade_events(
    limit: int = 100,
    *,
    account_id: int | None = None,
    event_type: str | None = None,
) -> list[dict]:
    """
    Return recent paper-trading events, newest first.

    Optional account_id and event_type filters support dashboard,
    activity-feed, and future model-analysis use cases.
    """
    safe_limit = max(1, min(int(limit), 500))

    clauses: list[str] = []
    params: list[Any] = []

    if account_id is not None:
        clauses.append("account_id = ?")
        params.append(_safe_int(account_id))

    if event_type:
        clauses.append("event_type = ?")
        params.append(str(event_type).strip().upper())

    where_sql = ""

    if clauses:
        where_sql = "WHERE " + " AND ".join(clauses)

    params.append(safe_limit)

    conn = get_connection()

    try:
        cur = conn.cursor()

        cur.execute(
            f"""
            SELECT *
            FROM paper_trade_events
            {where_sql}
            ORDER BY created_at DESC, id DESC
            LIMIT ?
            """,
            tuple(params),
        )

        events: list[dict] = []

        for row in cur.fetchall():
            event = dict(row)

            raw_details = event.get("details_json")

            try:
                event["details"] = (
                    json.loads(raw_details)
                    if raw_details
                    else {}
                )

            except (TypeError, ValueError, json.JSONDecodeError):
                event["details"] = {}

            events.append(event)

        return events

    finally:
        conn.close()


def get_paper_trade_event_count(
    *,
    account_id: int | None = None,
    event_type: str | None = None,
) -> int:
    """
    Count paper-trading events with optional filters.
    """
    clauses: list[str] = []
    params: list[Any] = []

    if account_id is not None:
        clauses.append("account_id = ?")
        params.append(_safe_int(account_id))

    if event_type:
        clauses.append("event_type = ?")
        params.append(str(event_type).strip().upper())

    where_sql = ""

    if clauses:
        where_sql = "WHERE " + " AND ".join(clauses)

    conn = get_connection()

    try:
        cur = conn.cursor()

        cur.execute(
            f"""
            SELECT COUNT(*) AS count
            FROM paper_trade_events
            {where_sql}
            """,
            tuple(params),
        )

        row = cur.fetchone()

        return int(row["count"] or 0)

    finally:
        conn.close()

def get_paper_account(account_name: str = "Nexora Paper") -> dict | None:
    conn = get_connection()
    try:
        cur = conn.cursor()
        cur.execute("SELECT * FROM paper_accounts WHERE account_name = ?", (account_name,))
        row = cur.fetchone()
        return dict(row) if row else None
    finally:
        conn.close()


def get_open_paper_positions(account_id: int, limit: int = 100) -> list[dict]:
    safe_limit = max(1, min(int(limit), 500))
    conn = get_connection()
    try:
        cur = conn.cursor()
        cur.execute(
            """
            SELECT * FROM paper_positions
            WHERE account_id = ? AND status = 'OPEN'
            ORDER BY opened_at DESC
            LIMIT ?
            """,
            (account_id, safe_limit),
        )
        return [dict(row) for row in cur.fetchall()]
    finally:
        conn.close()


def get_closed_paper_trades(account_id: int, limit: int = 100) -> list[dict]:
    safe_limit = max(1, min(int(limit), 500))
    conn = get_connection()
    try:
        cur = conn.cursor()
        cur.execute(
            """
            SELECT * FROM paper_trades
            WHERE account_id = ?
            ORDER BY closed_at DESC
            LIMIT ?
            """,
            (account_id, safe_limit),
        )
        return [dict(row) for row in cur.fetchall()]
    finally:
        conn.close()


def get_paper_portfolio_summary(account_name: str = "Nexora Paper") -> dict:
    account = get_paper_account(account_name)
    if not account:
        return {
            "account": None, "open_positions": 0, "closed_trades": 0,
            "wins": 0, "losses": 0, "win_rate": 0.0,
            "unrealized_pnl": 0.0, "realized_pnl": 0.0,
            "cash_balance": 0.0, "reserved_balance": 0.0,
            "total_equity": 0.0,
        }

    conn = get_connection()
    try:
        cur = conn.cursor()
        cur.execute(
            """
            SELECT COUNT(*) AS open_positions,
                   COALESCE(SUM(unrealized_pnl), 0) AS unrealized_pnl
            FROM paper_positions
            WHERE account_id = ? AND status = 'OPEN'
            """,
            (account["id"],),
        )
        open_stats = dict(cur.fetchone())

        cur.execute(
            """
            SELECT COUNT(*) AS closed_trades,
                   SUM(CASE WHEN result = 'WIN' THEN 1 ELSE 0 END) AS wins,
                   SUM(CASE WHEN result = 'LOSS' THEN 1 ELSE 0 END) AS losses
            FROM paper_trades
            WHERE account_id = ?
            """,
            (account["id"],),
        )
        trade_stats = dict(cur.fetchone())
        closed = int(trade_stats.get("closed_trades") or 0)
        wins = int(trade_stats.get("wins") or 0)
        losses = int(trade_stats.get("losses") or 0)
        return {
            "account": account,
            "open_positions": int(open_stats.get("open_positions") or 0),
            "closed_trades": closed,
            "wins": wins,
            "losses": losses,
            "win_rate": round((wins / closed) * 100, 2) if closed else 0.0,
            "unrealized_pnl": round(float(open_stats.get("unrealized_pnl") or 0), 2),
            "realized_pnl": round(float(account.get("realized_pnl") or 0), 2),
            "cash_balance": round(float(account.get("cash_balance") or 0), 2),
            "reserved_balance": round(float(account.get("reserved_balance") or 0), 2),
            "total_equity": round(float(account.get("total_equity") or 0), 2),
        }
    finally:
        conn.close()


def db_stats():
    conn = get_connection()
    cur = conn.cursor()

    tables = [
        "markets",
        "market_snapshots",
        "wallets",
        "trades",
        "signals",
        "signal_events",
        "decision_history",
        "paper_accounts",
        "paper_positions",
        "paper_trades",
        "paper_trade_events",
        "paper_equity_snapshots",
    ]

    stats = {}

    for table in tables:
        cur.execute(
            f"SELECT COUNT(*) AS count FROM {table}"
        )
        stats[table] = cur.fetchone()["count"]

    cur.execute(
        """
        SELECT COUNT(*) AS count
        FROM markets
        WHERE resolved = 1
        """
    )
    stats["resolved_markets"] = cur.fetchone()["count"]

    cur.execute(
        """
        SELECT COUNT(*) AS count
        FROM trades
        WHERE resolved = 1
        """
    )
    stats["resolved_trades"] = cur.fetchone()["count"]

    cur.execute(
        """
        SELECT COUNT(*) AS count
        FROM decision_history
        WHERE was_correct IS NOT NULL
        """
    )
    stats["resolved_decisions"] = cur.fetchone()["count"]

    conn.close()

    return stats