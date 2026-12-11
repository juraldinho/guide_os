import logging
import sqlite3
import time
from contextlib import contextmanager
from typing import Iterator, Callable, TypeVar

from utils.constants import STATUS_RESERVED, STATUS_CONFIRMED
from utils.guide_os_identity import (
    GuideOsIdentityMigrationError,
    is_canonical_guide_os_id,
    new_guide_os_id,
)

import os

DB_PATH = os.getenv("DATABASE_PATH", "guide_os.db")

SQLITE_TIMEOUT_SECONDS = 5
SQLITE_BUSY_TIMEOUT_MS = 5000
SQLITE_WRITE_RETRY_ATTEMPTS = 3
SQLITE_WRITE_RETRY_DELAY_SECONDS = 0.2

# Test-only hook executed after backfill begins; must raise to inject failure.
_GUIDE_OS_ID_MIGRATION_FAILURE_HOOK: Callable[[], None] | None = None

# Test-only hook executed after BEGIN IMMEDIATE, before schema work.
_INIT_DB_PAUSE_HOOK: Callable[[], None] | None = None

GUIDE_OS_ID_IMMUTABLE_TRIGGER = "trg_users_guide_os_id_immutable"

logger = logging.getLogger(__name__)

T = TypeVar("T")


def get_connection() -> sqlite3.Connection:
    conn = sqlite3.connect(DB_PATH, timeout=SQLITE_TIMEOUT_SECONDS)
    conn.row_factory = sqlite3.Row

    conn.execute(f"PRAGMA busy_timeout = {SQLITE_BUSY_TIMEOUT_MS}")
    conn.execute("PRAGMA synchronous = NORMAL")
    conn.execute("PRAGMA foreign_keys = ON")

    return conn


@contextmanager
def get_db_connection() -> Iterator[sqlite3.Connection]:
    conn = get_connection()
    try:
        yield conn
    finally:
        conn.close()


def run_write_with_retry(operation: Callable[[sqlite3.Connection], T]) -> T:
    last_error: sqlite3.OperationalError | None = None

    for attempt in range(1, SQLITE_WRITE_RETRY_ATTEMPTS + 1):
        try:
            with get_db_connection() as conn:
                conn.execute("BEGIN IMMEDIATE")
                result = operation(conn)
                conn.commit()
                return result

        except sqlite3.OperationalError as exc:
            error_text = str(exc).lower()
            is_lock_error = "locked" in error_text or "busy" in error_text

            if not is_lock_error:
                raise

            last_error = exc

            logger.warning(
                "SQLite write attempt %s/%s failed due to lock: %s",
                attempt,
                SQLITE_WRITE_RETRY_ATTEMPTS,
                exc,
            )

            if attempt < SQLITE_WRITE_RETRY_ATTEMPTS:
                time.sleep(SQLITE_WRITE_RETRY_DELAY_SECONDS)
            else:
                logger.exception("SQLite write failed after retries")

    if last_error is not None:
        raise last_error

    raise RuntimeError("Unexpected SQLite retry flow reached")


def _ensure_guide_os_id_column(cursor: sqlite3.Cursor) -> None:
    cursor.execute("PRAGMA table_info(users)")
    user_columns = [row["name"] for row in cursor.fetchall()]
    if "guide_os_id" in user_columns:
        return
    cursor.execute("ALTER TABLE users ADD COLUMN guide_os_id TEXT")


def _fail_closed_identity_check(cursor: sqlite3.Cursor) -> None:
    cursor.execute(
        """
        SELECT guide_os_id
        FROM users
        WHERE guide_os_id IS NOT NULL AND guide_os_id != ''
        """
    )
    seen: set[str] = set()
    for row in cursor.fetchall():
        value = row["guide_os_id"]
        if not is_canonical_guide_os_id(value):
            raise GuideOsIdentityMigrationError(
                "Guide OS identity migration failed"
            )
        if value in seen:
            raise GuideOsIdentityMigrationError(
                "Guide OS identity migration failed"
            )
        seen.add(value)

    cursor.execute(
        """
        SELECT guide_os_id
        FROM users
        WHERE guide_os_id IS NOT NULL AND guide_os_id != ''
        GROUP BY guide_os_id
        HAVING COUNT(*) > 1
        """
    )
    if cursor.fetchone() is not None:
        raise GuideOsIdentityMigrationError(
            "Guide OS identity migration failed"
        )


def _backfill_missing_guide_os_ids(cursor: sqlite3.Cursor) -> None:
    cursor.execute(
        """
        SELECT user_id
        FROM users
        WHERE guide_os_id IS NULL OR guide_os_id = ''
        ORDER BY user_id
        """
    )
    missing_rows = cursor.fetchall()
    assigned: set[str] = set()
    for row in missing_rows:
        identity = new_guide_os_id()
        while identity in assigned:
            identity = new_guide_os_id()
        assigned.add(identity)
        cursor.execute(
            "UPDATE users SET guide_os_id = ? WHERE user_id = ?",
            (identity, row["user_id"]),
        )


def _ensure_guide_os_id_unique_index(cursor: sqlite3.Cursor) -> None:
    try:
        cursor.execute(
            """
            CREATE UNIQUE INDEX IF NOT EXISTS idx_users_guide_os_id
            ON users(guide_os_id)
            """
        )
    except sqlite3.IntegrityError as exc:
        raise GuideOsIdentityMigrationError(
            "Guide OS identity migration failed"
        ) from exc


def _ensure_guide_os_id_immutability_trigger(cursor: sqlite3.Cursor) -> None:
    cursor.execute(
        f"""
        CREATE TRIGGER IF NOT EXISTS {GUIDE_OS_ID_IMMUTABLE_TRIGGER}
        BEFORE UPDATE OF guide_os_id ON users
        FOR EACH ROW
        WHEN
            OLD.guide_os_id IS NOT NULL
            AND OLD.guide_os_id != ''
            AND (
                NEW.guide_os_id IS NULL
                OR NEW.guide_os_id = ''
                OR NEW.guide_os_id != OLD.guide_os_id
            )
        BEGIN
            SELECT RAISE(ABORT, 'guide_os_id is immutable');
        END
        """
    )


def _migrate_guide_os_identity(
    conn: sqlite3.Connection, cursor: sqlite3.Cursor
) -> None:
    """Add, validate, backfill, index, and protect guide_os_id atomically.

    Uses a SAVEPOINT so any failure rolls back every write from this migration
    attempt without silently repairing malformed or duplicate identities.
    """
    cursor.execute("SAVEPOINT guide_os_identity_migration")
    try:
        _ensure_guide_os_id_column(cursor)
        _fail_closed_identity_check(cursor)
        _backfill_missing_guide_os_ids(cursor)

        if _GUIDE_OS_ID_MIGRATION_FAILURE_HOOK is not None:
            _GUIDE_OS_ID_MIGRATION_FAILURE_HOOK()

        _fail_closed_identity_check(cursor)
        _ensure_guide_os_id_unique_index(cursor)
        _ensure_guide_os_id_immutability_trigger(cursor)
        cursor.execute("RELEASE SAVEPOINT guide_os_identity_migration")
    except GuideOsIdentityMigrationError:
        cursor.execute("ROLLBACK TO SAVEPOINT guide_os_identity_migration")
        cursor.execute("RELEASE SAVEPOINT guide_os_identity_migration")
        raise
    except Exception as exc:
        cursor.execute("ROLLBACK TO SAVEPOINT guide_os_identity_migration")
        cursor.execute("RELEASE SAVEPOINT guide_os_identity_migration")
        raise GuideOsIdentityMigrationError(
            "Guide OS identity migration failed"
        ) from exc


def _init_google_calendar_schema(conn: sqlite3.Connection) -> None:
    """Additive Google storage; no provider or tour lifecycle side effects."""
    statements = [
        """CREATE TABLE IF NOT EXISTS google_calendar_generations (
            id INTEGER PRIMARY KEY AUTOINCREMENT
        )""",
        """CREATE TABLE IF NOT EXISTS google_calendar_connections (
            user_id INTEGER NOT NULL REFERENCES users(user_id),
            account_key TEXT NOT NULL CHECK(length(account_key) > 0),
            status TEXT NOT NULL CHECK(status IN ('connected', 'disconnected')),
            generation INTEGER NOT NULL CHECK(typeof(generation) = 'integer' AND generation > 0),
            created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
            updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
            PRIMARY KEY(user_id, account_key)
        )""",
        """CREATE TABLE IF NOT EXISTS google_calendar_credentials (
            user_id INTEGER NOT NULL, account_key TEXT NOT NULL,
            ciphertext BLOB NOT NULL CHECK(typeof(ciphertext) = 'blob' AND length(ciphertext) > 0),
            key_version TEXT NOT NULL CHECK(length(key_version) > 0),
            PRIMARY KEY(user_id, account_key),
            FOREIGN KEY(user_id, account_key)
                REFERENCES google_calendar_connections(user_id, account_key) ON DELETE CASCADE
        )""",
        """CREATE TABLE IF NOT EXISTS google_calendar_calendars (
            user_id INTEGER NOT NULL, account_key TEXT NOT NULL,
            calendar_key TEXT NOT NULL CHECK(length(calendar_key) > 0),
            selected INTEGER NOT NULL CHECK(selected IN (0, 1)),
            timezone TEXT NOT NULL CHECK(length(timezone) > 0), checkpoint TEXT,
            PRIMARY KEY(user_id, account_key, calendar_key),
            FOREIGN KEY(user_id, account_key)
                REFERENCES google_calendar_connections(user_id, account_key) ON DELETE CASCADE
        )""",
        """CREATE TABLE IF NOT EXISTS google_calendar_sync_checkpoints (
            user_id INTEGER NOT NULL, account_key TEXT NOT NULL, calendar_key TEXT NOT NULL,
            generation INTEGER NOT NULL CHECK(generation > 0),
            grant_epoch INTEGER NOT NULL CHECK(grant_epoch >= 0),
            query_fingerprint BLOB NOT NULL CHECK(length(query_fingerprint) = 32),
            sync_token TEXT NOT NULL CHECK(length(sync_token) BETWEEN 1 AND 4096),
            needs_rescan INTEGER NOT NULL CHECK(needs_rescan IN (0, 1)),
            PRIMARY KEY(user_id, account_key, calendar_key),
            FOREIGN KEY(user_id, account_key, calendar_key)
                REFERENCES google_calendar_calendars(user_id, account_key, calendar_key) ON DELETE CASCADE
        )""",
        """CREATE TABLE IF NOT EXISTS google_calendar_sync_progress (
            user_id INTEGER NOT NULL, account_key TEXT NOT NULL, calendar_key TEXT NOT NULL,
            generation INTEGER NOT NULL CHECK(generation > 0),
            grant_epoch INTEGER NOT NULL CHECK(grant_epoch >= 0),
            credential_tag BLOB NOT NULL CHECK(length(credential_tag) = 32),
            query_version TEXT NOT NULL, window_start TEXT NOT NULL, window_end TEXT NOT NULL,
            query_fingerprint BLOB NOT NULL CHECK(length(query_fingerprint) = 32),
            claim_epoch INTEGER NOT NULL CHECK(claim_epoch > 0),
            lease_until INTEGER NOT NULL CHECK(lease_until > 0),
            mode TEXT NOT NULL CHECK(mode IN ('initial', 'incremental', 'recovery')),
            position INTEGER NOT NULL CHECK(position BETWEEN 0 AND 100),
            base_sync_token TEXT CHECK(length(base_sync_token) BETWEEN 1 AND 4096),
            next_page_token TEXT CHECK(length(next_page_token) BETWEEN 1 AND 4096),
            seen_pages TEXT NOT NULL,
            last_transition BLOB CHECK(length(last_transition) = 32),
            complete INTEGER NOT NULL CHECK(complete IN (0, 1)),
            CHECK((mode = 'incremental') = (base_sync_token IS NOT NULL)),
            CHECK((position = 0 AND last_transition IS NULL AND next_page_token IS NULL AND complete = 0)
                OR (position > 0 AND last_transition IS NOT NULL
                    AND (complete = 0) = (next_page_token IS NOT NULL))),
            PRIMARY KEY(user_id, account_key, calendar_key),
            FOREIGN KEY(user_id, account_key, calendar_key)
                REFERENCES google_calendar_calendars(user_id, account_key, calendar_key) ON DELETE CASCADE
        )""",
        """CREATE TABLE IF NOT EXISTS google_calendar_pending_events (
            user_id INTEGER NOT NULL, account_key TEXT NOT NULL, calendar_key TEXT NOT NULL,
            occurrence_key TEXT NOT NULL, processing_order INTEGER NOT NULL CHECK(processing_order BETWEEN 0 AND 3),
            event_json TEXT NOT NULL,
            PRIMARY KEY(user_id, account_key, calendar_key, occurrence_key),
            FOREIGN KEY(user_id, account_key, calendar_key)
                REFERENCES google_calendar_sync_progress(user_id, account_key, calendar_key) ON DELETE CASCADE
        )""",
        """CREATE TABLE IF NOT EXISTS google_calendar_schedule (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id INTEGER NOT NULL, account_key TEXT NOT NULL, calendar_key TEXT NOT NULL,
            due_at INTEGER NOT NULL DEFAULT 0 CHECK(due_at >= 0),
            revision INTEGER NOT NULL DEFAULT 0,
            failures INTEGER NOT NULL DEFAULT 0 CHECK(failures BETWEEN 0 AND 6),
            UNIQUE(user_id, account_key, calendar_key),
            FOREIGN KEY(user_id, account_key, calendar_key)
                REFERENCES google_calendar_calendars(user_id, account_key, calendar_key) ON DELETE CASCADE
        )""",
        """CREATE INDEX IF NOT EXISTS idx_google_calendar_schedule_due
            ON google_calendar_schedule(due_at, user_id, account_key, calendar_key)""",
        """CREATE TRIGGER IF NOT EXISTS google_calendar_schedule_selected
        AFTER INSERT ON google_calendar_calendars WHEN NEW.selected = 1
        BEGIN
            INSERT INTO google_calendar_schedule(user_id, account_key, calendar_key)
                VALUES (NEW.user_id, NEW.account_key, NEW.calendar_key);
        END""",
        """CREATE TRIGGER IF NOT EXISTS google_calendar_schedule_changed
        AFTER UPDATE OF selected, timezone ON google_calendar_calendars
        WHEN OLD.selected <> NEW.selected OR OLD.timezone <> NEW.timezone
        BEGIN
            DELETE FROM google_calendar_schedule WHERE user_id = OLD.user_id
                AND account_key = OLD.account_key AND calendar_key = OLD.calendar_key;
            INSERT INTO google_calendar_schedule(user_id, account_key, calendar_key)
                SELECT NEW.user_id, NEW.account_key, NEW.calendar_key WHERE NEW.selected = 1;
        END""",
        """INSERT INTO google_calendar_schedule(user_id, account_key, calendar_key)
            SELECT user_id, account_key, calendar_key FROM google_calendar_calendars WHERE selected = 1
            ON CONFLICT(user_id, account_key, calendar_key) DO NOTHING""",
        """CREATE TRIGGER IF NOT EXISTS google_calendar_sync_invalidate_selection
        AFTER UPDATE OF selected, timezone ON google_calendar_calendars
        WHEN OLD.selected <> NEW.selected OR OLD.timezone <> NEW.timezone
        BEGIN
            DELETE FROM google_calendar_sync_progress WHERE user_id = OLD.user_id
                AND account_key = OLD.account_key AND calendar_key = OLD.calendar_key;
            DELETE FROM google_calendar_sync_checkpoints WHERE user_id = OLD.user_id
                AND account_key = OLD.account_key AND calendar_key = OLD.calendar_key;
        END""",
        """CREATE TABLE IF NOT EXISTS google_calendar_sources (
            user_id INTEGER NOT NULL, account_key TEXT NOT NULL, calendar_key TEXT NOT NULL,
            occurrence_key TEXT NOT NULL CHECK(length(occurrence_key) > 0),
            event_id TEXT NOT NULL CHECK(length(event_id) > 0),
            series_id TEXT, original_start_type TEXT, original_start TEXT,
            disposition TEXT NOT NULL DEFAULT 'candidate'
                CHECK(disposition IN ('candidate', 'ignored', 'linked', 'tour_deleted', 'source_removed')),
            source_revision TEXT NOT NULL CHECK(length(source_revision) > 0),
            confirmation_fingerprint TEXT,
            confirmation_revision TEXT,
            tour_group_id TEXT,
            PRIMARY KEY(user_id, account_key, calendar_key, occurrence_key),
            UNIQUE(user_id, account_key, calendar_key, event_id),
            CHECK((series_id IS NULL AND original_start_type IS NULL AND original_start IS NULL)
                OR (series_id IS NOT NULL AND length(series_id) > 0
                    AND original_start_type IS NOT NULL
                    AND original_start_type IN ('date', 'dateTime')
                    AND original_start IS NOT NULL AND length(original_start) > 0)),
            CHECK((disposition IN ('linked', 'tour_deleted') AND tour_group_id IS NOT NULL
                    AND length(tour_group_id) > 0 AND confirmation_fingerprint IS NOT NULL
                    AND length(confirmation_fingerprint) > 0 AND confirmation_revision IS NOT NULL
                    AND length(confirmation_revision) > 0)
                OR (disposition NOT IN ('linked', 'tour_deleted') AND tour_group_id IS NULL
                    AND confirmation_fingerprint IS NULL AND confirmation_revision IS NULL)),
            FOREIGN KEY(user_id, account_key, calendar_key)
                REFERENCES google_calendar_calendars(user_id, account_key, calendar_key) ON DELETE CASCADE
        )""",
        """CREATE TABLE IF NOT EXISTS google_calendar_candidates (
            user_id INTEGER NOT NULL, account_key TEXT NOT NULL, calendar_key TEXT NOT NULL,
            occurrence_key TEXT NOT NULL,
            generation INTEGER NOT NULL CHECK(typeof(generation) = 'integer' AND generation > 0),
            source_revision TEXT NOT NULL CHECK(length(source_revision) > 0),
            source_snapshot TEXT NOT NULL, draft_content TEXT NOT NULL,
            daily_rate INTEGER,
            rate_explicit INTEGER NOT NULL CHECK(rate_explicit IN (0, 1)),
            CHECK((rate_explicit = 0 AND daily_rate IS NULL)
                OR (rate_explicit = 1 AND typeof(daily_rate) = 'integer'
                    AND daily_rate >= 0 AND daily_rate <= 9223372036854775807)),
            PRIMARY KEY(user_id, account_key, calendar_key, occurrence_key),
            FOREIGN KEY(user_id, account_key, calendar_key, occurrence_key)
                REFERENCES google_calendar_sources(user_id, account_key, calendar_key, occurrence_key)
                ON DELETE CASCADE
        )""",
        """CREATE TABLE IF NOT EXISTS google_calendar_apply_commands (
            user_id INTEGER NOT NULL, command_key TEXT NOT NULL,
            input_hash TEXT NOT NULL, result_json TEXT NOT NULL,
            PRIMARY KEY(user_id, command_key)
        )""",
        """CREATE TABLE IF NOT EXISTS google_calendar_source_reviews (
            user_id INTEGER NOT NULL, account_key TEXT NOT NULL,
            calendar_key TEXT NOT NULL, occurrence_key TEXT NOT NULL,
            baseline_revision TEXT, baseline_snapshot TEXT,
            current_revision TEXT NOT NULL, current_snapshot TEXT,
            source_removed INTEGER NOT NULL CHECK(source_removed IN (0, 1)),
            CHECK(baseline_snapshot IS NULL OR baseline_revision IS NOT NULL),
            CHECK(source_removed = 0 OR current_snapshot IS NULL),
            PRIMARY KEY(user_id, account_key, calendar_key, occurrence_key),
            FOREIGN KEY(user_id, account_key, calendar_key, occurrence_key)
                REFERENCES google_calendar_sources(user_id, account_key, calendar_key, occurrence_key)
                ON DELETE CASCADE
        )""",
        """CREATE TABLE IF NOT EXISTS google_calendar_oauth_epochs (
            user_id INTEGER NOT NULL REFERENCES users(user_id),
            environment TEXT NOT NULL
                CHECK(environment IN ('development','test','staging','production')),
            epoch INTEGER NOT NULL CHECK(typeof(epoch) = 'integer' AND epoch > 0),
            PRIMARY KEY(user_id, environment)
        )""",
        """CREATE TABLE IF NOT EXISTS google_calendar_oauth_attempts (
            state_digest BLOB NOT NULL PRIMARY KEY
                CHECK(typeof(state_digest) = 'blob' AND length(state_digest) = 32),
            user_id INTEGER NOT NULL, environment TEXT NOT NULL,
            session_binding BLOB NOT NULL
                CHECK(typeof(session_binding) = 'blob' AND length(session_binding) = 32),
            guard_epoch INTEGER NOT NULL CHECK(typeof(guard_epoch) = 'integer' AND guard_epoch > 0),
            redirect_uri TEXT NOT NULL CHECK(length(redirect_uri) BETWEEN 1 AND 2048),
            client_binding BLOB NOT NULL
                CHECK(typeof(client_binding) = 'blob' AND length(client_binding) = 32),
            created_at INTEGER NOT NULL CHECK(typeof(created_at) = 'integer' AND created_at >= 0),
            expires_at INTEGER NOT NULL CHECK(typeof(expires_at) = 'integer'
                AND expires_at > created_at AND expires_at <= created_at + 600),
            status TEXT NOT NULL CHECK(status IN ('pending','consumed','invalidated')),
            verifier_ciphertext BLOB, key_version TEXT, consumed_at INTEGER,
            CHECK((status = 'pending' AND typeof(verifier_ciphertext) = 'blob'
                    AND length(verifier_ciphertext) BETWEEN 33 AND 512
                    AND key_version IS NOT NULL AND length(key_version) BETWEEN 1 AND 32)
                OR (status != 'pending' AND verifier_ciphertext IS NULL AND key_version IS NULL)),
            CHECK((status = 'consumed' AND consumed_at IS NOT NULL
                    AND typeof(consumed_at) = 'integer' AND consumed_at >= created_at
                    AND consumed_at < expires_at)
                OR (status != 'consumed' AND consumed_at IS NULL)),
            FOREIGN KEY(user_id, environment)
                REFERENCES google_calendar_oauth_epochs(user_id, environment) ON DELETE CASCADE
        )""",
        """CREATE UNIQUE INDEX IF NOT EXISTS idx_google_oauth_pending_owner
            ON google_calendar_oauth_attempts(user_id, environment) WHERE status = 'pending'""",
        """CREATE INDEX IF NOT EXISTS idx_google_oauth_expiry
            ON google_calendar_oauth_attempts(user_id, environment, expires_at)""",
        """CREATE TABLE IF NOT EXISTS google_calendar_grant_fences (
            grant_key BLOB NOT NULL PRIMARY KEY
                CHECK(typeof(grant_key) = 'blob' AND length(grant_key) = 32),
            epoch INTEGER NOT NULL CHECK(typeof(epoch) = 'integer' AND epoch > 0),
            phase TEXT NOT NULL CHECK(phase IN
                ('clear','not_dispatched','in_flight','succeeded','rejected','ambiguous')),
            operation_id BLOB,
            updated_at INTEGER NOT NULL CHECK(typeof(updated_at) = 'integer' AND updated_at >= 0),
            CHECK((phase = 'clear' AND operation_id IS NULL) OR
                (phase != 'clear' AND typeof(operation_id) = 'blob' AND length(operation_id) = 32))
        )""",
        """CREATE TABLE IF NOT EXISTS google_calendar_credential_publications (
            user_id INTEGER NOT NULL, account_key TEXT NOT NULL,
            grant_epoch INTEGER NOT NULL CHECK(typeof(grant_epoch) = 'integer' AND grant_epoch >= 0),
            PRIMARY KEY(user_id, account_key),
            FOREIGN KEY(user_id, account_key)
                REFERENCES google_calendar_credentials(user_id, account_key) ON DELETE CASCADE
        )""",
    ]
    for statement in statements:
        conn.execute(statement)


def _init_db_schema(conn: sqlite3.Connection) -> None:
    _init_google_calendar_schema(conn)
    cursor = conn.cursor()

    cursor.execute("""
    CREATE TABLE IF NOT EXISTS daily_tips (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        user_id INTEGER NOT NULL REFERENCES users(user_id),
        tip_date TEXT NOT NULL CHECK(length(tip_date) = 10),
        amount INTEGER NOT NULL CHECK(typeof(amount) = 'integer'
            AND amount >= 0 AND amount <= 1000000000),
        created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
        updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
        UNIQUE(user_id, tip_date)
    )
    """)

    cursor.execute("""
    CREATE TABLE IF NOT EXISTS tours (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        user_id INTEGER NOT NULL,
        company TEXT NOT NULL,
        city TEXT NOT NULL,
        start_date TEXT NOT NULL,
        end_date TEXT NOT NULL,
        status TEXT NOT NULL,
        income INTEGER,
        payment_status TEXT DEFAULT 'unpaid',
        note TEXT,
        entry_type TEXT NOT NULL DEFAULT 'tour',
        tour_group_id TEXT,
        created_at TEXT DEFAULT CURRENT_TIMESTAMP
    )
    """)

    cursor.execute("PRAGMA table_info(tours)")
    columns = [row["name"] for row in cursor.fetchall()]

    if "entry_type" not in columns:
        cursor.execute(
            "ALTER TABLE tours ADD COLUMN entry_type TEXT NOT NULL DEFAULT 'tour'"
        )

    if "tour_group_id" not in columns:
        cursor.execute(
            "ALTER TABLE tours ADD COLUMN tour_group_id TEXT"
        )

    if "title" not in columns:
        cursor.execute("ALTER TABLE tours ADD COLUMN title TEXT")

    if "start_time" not in columns:
        cursor.execute("ALTER TABLE tours ADD COLUMN start_time TEXT")

    if "end_time" not in columns:
        cursor.execute("ALTER TABLE tours ADD COLUMN end_time TEXT")

    if "source" not in columns:
        cursor.execute(
            "ALTER TABLE tours ADD COLUMN source TEXT NOT NULL DEFAULT 'guide_os_bot'"
        )

    if "day_locations_json" not in columns:
        cursor.execute("ALTER TABLE tours ADD COLUMN day_locations_json TEXT")

    cursor.execute(
        "UPDATE tours SET title = company WHERE title IS NULL AND entry_type = 'tour'"
    )

    cursor.execute("""
    CREATE INDEX IF NOT EXISTS idx_tours_user_dates
    ON tours(user_id, start_date, end_date)
    """)

    cursor.execute("""
    CREATE INDEX IF NOT EXISTS idx_tours_user_status_entry_type
    ON tours(user_id, status, entry_type)
    """)

    cursor.execute("""
    CREATE INDEX IF NOT EXISTS idx_tours_user_payment_status
    ON tours(user_id, payment_status)
    """)

    cursor.execute("""
    CREATE INDEX IF NOT EXISTS idx_tours_user_group
    ON tours(user_id, tour_group_id)
    """)

    cursor.execute("""
    CREATE TABLE IF NOT EXISTS users (
        user_id INTEGER PRIMARY KEY,
        first_seen TEXT DEFAULT CURRENT_TIMESTAMP,
        last_seen TEXT DEFAULT CURRENT_TIMESTAMP
    )
    """)

    cursor.execute("PRAGMA table_info(users)")
    user_columns = [row["name"] for row in cursor.fetchall()]

    if "first_seen" not in user_columns:
        cursor.execute(
            "ALTER TABLE users ADD COLUMN first_seen TEXT"
        )

    if "last_seen" not in user_columns:
        cursor.execute(
            "ALTER TABLE users ADD COLUMN last_seen TEXT"
        )

    if "notifications_enabled" not in user_columns:
        cursor.execute(
            "ALTER TABLE users ADD COLUMN notifications_enabled INTEGER NOT NULL DEFAULT 0"
        )

    if "notification_time" not in user_columns:
        cursor.execute(
            "ALTER TABLE users ADD COLUMN notification_time TEXT NOT NULL DEFAULT '21:00'"
        )

    if "last_tour_reminder_date" not in user_columns:
        cursor.execute(
            "ALTER TABLE users ADD COLUMN last_tour_reminder_date TEXT"
        )

    if "display_name" not in user_columns:
        cursor.execute(
            "ALTER TABLE users ADD COLUMN display_name TEXT"
        )

    if "guide_types_json" not in user_columns:
        cursor.execute(
            "ALTER TABLE users ADD COLUMN guide_types_json TEXT NOT NULL DEFAULT '[]'"
        )

    if "guide_languages_json" not in user_columns:
        cursor.execute(
            "ALTER TABLE users ADD COLUMN guide_languages_json TEXT NOT NULL DEFAULT '[]'"
        )

    acquisition_source_added = "acquisition_source" not in user_columns
    if acquisition_source_added:
        cursor.execute(
            "ALTER TABLE users ADD COLUMN acquisition_source TEXT"
        )

    if "acquisition_recorded_at" not in user_columns:
        cursor.execute(
            "ALTER TABLE users ADD COLUMN acquisition_recorded_at TEXT"
        )

    if acquisition_source_added:
        cursor.execute(
            """
            UPDATE users
            SET acquisition_source = 'legacy_unknown',
                acquisition_recorded_at = CURRENT_TIMESTAMP
            WHERE acquisition_source IS NULL
            """
        )

    _migrate_guide_os_identity(conn, cursor)

    cursor.execute("""
    CREATE INDEX IF NOT EXISTS idx_users_last_seen
    ON users(last_seen)
    """)

    cursor.execute("""
    CREATE INDEX IF NOT EXISTS idx_users_acquisition_source_recorded_at
    ON users(acquisition_source, acquisition_recorded_at)
    """)

    cursor.execute("""
    CREATE TABLE IF NOT EXISTS personal_places (
        public_id TEXT PRIMARY KEY,
        user_id INTEGER NOT NULL,
        name TEXT NOT NULL CHECK(length(trim(name)) BETWEEN 1 AND 100),
        category TEXT CHECK(category IS NULL OR length(category) <= 100),
        general_location TEXT CHECK(
            general_location IS NULL OR length(general_location) <= 200
        ),
        landmark TEXT CHECK(landmark IS NULL OR length(landmark) <= 200),
        note TEXT CHECK(note IS NULL OR length(note) <= 500),
        status TEXT NOT NULL CHECK(status IN ('active', 'inactive')),
        created_at TEXT NOT NULL,
        updated_at TEXT NOT NULL,
        CHECK(
            length(public_id) = 38
            AND substr(public_id, 1, 6) = 'place_'
            AND substr(public_id, 7) NOT GLOB '*[^0-9a-f]*'
        ),
        UNIQUE(public_id, user_id),
        FOREIGN KEY(user_id) REFERENCES users(user_id)
    )
    """)

    cursor.execute("""
    CREATE INDEX IF NOT EXISTS idx_personal_places_owner_status
    ON personal_places(user_id, status, created_at, public_id)
    """)

    cursor.execute("""
    CREATE TRIGGER IF NOT EXISTS trg_personal_places_no_delete
    BEFORE DELETE ON personal_places
    FOR EACH ROW
    BEGIN
        SELECT RAISE(ABORT, 'personal places use deactivation');
    END
    """)

    cursor.execute("""
    CREATE TABLE IF NOT EXISTS personal_place_entries (
        public_id TEXT PRIMARY KEY,
        user_id INTEGER NOT NULL,
        personal_place_id TEXT NOT NULL,
        occurred_at TEXT NOT NULL,
        purchase_amount_minor INTEGER CHECK(
            purchase_amount_minor IS NULL OR purchase_amount_minor >= 0
        ),
        received_income_minor INTEGER CHECK(
            received_income_minor IS NULL OR received_income_minor >= 0
        ),
        received_points INTEGER CHECK(
            received_points IS NULL OR received_points > 0
        ),
        currency TEXT CHECK(
            currency IS NULL OR (
                length(currency) = 3 AND currency = upper(currency)
            )
        ),
        note TEXT CHECK(note IS NULL OR length(note) <= 500),
        status TEXT NOT NULL CHECK(status IN ('active', 'inactive')),
        created_at TEXT NOT NULL,
        updated_at TEXT NOT NULL,
        CHECK(
            length(public_id) = 38
            AND substr(public_id, 1, 6) = 'entry_'
            AND substr(public_id, 7) NOT GLOB '*[^0-9a-f]*'
        ),
        CHECK(
            COALESCE(purchase_amount_minor, 0) > 0
            OR COALESCE(received_income_minor, 0) > 0
            OR COALESCE(received_points, 0) > 0
        ),
        CHECK(
            (
                purchase_amount_minor IS NULL
                AND received_income_minor IS NULL
                AND currency IS NULL
            )
            OR (
                (purchase_amount_minor IS NOT NULL OR received_income_minor IS NOT NULL)
                AND currency IS NOT NULL
            )
        ),
        FOREIGN KEY(user_id) REFERENCES users(user_id),
        FOREIGN KEY(personal_place_id, user_id)
            REFERENCES personal_places(public_id, user_id)
    )
    """)

    cursor.execute("""
    CREATE INDEX IF NOT EXISTS idx_personal_place_entries_owner_status
    ON personal_place_entries(user_id, status, occurred_at, public_id)
    """)

    cursor.execute("""
    CREATE INDEX IF NOT EXISTS idx_personal_place_entries_place
    ON personal_place_entries(
        user_id, personal_place_id, status, occurred_at, public_id
    )
    """)

    cursor.execute("""
    CREATE TRIGGER IF NOT EXISTS trg_personal_place_entries_no_delete
    BEFORE DELETE ON personal_place_entries
    FOR EACH ROW
    BEGIN
        SELECT RAISE(ABORT, 'personal place entries use deactivation');
    END
    """)

    cursor.execute("""
    CREATE TABLE IF NOT EXISTS guide_shop_link_requests (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        guide_os_id TEXT NOT NULL,
        token_hash TEXT NOT NULL UNIQUE,
        audience TEXT NOT NULL,
        status TEXT NOT NULL CHECK(status IN ('issued', 'consumed', 'revoked')),
        created_at TEXT NOT NULL,
        expires_at TEXT NOT NULL,
        consumed_at TEXT,
        revoked_at TEXT
    )
    """)

    cursor.execute("""
    CREATE INDEX IF NOT EXISTS idx_guide_shop_link_requests_guide
    ON guide_shop_link_requests(guide_os_id, audience)
    """)

    cursor.execute("""
    CREATE TABLE IF NOT EXISTS guide_shop_link_exchanges (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        link_exchange_id TEXT NOT NULL UNIQUE,
        link_request_id INTEGER NOT NULL UNIQUE,
        guide_os_id TEXT NOT NULL,
        service_subject TEXT NOT NULL,
        guide_membership_ref TEXT NOT NULL,
        status TEXT NOT NULL CHECK(status IN (
            'awaiting_guide_confirmation', 'active', 'revoked',
            'expired', 'conflict'
        )),
        token_expires_at TEXT NOT NULL,
        exchange_expires_at TEXT NOT NULL,
        created_at TEXT NOT NULL,
        updated_at TEXT NOT NULL,
        FOREIGN KEY(link_request_id) REFERENCES guide_shop_link_requests(id)
    )
    """)

    cursor.execute("""
    CREATE INDEX IF NOT EXISTS idx_guide_shop_link_exchanges_scope
    ON guide_shop_link_exchanges(
        service_subject, guide_membership_ref, link_exchange_id
    )
    """)

    cursor.execute("""
    CREATE TABLE IF NOT EXISTS guide_shop_link_exchange_evidence (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        link_exchange_id TEXT NOT NULL,
        status TEXT NOT NULL CHECK(status IN ('active', 'revoked', 'conflict')),
        evidence_ref TEXT NOT NULL UNIQUE,
        occurred_at TEXT NOT NULL,
        UNIQUE(link_exchange_id, status),
        FOREIGN KEY(link_exchange_id)
            REFERENCES guide_shop_link_exchanges(link_exchange_id)
    )
    """)

    cursor.execute("""
    CREATE TRIGGER IF NOT EXISTS trg_guide_shop_link_exchanges_binding_immutable
    BEFORE UPDATE ON guide_shop_link_exchanges
    FOR EACH ROW
    WHEN
        NEW.id IS NOT OLD.id
        OR NEW.link_exchange_id IS NOT OLD.link_exchange_id
        OR NEW.link_request_id IS NOT OLD.link_request_id
        OR NEW.guide_os_id IS NOT OLD.guide_os_id
        OR NEW.service_subject IS NOT OLD.service_subject
        OR NEW.guide_membership_ref IS NOT OLD.guide_membership_ref
        OR NEW.token_expires_at IS NOT OLD.token_expires_at
        OR NEW.exchange_expires_at IS NOT OLD.exchange_expires_at
        OR NEW.created_at IS NOT OLD.created_at
    BEGIN
        SELECT RAISE(ABORT, 'link exchange binding is immutable');
    END
    """)

    cursor.execute("""
    CREATE TRIGGER IF NOT EXISTS trg_guide_shop_link_exchange_evidence_immutable
    BEFORE UPDATE ON guide_shop_link_exchange_evidence
    FOR EACH ROW
    BEGIN
        SELECT RAISE(ABORT, 'link exchange evidence is immutable');
    END
    """)

    cursor.execute("""
    CREATE TRIGGER IF NOT EXISTS trg_guide_shop_link_exchange_evidence_no_delete
    BEFORE DELETE ON guide_shop_link_exchange_evidence
    FOR EACH ROW
    BEGIN
        SELECT RAISE(ABORT, 'link exchange evidence is immutable');
    END
    """)

    cursor.execute("""
    CREATE TABLE IF NOT EXISTS guide_shop_link_jti_replay (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        jti_hash TEXT NOT NULL UNIQUE,
        claimed_at TEXT NOT NULL,
        retain_until TEXT NOT NULL
    )
    """)

    cursor.execute("""
    CREATE TABLE IF NOT EXISTS guide_shop_lifecycle_jti_replay (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        jti_hash TEXT NOT NULL UNIQUE,
        claimed_at TEXT NOT NULL,
        retain_until TEXT NOT NULL
    )
    """)

    cursor.execute("""
    CREATE TABLE IF NOT EXISTS guide_shop_navigation_tokens (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        token_hash TEXT NOT NULL UNIQUE,
        telegram_user_id INTEGER NOT NULL,
        route_kind TEXT NOT NULL,
        object_id TEXT,
        cursor TEXT,
        points_status TEXT,
        created_at TEXT NOT NULL,
        expires_at TEXT NOT NULL,
        consumed_at TEXT,
        revoked_at TEXT,
        status TEXT NOT NULL CHECK(status IN ('issued', 'consumed', 'revoked'))
    )
    """)

    cursor.execute("""
    CREATE INDEX IF NOT EXISTS idx_guide_shop_navigation_user_status
    ON guide_shop_navigation_tokens(telegram_user_id, status)
    """)

    cursor.execute("""
    CREATE TABLE IF NOT EXISTS guide_shop_event_inbox (
        event_id TEXT PRIMARY KEY,
        event_type TEXT NOT NULL,
        event_version TEXT NOT NULL,
        schema_version TEXT NOT NULL,
        occurred_at TEXT NOT NULL,
        producer TEXT NOT NULL,
        guide_os_id TEXT NOT NULL,
        subject_type TEXT NOT NULL,
        subject_id TEXT NOT NULL,
        aggregate_version INTEGER NOT NULL CHECK(aggregate_version >= 1),
        state TEXT NOT NULL CHECK(state IN (
            'pending', 'processing', 'delivered', 'stale', 'dead_letter'
        )),
        received_at TEXT NOT NULL,
        attempt_count INTEGER NOT NULL DEFAULT 0 CHECK(attempt_count >= 0),
        max_attempts INTEGER NOT NULL DEFAULT 5 CHECK(
            max_attempts >= 1 AND max_attempts <= 20
        ),
        next_attempt_at TEXT,
        last_attempt_at TEXT,
        terminal_at TEXT,
        CHECK(attempt_count <= max_attempts)
    )
    """)

    cursor.execute("""
    CREATE INDEX IF NOT EXISTS idx_guide_shop_event_inbox_pending
    ON guide_shop_event_inbox(state, received_at, occurred_at, event_id)
    """)

    cursor.execute("""
    CREATE INDEX IF NOT EXISTS idx_guide_shop_event_inbox_aggregate
    ON guide_shop_event_inbox(
        guide_os_id, subject_type, subject_id, aggregate_version
    )
    """)

    cursor.execute("""
    CREATE TABLE IF NOT EXISTS guide_shop_event_watermarks (
        guide_os_id TEXT NOT NULL,
        subject_type TEXT NOT NULL,
        subject_id TEXT NOT NULL,
        highest_aggregate_version INTEGER NOT NULL CHECK(
            highest_aggregate_version >= 1
        ),
        event_id TEXT NOT NULL,
        updated_at TEXT NOT NULL,
        PRIMARY KEY(guide_os_id, subject_type, subject_id),
        FOREIGN KEY(event_id) REFERENCES guide_shop_event_inbox(event_id)
    )
    """)

    cursor.execute("""
    CREATE TRIGGER IF NOT EXISTS trg_guide_shop_event_inbox_content_immutable
    BEFORE UPDATE ON guide_shop_event_inbox
    FOR EACH ROW
    WHEN
        NEW.event_id IS NOT OLD.event_id
        OR NEW.event_type IS NOT OLD.event_type
        OR NEW.event_version IS NOT OLD.event_version
        OR NEW.schema_version IS NOT OLD.schema_version
        OR NEW.occurred_at IS NOT OLD.occurred_at
        OR NEW.producer IS NOT OLD.producer
        OR NEW.guide_os_id IS NOT OLD.guide_os_id
        OR NEW.subject_type IS NOT OLD.subject_type
        OR NEW.subject_id IS NOT OLD.subject_id
        OR NEW.aggregate_version IS NOT OLD.aggregate_version
        OR NEW.received_at IS NOT OLD.received_at
    BEGIN
        SELECT RAISE(ABORT, 'event inbox content is immutable');
    END
    """)

    cursor.execute("""
    CREATE TABLE IF NOT EXISTS guide_shop_event_checkpoints (
        guide_os_id TEXT PRIMARY KEY,
        cursor TEXT NOT NULL,
        generation INTEGER NOT NULL CHECK(generation >= 1),
        updated_at TEXT NOT NULL
    )
    """)

    cursor.execute("""
    CREATE TABLE IF NOT EXISTS guide_operator_service_jti_replay (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        jti_hash TEXT NOT NULL UNIQUE,
        claimed_at TEXT NOT NULL,
        retain_until TEXT NOT NULL
    )
    """)

    cursor.execute("""
    CREATE INDEX IF NOT EXISTS idx_go_service_jti_retain_until
    ON guide_operator_service_jti_replay(retain_until)
    """)

    cursor.execute("""
    CREATE TABLE IF NOT EXISTS guide_operator_connections (
        connection_id TEXT PRIMARY KEY,
        guide_os_id TEXT NOT NULL,
        company_id TEXT NOT NULL,
        company_name TEXT NOT NULL,
        status TEXT NOT NULL CHECK(
            status IN ('invited', 'confirmed', 'declined', 'disconnected')
        ),
        invitation_expires_at TEXT NOT NULL,
        invited_at TEXT NOT NULL,
        decided_at TEXT,
        disconnected_at TEXT,
        invite_event_id TEXT NOT NULL UNIQUE,
        disconnect_event_id TEXT UNIQUE,
        created_at TEXT NOT NULL,
        updated_at TEXT NOT NULL
    )
    """)

    cursor.execute("""
    CREATE INDEX IF NOT EXISTS idx_go_connections_guide_status
    ON guide_operator_connections(guide_os_id, status, invited_at)
    """)

    cursor.execute("""
    CREATE TABLE IF NOT EXISTS guide_operator_connection_inbox (
        event_id TEXT PRIMARY KEY,
        connection_id TEXT NOT NULL,
        guide_os_id TEXT NOT NULL,
        event_type TEXT NOT NULL CHECK(
            event_type IN (
                'guide_connection.invited.v1',
                'guide_connection.disconnected.v1'
            )
        ),
        payload_hash TEXT NOT NULL,
        received_at TEXT NOT NULL,
        result_status TEXT NOT NULL CHECK(result_status IN ('applied', 'duplicate'))
    )
    """)

    cursor.execute("""
    CREATE INDEX IF NOT EXISTS idx_go_connection_inbox_connection
    ON guide_operator_connection_inbox(connection_id, received_at)
    """)

    cursor.execute("""
    CREATE TABLE IF NOT EXISTS guide_operator_connection_decisions (
        decision_event_id TEXT PRIMARY KEY,
        connection_id TEXT NOT NULL UNIQUE,
        guide_os_id TEXT NOT NULL,
        decision_type TEXT NOT NULL CHECK(decision_type IN ('confirm', 'decline')),
        decided_at TEXT NOT NULL,
        created_at TEXT NOT NULL
    )
    """)

    # GC-2A: per-company, per-month guide consent to share busy days. A grant is
    # bound to the confirmed connection_id it was given under, so it never
    # survives disconnect -> decline -> reconnect (a new invitation is a new
    # connection_id).
    cursor.execute("""
    CREATE TABLE IF NOT EXISTS guide_operator_calendar_grants (
        guide_os_id TEXT NOT NULL,
        company_id TEXT NOT NULL,
        month TEXT NOT NULL CHECK(length(month) = 7),
        connection_id TEXT NOT NULL,
        granted_at TEXT NOT NULL,
        revoked_at TEXT,
        created_at TEXT NOT NULL,
        updated_at TEXT NOT NULL,
        PRIMARY KEY (guide_os_id, company_id, month),
        FOREIGN KEY (connection_id)
            REFERENCES guide_operator_connections(connection_id)
    )
    """)

    # Standing consent for the whole calendar of one company: every month from
    # from_month onwards, including months that do not exist yet. Bound to the
    # connection_id like a month grant.
    cursor.execute("""
    CREATE TABLE IF NOT EXISTS guide_operator_calendar_full_access (
        guide_os_id TEXT NOT NULL,
        company_id TEXT NOT NULL,
        connection_id TEXT NOT NULL,
        from_month TEXT NOT NULL CHECK(length(from_month) = 7),
        granted_at TEXT NOT NULL,
        revoked_at TEXT,
        created_at TEXT NOT NULL,
        updated_at TEXT NOT NULL,
        PRIMARY KEY (guide_os_id, company_id),
        FOREIGN KEY (connection_id)
            REFERENCES guide_operator_connections(connection_id)
    )
    """)

    cursor.execute("""
    CREATE TABLE IF NOT EXISTS guide_operator_offer_inbox (
        event_id TEXT PRIMARY KEY,
        assignment_id TEXT NOT NULL,
        guide_os_id TEXT NOT NULL,
        payload_hash TEXT NOT NULL,
        received_at TEXT NOT NULL,
        result_status TEXT NOT NULL CHECK(result_status IN ('applied', 'duplicate'))
    )
    """)

    cursor.execute("""
    CREATE INDEX IF NOT EXISTS idx_go_offer_inbox_assignment
    ON guide_operator_offer_inbox(assignment_id, received_at)
    """)

    cursor.execute("""
    CREATE TABLE IF NOT EXISTS guide_operator_cancellation_inbox (
        event_id TEXT PRIMARY KEY,
        assignment_id TEXT NOT NULL,
        guide_os_id TEXT NOT NULL,
        version_number INTEGER NOT NULL CHECK(version_number >= 1),
        payload_hash TEXT NOT NULL,
        received_at TEXT NOT NULL,
        result_status TEXT NOT NULL CHECK(result_status IN ('applied', 'duplicate'))
    )
    """)

    cursor.execute("""
    CREATE INDEX IF NOT EXISTS idx_go_cancellation_inbox_assignment
    ON guide_operator_cancellation_inbox(assignment_id, received_at)
    """)

    cursor.execute("""
    CREATE TABLE IF NOT EXISTS guide_operator_assignment_lifecycle_inbox (
        event_id TEXT PRIMARY KEY,
        event_type TEXT NOT NULL CHECK(
            event_type IN ('assignment.withdrawn.v1', 'assignment.expired.v1')
        ),
        assignment_id TEXT NOT NULL,
        guide_os_id TEXT NOT NULL,
        payload_hash TEXT NOT NULL,
        received_at TEXT NOT NULL,
        result_status TEXT NOT NULL CHECK(result_status IN ('applied', 'duplicate'))
    )
    """)

    cursor.execute("""
    CREATE INDEX IF NOT EXISTS idx_go_assignment_lifecycle_inbox_assignment
    ON guide_operator_assignment_lifecycle_inbox(assignment_id, received_at)
    """)

    cursor.execute("""
    CREATE TABLE IF NOT EXISTS go_operator_projection_release (
        tour_id INTEGER PRIMARY KEY
    )
    """)

    cursor.execute("""
    CREATE TABLE IF NOT EXISTS go_operator_projection_metadata_update (
        tour_id INTEGER PRIMARY KEY
    )
    """)

    cursor.execute("""
    CREATE TABLE IF NOT EXISTS go_operator_projection_occupancy_update (
        tour_id INTEGER PRIMARY KEY
    )
    """)

    cursor.execute("""
    CREATE TABLE IF NOT EXISTS guide_operator_projection_repair_inbox (
        repair_request_id TEXT PRIMARY KEY,
        assignment_id TEXT NOT NULL,
        guide_os_id TEXT NOT NULL,
        payload_hash TEXT NOT NULL,
        result_status TEXT NOT NULL CHECK(
            result_status IN ('applied', 'no-op', 'conflict')
        ),
        action TEXT NOT NULL CHECK(
            action IN ('recreate', 'repair_mismatch', 'release_stray', 'none')
        ),
        created_at TEXT NOT NULL
    )
    """)

    cursor.execute("""
    CREATE INDEX IF NOT EXISTS idx_go_projection_repair_inbox_assignment
    ON guide_operator_projection_repair_inbox(assignment_id, created_at)
    """)

    cursor.execute("""
    CREATE TABLE IF NOT EXISTS guide_operator_projection_repair_audits (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        repair_request_id TEXT NOT NULL,
        assignment_id TEXT NOT NULL,
        guide_os_id TEXT NOT NULL,
        action TEXT NOT NULL CHECK(
            action IN ('recreate', 'repair_mismatch', 'release_stray')
        ),
        result_status TEXT NOT NULL CHECK(result_status IN ('applied')),
        created_at TEXT NOT NULL
    )
    """)

    cursor.execute("""
    CREATE INDEX IF NOT EXISTS idx_go_projection_repair_audits_assignment
    ON guide_operator_projection_repair_audits(assignment_id, created_at)
    """)

    cursor.execute("""
    CREATE TABLE IF NOT EXISTS guide_operator_version_inbox (
        event_id TEXT PRIMARY KEY,
        assignment_id TEXT NOT NULL,
        guide_os_id TEXT NOT NULL,
        version_number INTEGER NOT NULL CHECK(version_number >= 2),
        payload_hash TEXT NOT NULL,
        received_at TEXT NOT NULL,
        result_status TEXT NOT NULL CHECK(result_status IN ('applied', 'duplicate'))
    )
    """)

    cursor.execute("""
    CREATE INDEX IF NOT EXISTS idx_go_version_inbox_assignment
    ON guide_operator_version_inbox(assignment_id, received_at)
    """)

    cursor.execute("""
    CREATE TABLE IF NOT EXISTS guide_operator_assignments (
        assignment_id TEXT PRIMARY KEY,
        guide_os_id TEXT NOT NULL,
        company_id TEXT NOT NULL,
        company_name TEXT NOT NULL,
        guide_connection_id TEXT NOT NULL,
        role TEXT NOT NULL,
        start_date TEXT NOT NULL,
        end_date TEXT NOT NULL,
        response_deadline TEXT,
        operator_message TEXT,
        status TEXT NOT NULL CHECK(
            status IN ('offered', 'accepted', 'declined', 'cancelled', 'withdrawn', 'expired')
        ),
        active_version_number INTEGER NOT NULL DEFAULT 1 CHECK(active_version_number >= 1),
        projection_tour_id INTEGER UNIQUE,
        offer_event_id TEXT NOT NULL UNIQUE,
        offered_at TEXT NOT NULL,
        decided_at TEXT,
        cancelled_at TEXT,
        cancellation_event_id TEXT UNIQUE,
        created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
        updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
        active_version_unread INTEGER NOT NULL DEFAULT 0
            CHECK(active_version_unread IN (0, 1)),
        pending_critical_version_number INTEGER
            CHECK(
                pending_critical_version_number IS NULL
                OR pending_critical_version_number >= 2
            ),
        CHECK(start_date <= end_date),
        FOREIGN KEY(projection_tour_id) REFERENCES tours(id)
    )
    """)

    cursor.execute("""
    CREATE INDEX IF NOT EXISTS idx_go_assignments_guide_status
    ON guide_operator_assignments(guide_os_id, status, start_date)
    """)

    cursor.execute("""
    CREATE TABLE IF NOT EXISTS guide_operator_assignment_versions (
        assignment_id TEXT NOT NULL,
        version_number INTEGER NOT NULL CHECK(version_number >= 1),
        severity TEXT NOT NULL CHECK(severity IN ('initial', 'ordinary', 'critical')),
        working_package_json TEXT NOT NULL,
        published_at TEXT NOT NULL,
        change_summary_json TEXT,
        source_event_id TEXT,
        PRIMARY KEY(assignment_id, version_number),
        FOREIGN KEY(assignment_id) REFERENCES guide_operator_assignments(assignment_id)
    )
    """)

    _migrate_guide_operator_ordinary_version_columns(cursor)
    _migrate_guide_operator_connection_columns(cursor)

    # Stage 2A: local-only explicit scope. Never backfill sparse days from v1.
    columns = {row["name"] for row in cursor.execute("PRAGMA table_info(guide_operator_assignments)")}
    if "projection_mode" not in columns:
        cursor.execute("ALTER TABLE guide_operator_assignments ADD COLUMN projection_mode "
                       "TEXT NOT NULL DEFAULT 'legacy_range' "
                       "CHECK(projection_mode IN ('legacy_range','explicit_days'))")
    if "operator_tour_id" not in columns:
        cursor.execute("ALTER TABLE guide_operator_assignments ADD COLUMN operator_tour_id TEXT")
    cursor.execute("""
        CREATE UNIQUE INDEX IF NOT EXISTS idx_go_daily_assignment_identity
        ON guide_operator_assignments(assignment_id,company_id,guide_os_id,operator_tour_id)
    """)
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS guide_operator_daily_projections (
            source_service TEXT NOT NULL CHECK(source_service='guide_operator'),
            company_id TEXT NOT NULL,
            assignment_id TEXT NOT NULL,
            guide_os_id TEXT NOT NULL,
            operator_tour_id TEXT NOT NULL,
            tour_day_id TEXT NOT NULL,
            calendar_date TEXT NOT NULL,
            active_version_number INTEGER NOT NULL CHECK(active_version_number>=1),
            projection_tour_id INTEGER NOT NULL UNIQUE REFERENCES tours(id),
            PRIMARY KEY(source_service,company_id,assignment_id,tour_day_id),
            UNIQUE(assignment_id,calendar_date),
            FOREIGN KEY(assignment_id,company_id,guide_os_id,operator_tour_id)
                REFERENCES guide_operator_assignments
                    (assignment_id,company_id,guide_os_id,operator_tour_id)
        )
    """)
    # Stage 5A.1: additive local agreed history; no inferred legacy backfill.
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS guide_operator_remuneration_versions (
            assignment_id TEXT NOT NULL,
            version_number INTEGER NOT NULL CHECK(version_number>=1),
            source_service TEXT NOT NULL CHECK(source_service='guide_operator'),
            company_id TEXT NOT NULL,
            guide_os_id TEXT NOT NULL,
            operator_tour_id TEXT NOT NULL,
            schema_version TEXT NOT NULL CHECK(schema_version='assignment.remuneration.v1'),
            currency TEXT NOT NULL CHECK(currency='USD'),
            scale INTEGER NOT NULL CHECK(typeof(scale)='integer' AND scale=0),
            default_daily_usd INTEGER CHECK(default_daily_usd IS NULL OR
                (typeof(default_daily_usd)='integer' AND default_daily_usd BETWEEN 0 AND 9007199254740991)),
            known_total_usd INTEGER NOT NULL CHECK(typeof(known_total_usd)='integer'
                AND known_total_usd BETWEEN 0 AND 9007199254740991),
            unknown_day_count INTEGER NOT NULL CHECK(unknown_day_count>=0),
            agreed_at TEXT NOT NULL,
            PRIMARY KEY(assignment_id,version_number),
            FOREIGN KEY(assignment_id,version_number)
                REFERENCES guide_operator_assignment_versions(assignment_id,version_number),
            FOREIGN KEY(assignment_id,company_id,guide_os_id,operator_tour_id)
                REFERENCES guide_operator_assignments(assignment_id,company_id,guide_os_id,operator_tour_id)
        )
    """)
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS guide_operator_remuneration_days (
            assignment_id TEXT NOT NULL,
            tour_day_id TEXT NOT NULL,
            version_number INTEGER NOT NULL,
            calendar_date TEXT NOT NULL,
            amount_usd INTEGER CHECK(amount_usd IS NULL OR
                (typeof(amount_usd)='integer' AND amount_usd BETWEEN 0 AND 9007199254740991)),
            source TEXT NOT NULL CHECK(source IN ('default','manual')),
            PRIMARY KEY(assignment_id,tour_day_id,version_number),
            UNIQUE(assignment_id,version_number,calendar_date),
            FOREIGN KEY(assignment_id,version_number)
                REFERENCES guide_operator_remuneration_versions(assignment_id,version_number)
        )
    """)
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS guide_operator_remuneration_effective (
            source_service TEXT NOT NULL CHECK(source_service='guide_operator'),
            company_id TEXT NOT NULL,
            assignment_id TEXT NOT NULL,
            guide_os_id TEXT NOT NULL,
            operator_tour_id TEXT NOT NULL,
            tour_day_id TEXT NOT NULL,
            last_agreed_version_number INTEGER NOT NULL,
            effective_version_number INTEGER,
            state TEXT NOT NULL CHECK(state IN ('active','removed','cancelled')),
            updated_at TEXT NOT NULL,
            PRIMARY KEY(source_service,company_id,assignment_id,tour_day_id),
            CHECK((state='active' AND effective_version_number IS NOT NULL
                    AND effective_version_number=last_agreed_version_number)
                OR (state IN ('removed','cancelled') AND effective_version_number IS NULL)),
            FOREIGN KEY(assignment_id,tour_day_id,last_agreed_version_number)
                REFERENCES guide_operator_remuneration_days(assignment_id,tour_day_id,version_number),
            FOREIGN KEY(assignment_id,company_id,guide_os_id,operator_tour_id)
                REFERENCES guide_operator_assignments(assignment_id,company_id,guide_os_id,operator_tour_id)
        )
    """)
    for table in ('guide_operator_remuneration_versions', 'guide_operator_remuneration_days'):
        for operation in ('UPDATE', 'DELETE'):
            cursor.execute(f"""
                CREATE TRIGGER IF NOT EXISTS trg_{table}_immutable_{operation.lower()}
                BEFORE {operation} ON {table}
                BEGIN SELECT RAISE(ABORT,'agreed remuneration history is immutable'); END
            """)

    cursor.execute("""
        CREATE TABLE IF NOT EXISTS guide_operator_daily_operation_inbox (
            event_id TEXT PRIMARY KEY,
            assignment_id TEXT NOT NULL REFERENCES guide_operator_assignments(assignment_id),
            payload_hash TEXT NOT NULL,
            result_json TEXT NOT NULL
        )
    """)
    cursor.execute("""
        CREATE TRIGGER IF NOT EXISTS trg_go_explicit_identity_immutable
        BEFORE UPDATE ON guide_operator_assignments
        WHEN OLD.projection_mode='explicit_days' AND (
            NEW.projection_mode IS NOT OLD.projection_mode OR
            NEW.operator_tour_id IS NOT OLD.operator_tour_id OR
            NEW.company_id IS NOT OLD.company_id OR NEW.guide_os_id IS NOT OLD.guide_os_id OR
            NEW.projection_tour_id IS NOT NULL OR NEW.operator_tour_id IS NULL)
        BEGIN SELECT RAISE(ABORT,'explicit assignment identity is immutable'); END
    """)
    cursor.execute("""
        CREATE TRIGGER IF NOT EXISTS trg_go_explicit_insert_identity
        BEFORE INSERT ON guide_operator_assignments
        WHEN NEW.projection_mode='explicit_days' AND
             (NEW.operator_tour_id IS NULL OR NEW.projection_tour_id IS NOT NULL)
        BEGIN SELECT RAISE(ABORT,'explicit assignment requires daily identity'); END
    """)

    cursor.execute("""
    CREATE UNIQUE INDEX IF NOT EXISTS idx_go_assignment_versions_source_event
    ON guide_operator_assignment_versions(source_event_id)
    WHERE source_event_id IS NOT NULL
    """)

    cursor.execute("""
    CREATE TABLE IF NOT EXISTS guide_operator_assignment_decisions (
        decision_event_id TEXT PRIMARY KEY,
        assignment_id TEXT NOT NULL UNIQUE,
        guide_os_id TEXT NOT NULL,
        decision_type TEXT NOT NULL CHECK(decision_type IN ('accept', 'decline')),
        version_number INTEGER NOT NULL CHECK(version_number >= 1),
        decided_at TEXT NOT NULL,
        created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
        FOREIGN KEY(assignment_id) REFERENCES guide_operator_assignments(assignment_id)
    )
    """)

    cursor.execute("""
    CREATE TABLE IF NOT EXISTS guide_operator_version_acknowledgements (
        decision_event_id TEXT PRIMARY KEY,
        assignment_id TEXT NOT NULL,
        guide_os_id TEXT NOT NULL,
        version_number INTEGER NOT NULL CHECK(version_number >= 1),
        acknowledged_at TEXT NOT NULL,
        created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
        UNIQUE(assignment_id, version_number),
        FOREIGN KEY(assignment_id) REFERENCES guide_operator_assignments(assignment_id)
    )
    """)

    cursor.execute("""
    CREATE INDEX IF NOT EXISTS idx_go_version_ack_guide
    ON guide_operator_version_acknowledgements(guide_os_id, assignment_id)
    """)

    cursor.execute("""
    CREATE TABLE IF NOT EXISTS guide_operator_critical_version_decisions (
        decision_event_id TEXT PRIMARY KEY,
        assignment_id TEXT NOT NULL,
        guide_os_id TEXT NOT NULL,
        version_number INTEGER NOT NULL CHECK(version_number >= 2),
        decision_type TEXT NOT NULL
            CHECK(decision_type IN ('confirm_critical', 'reject_critical')),
        decided_at TEXT NOT NULL,
        created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
        UNIQUE(assignment_id, version_number),
        FOREIGN KEY(assignment_id) REFERENCES guide_operator_assignments(assignment_id)
    )
    """)

    cursor.execute("""
    CREATE INDEX IF NOT EXISTS idx_go_critical_version_decisions_guide
    ON guide_operator_critical_version_decisions(guide_os_id, assignment_id)
    """)

    # Immediate day cancellations: permanent records, also the inbox/replay identity.
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS guide_operator_day_cancellations (
            event_id TEXT PRIMARY KEY,
            assignment_id TEXT NOT NULL REFERENCES guide_operator_assignments(assignment_id),
            guide_os_id TEXT NOT NULL,
            actor TEXT NOT NULL CHECK(actor IN ('guide','operator')),
            reason TEXT NOT NULL,
            whole INTEGER NOT NULL CHECK(whole IN (0,1)),
            base_version_number INTEGER NOT NULL CHECK(base_version_number>=1),
            days_json TEXT NOT NULL,
            cancelled_at TEXT NOT NULL,
            payload_hash TEXT NOT NULL,
            applied INTEGER NOT NULL CHECK(applied IN (0,1))
        )
    """)
    cursor.execute("""
        CREATE INDEX IF NOT EXISTS idx_go_day_cancellations_assignment
        ON guide_operator_day_cancellations(assignment_id)
    """)

    cursor.execute("""
    CREATE TABLE IF NOT EXISTS guide_operator_outbox (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        event_id TEXT NOT NULL UNIQUE,
        event_type TEXT NOT NULL,
        aggregate_type TEXT NOT NULL,
        aggregate_id TEXT NOT NULL,
        guide_os_id TEXT NOT NULL,
        payload_json TEXT NOT NULL,
        created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
        delivered_at TEXT,
        attempt_count INTEGER NOT NULL DEFAULT 0 CHECK(attempt_count >= 0),
        next_attempt_at TEXT,
        last_error_code TEXT
    )
    """)

    cursor.execute("""
    CREATE INDEX IF NOT EXISTS idx_go_outbox_pending
    ON guide_operator_outbox(delivered_at, created_at, id)
    """)

    _migrate_guide_operator_outbox_delivery_columns(cursor)

    cursor.execute(_guide_notifications_table_sql("guide_operator_guide_notifications"))

    cursor.execute("""
    CREATE INDEX IF NOT EXISTS idx_go_guide_notifications_guide_created
    ON guide_operator_guide_notifications(guide_os_id, created_at, id)
    """)

    cursor.execute("""
    CREATE INDEX IF NOT EXISTS idx_go_guide_notifications_pending
    ON guide_operator_guide_notifications(delivery_status, created_at, id)
    """)

    _create_guide_exchange_tables(cursor)

    # Recreate update trigger so GO7D1 metadata + GO7E2 occupancy allowlists apply.
    cursor.execute("DROP TRIGGER IF EXISTS trg_tours_operator_managed_no_update")
    cursor.execute("""
    CREATE TRIGGER trg_tours_operator_managed_no_update
    BEFORE UPDATE ON tours
    FOR EACH ROW
    WHEN OLD.source = 'guide_operator'
     AND NOT (
         (
             EXISTS (
                 SELECT 1 FROM go_operator_projection_metadata_update
                 WHERE tour_id = OLD.id
             )
             AND NEW.user_id = OLD.user_id
             AND NEW.start_date = OLD.start_date
             AND NEW.end_date = OLD.end_date
             AND NEW.status = OLD.status
             AND NEW.entry_type = OLD.entry_type
             AND NEW.source = OLD.source
             AND NEW.income IS OLD.income
             AND NEW.payment_status IS OLD.payment_status
             AND NEW.note IS OLD.note
             AND NEW.tour_group_id IS OLD.tour_group_id
             AND NEW.start_time IS OLD.start_time
             AND NEW.end_time IS OLD.end_time
         )
         OR (
             EXISTS (
                 SELECT 1 FROM go_operator_projection_occupancy_update
                 WHERE tour_id = OLD.id
             )
             AND NEW.user_id = OLD.user_id
             AND NEW.status = OLD.status
             AND NEW.entry_type = OLD.entry_type
             AND NEW.source = OLD.source
             AND NEW.income IS OLD.income
             AND NEW.payment_status IS OLD.payment_status
             AND NEW.note IS OLD.note
             AND NEW.tour_group_id IS OLD.tour_group_id
             AND NEW.start_time IS OLD.start_time
             AND NEW.end_time IS OLD.end_time
         )
     )
    BEGIN
        SELECT RAISE(ABORT, 'operator-managed calendar entry is protected');
    END
    """)

    # Recreate delete trigger so GO7B1 release allowlist is applied on existing DBs.
    cursor.execute("DROP TRIGGER IF EXISTS trg_tours_operator_managed_no_delete")
    cursor.execute("""
    CREATE TRIGGER trg_tours_operator_managed_no_delete
    BEFORE DELETE ON tours
    FOR EACH ROW
    WHEN OLD.source = 'guide_operator'
     AND NOT EXISTS (
         SELECT 1 FROM go_operator_projection_release WHERE tour_id = OLD.id
     )
    BEGIN
        SELECT RAISE(ABORT, 'operator-managed calendar entry is protected');
    END
    """)

    cursor.execute("""
    CREATE TABLE IF NOT EXISTS events (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        user_id INTEGER,
        event_name TEXT NOT NULL,
        created_at TEXT DEFAULT CURRENT_TIMESTAMP
    )
    """)

    cursor.execute("""
    CREATE INDEX IF NOT EXISTS idx_events_created_at
    ON events(created_at)
    """)

    cursor.execute("""
    CREATE INDEX IF NOT EXISTS idx_events_user_created_at
    ON events(user_id, created_at)
    """)

    cursor.execute("""
    CREATE INDEX IF NOT EXISTS idx_events_name_created_at
    ON events(event_name, created_at)
    """)

    cursor.execute("""
    CREATE TABLE IF NOT EXISTS miniapp_idempotency (
        user_id INTEGER NOT NULL,
        endpoint TEXT NOT NULL,
        idempotency_key TEXT NOT NULL,
        body_hash TEXT NOT NULL,
        status_code INTEGER NOT NULL,
        response_body TEXT NOT NULL,
        created_at TEXT DEFAULT CURRENT_TIMESTAMP,
        PRIMARY KEY (user_id, endpoint, idempotency_key)
    )
    """)

    cursor.execute("""
    CREATE TABLE IF NOT EXISTS miniapp_sessions (
        token_hash TEXT PRIMARY KEY,
        user_id INTEGER NOT NULL,
        expires_at TEXT NOT NULL,
        created_at TEXT DEFAULT CURRENT_TIMESTAMP
    )
    """)
    cursor.execute("""
    CREATE INDEX IF NOT EXISTS idx_miniapp_sessions_user_id
    ON miniapp_sessions(user_id)
    """)
    cursor.execute(
        """
        UPDATE tours
        SET status = ?
        WHERE status = 'Бронь'
        """,
        (STATUS_RESERVED,),
    )

    cursor.execute(
        """
        UPDATE tours
        SET status = ?
        WHERE status = 'Занято'
        """,
        (STATUS_CONFIRMED,),
    )
    logger.info("SQLite status migration checked")


def _migrate_guide_operator_connection_columns(
    cursor: sqlite3.Cursor,
) -> None:
    """Add GO8C2 guide_connection_id on databases created before that stage."""
    cursor.execute("PRAGMA table_info(guide_operator_assignments)")
    assignment_columns = {info["name"] for info in cursor.fetchall()}
    if "guide_connection_id" not in assignment_columns:
        cursor.execute(
            """
            ALTER TABLE guide_operator_assignments
            ADD COLUMN guide_connection_id TEXT
            """
        )


def _migrate_guide_operator_outbox_delivery_columns(
    cursor: sqlite3.Cursor,
) -> None:
    """Add GO8F2A claim/retry columns on databases created before that stage."""
    cursor.execute("PRAGMA table_info(guide_operator_outbox)")
    columns = {info["name"] for info in cursor.fetchall()}
    if not columns:
        return
    if "next_attempt_at" not in columns:
        cursor.execute(
            """
            ALTER TABLE guide_operator_outbox
            ADD COLUMN next_attempt_at TEXT
            """
        )
    if "last_error_code" not in columns:
        cursor.execute(
            """
            ALTER TABLE guide_operator_outbox
            ADD COLUMN last_error_code TEXT
            """
        )


def _migrate_guide_operator_ordinary_version_columns(
    cursor: sqlite3.Cursor,
) -> None:
    """Add GO7D1/GO7E1 version columns on databases created before those stages."""
    cursor.execute("PRAGMA table_info(guide_operator_assignments)")
    assignment_columns = {info["name"] for info in cursor.fetchall()}
    if "active_version_unread" not in assignment_columns:
        cursor.execute(
            """
            ALTER TABLE guide_operator_assignments
            ADD COLUMN active_version_unread INTEGER NOT NULL DEFAULT 0
            """
        )
    if "pending_critical_version_number" not in assignment_columns:
        cursor.execute(
            """
            ALTER TABLE guide_operator_assignments
            ADD COLUMN pending_critical_version_number INTEGER
            """
        )

    cursor.execute("PRAGMA table_info(guide_operator_assignment_versions)")
    version_columns = {info["name"] for info in cursor.fetchall()}
    if "change_summary_json" not in version_columns:
        cursor.execute(
            """
            ALTER TABLE guide_operator_assignment_versions
            ADD COLUMN change_summary_json TEXT
            """
        )
    if "source_event_id" not in version_columns:
        cursor.execute(
            """
            ALTER TABLE guide_operator_assignment_versions
            ADD COLUMN source_event_id TEXT
            """
        )


def _guide_operator_assignments_needs_cancellation_migration(
    cursor: sqlite3.Cursor,
) -> bool:
    cursor.execute(
        """
        SELECT sql FROM sqlite_master
        WHERE type = 'table' AND name = 'guide_operator_assignments'
        """
    )
    row = cursor.fetchone()
    if row is None:
        return False
    sql = row["sql"] or ""
    cursor.execute("PRAGMA table_info(guide_operator_assignments)")
    columns = {info["name"] for info in cursor.fetchall()}
    return (
        "'cancelled'" not in sql
        or "cancelled_at" not in columns
        or "cancellation_event_id" not in columns
    )


def _migrate_guide_operator_assignments_cancellation(
    conn: sqlite3.Connection,
) -> None:
    """Rebuild assignments table for cancelled status (autocommit; FK toggle).

    SQLite cannot ALTER a CHECK constraint and cannot change foreign_keys inside
    a multi-statement transaction, so this runs before BEGIN IMMEDIATE.
    """
    cursor = conn.cursor()
    if not _guide_operator_assignments_needs_cancellation_migration(cursor):
        return

    cursor.execute("PRAGMA foreign_keys = OFF")
    try:
        cursor.execute(
            """
            CREATE TABLE guide_operator_assignments__go7b1 (
                assignment_id TEXT PRIMARY KEY,
                guide_os_id TEXT NOT NULL,
                company_id TEXT NOT NULL,
                company_name TEXT NOT NULL,
                role TEXT NOT NULL,
                start_date TEXT NOT NULL,
                end_date TEXT NOT NULL,
                response_deadline TEXT,
                operator_message TEXT,
                status TEXT NOT NULL CHECK(
                    status IN ('offered', 'accepted', 'declined', 'cancelled')
                ),
                active_version_number INTEGER NOT NULL DEFAULT 1
                    CHECK(active_version_number >= 1),
                projection_tour_id INTEGER UNIQUE,
                offer_event_id TEXT NOT NULL UNIQUE,
                offered_at TEXT NOT NULL,
                decided_at TEXT,
                cancelled_at TEXT,
                cancellation_event_id TEXT UNIQUE,
                created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                CHECK(start_date <= end_date),
                FOREIGN KEY(projection_tour_id) REFERENCES tours(id)
            )
            """
        )
        cursor.execute("PRAGMA table_info(guide_operator_assignments)")
        existing = {info["name"] for info in cursor.fetchall()}
        cancelled_at_expr = (
            "cancelled_at" if "cancelled_at" in existing else "NULL"
        )
        cancellation_event_expr = (
            "cancellation_event_id"
            if "cancellation_event_id" in existing
            else "NULL"
        )
        cursor.execute(
            f"""
            INSERT INTO guide_operator_assignments__go7b1 (
                assignment_id, guide_os_id, company_id, company_name, role,
                start_date, end_date, response_deadline, operator_message,
                status, active_version_number, projection_tour_id,
                offer_event_id, offered_at, decided_at, cancelled_at,
                cancellation_event_id, created_at, updated_at
            )
            SELECT
                assignment_id, guide_os_id, company_id, company_name, role,
                start_date, end_date, response_deadline, operator_message,
                status, active_version_number, projection_tour_id,
                offer_event_id, offered_at, decided_at,
                {cancelled_at_expr}, {cancellation_event_expr},
                created_at, updated_at
            FROM guide_operator_assignments
            """
        )
        cursor.execute("DROP TABLE guide_operator_assignments")
        cursor.execute(
            """
            ALTER TABLE guide_operator_assignments__go7b1
            RENAME TO guide_operator_assignments
            """
        )
        cursor.execute(
            """
            CREATE INDEX IF NOT EXISTS idx_go_assignments_guide_status
            ON guide_operator_assignments(guide_os_id, status, start_date)
            """
        )
        conn.commit()
        logger.info("Guide Operator assignments schema migrated for cancellation")
    finally:
        cursor.execute("PRAGMA foreign_keys = ON")


def _migrate_guide_operator_assignments_lifecycle(
    conn: sqlite3.Connection,
) -> None:
    """Extend the assignment status CHECK for authoritative offer termination."""
    cursor = conn.cursor()
    row = cursor.execute(
        """
        SELECT sql FROM sqlite_master
        WHERE type = 'table' AND name = 'guide_operator_assignments'
        """
    ).fetchone()
    if row is None or all(status in (row["sql"] or "") for status in ("'withdrawn'", "'expired'")):
        return

    cursor.execute("PRAGMA foreign_keys = OFF")
    try:
        columns = {
            info["name"]
            for info in cursor.execute(
                "PRAGMA table_info(guide_operator_assignments)"
            ).fetchall()
        }
        guide_connection_expr = (
            "guide_connection_id" if "guide_connection_id" in columns else "NULL"
        )
        active_unread_expr = (
            "active_version_unread" if "active_version_unread" in columns else "0"
        )
        pending_critical_expr = (
            "pending_critical_version_number"
            if "pending_critical_version_number" in columns
            else "NULL"
        )
        cursor.execute(
            """
            CREATE TABLE guide_operator_assignments__go13i1 (
                assignment_id TEXT PRIMARY KEY,
                guide_os_id TEXT NOT NULL,
                company_id TEXT NOT NULL,
                company_name TEXT NOT NULL,
                guide_connection_id TEXT,
                role TEXT NOT NULL,
                start_date TEXT NOT NULL,
                end_date TEXT NOT NULL,
                response_deadline TEXT,
                operator_message TEXT,
                status TEXT NOT NULL CHECK(
                    status IN (
                        'offered', 'accepted', 'declined', 'cancelled',
                        'withdrawn', 'expired'
                    )
                ),
                active_version_number INTEGER NOT NULL DEFAULT 1
                    CHECK(active_version_number >= 1),
                projection_tour_id INTEGER UNIQUE,
                offer_event_id TEXT NOT NULL UNIQUE,
                offered_at TEXT NOT NULL,
                decided_at TEXT,
                cancelled_at TEXT,
                cancellation_event_id TEXT UNIQUE,
                created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                active_version_unread INTEGER NOT NULL DEFAULT 0
                    CHECK(active_version_unread IN (0, 1)),
                pending_critical_version_number INTEGER CHECK(
                    pending_critical_version_number IS NULL
                    OR pending_critical_version_number >= 2
                ),
                CHECK(start_date <= end_date),
                FOREIGN KEY(projection_tour_id) REFERENCES tours(id)
            )
            """
        )
        cursor.execute(
            f"""
            INSERT INTO guide_operator_assignments__go13i1 (
                assignment_id, guide_os_id, company_id, company_name,
                guide_connection_id, role, start_date, end_date,
                response_deadline, operator_message, status,
                active_version_number, projection_tour_id, offer_event_id,
                offered_at, decided_at, cancelled_at, cancellation_event_id,
                created_at, updated_at, active_version_unread,
                pending_critical_version_number
            )
            SELECT
                assignment_id, guide_os_id, company_id, company_name,
                {guide_connection_expr}, role, start_date, end_date,
                response_deadline, operator_message, status,
                active_version_number, projection_tour_id, offer_event_id,
                offered_at, decided_at, cancelled_at, cancellation_event_id,
                created_at, updated_at, {active_unread_expr},
                {pending_critical_expr}
            FROM guide_operator_assignments
            """
        )
        cursor.execute("DROP TABLE guide_operator_assignments")
        cursor.execute(
            """
            ALTER TABLE guide_operator_assignments__go13i1
            RENAME TO guide_operator_assignments
            """
        )
        cursor.execute(
            """
            CREATE INDEX IF NOT EXISTS idx_go_assignments_guide_status
            ON guide_operator_assignments(guide_os_id, status, start_date)
            """
        )
        conn.commit()
        logger.info("Guide Operator assignments schema migrated for offer lifecycle")
    finally:
        cursor.execute("PRAGMA foreign_keys = ON")


_GUIDE_NOTIFICATION_COLUMNS = (
    "id", "source_event_id", "guide_os_id", "notification_type", "company_name",
    "connection_id", "assignment_id", "version_number", "deep_link_target", "created_at",
    "delivery_status", "delivered_at", "failed_at", "attempt_count", "last_error_code",
    "next_attempt_at",
)
_GUIDE_NOTIFICATION_INDEXES = (
    "CREATE INDEX IF NOT EXISTS idx_go_guide_notifications_guide_created "
    "ON guide_operator_guide_notifications(guide_os_id, created_at, id)",
    "CREATE INDEX IF NOT EXISTS idx_go_guide_notifications_pending "
    "ON guide_operator_guide_notifications(delivery_status, created_at, id)",
)


def _guide_notifications_table_sql(name: str, *, if_not_exists: bool = True) -> str:
    """Guide notification table, including the Guide Exchange types (EX-2)."""
    guard = "IF NOT EXISTS " if if_not_exists else ""
    return f"""
    CREATE TABLE {guard}{name} (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        source_event_id TEXT NOT NULL UNIQUE,
        guide_os_id TEXT NOT NULL,
        notification_type TEXT NOT NULL CHECK(
            notification_type IN (
                'connection_invitation',
                'assignment_offer',
                'ordinary_version_change',
                'critical_confirmation_required',
                'assignment_cancellation',
                'connection_disconnection',
                'guide_request_received',
                'guide_request_closed'
            )
        ),
        company_name TEXT NOT NULL,
        connection_id TEXT,
        assignment_id TEXT,
        version_number INTEGER CHECK(
            version_number IS NULL OR version_number >= 1
        ),
        deep_link_target TEXT NOT NULL,
        created_at TEXT NOT NULL,
        delivery_status TEXT NOT NULL DEFAULT 'pending' CHECK(
            delivery_status IN ('pending', 'delivered', 'failed')
        ),
        delivered_at TEXT,
        failed_at TEXT,
        attempt_count INTEGER NOT NULL DEFAULT 0 CHECK(attempt_count >= 0),
        last_error_code TEXT,
        next_attempt_at TEXT,
        guide_request_recipient_id TEXT,
        CHECK (
            (
                notification_type IN (
                    'connection_invitation',
                    'connection_disconnection'
                )
                AND connection_id IS NOT NULL
                AND assignment_id IS NULL
                AND version_number IS NULL
                AND guide_request_recipient_id IS NULL
            )
            OR
            (
                notification_type IN (
                    'assignment_offer',
                    'ordinary_version_change',
                    'critical_confirmation_required',
                    'assignment_cancellation'
                )
                AND assignment_id IS NOT NULL
                AND connection_id IS NULL
                AND version_number IS NOT NULL
                AND version_number >= 1
                AND guide_request_recipient_id IS NULL
            )
            OR
            (
                notification_type IN (
                    'guide_request_received',
                    'guide_request_closed'
                )
                AND guide_request_recipient_id IS NOT NULL
                AND connection_id IS NULL
                AND assignment_id IS NULL
                AND version_number IS NULL
            )
        )
    )
    """


def _guide_notifications_need_exchange_rebuild(conn: sqlite3.Connection) -> bool:
    row = conn.execute(
        "SELECT sql FROM sqlite_master WHERE type='table' "
        "AND name='guide_operator_guide_notifications'"
    ).fetchone()
    return row is not None and "'guide_request_received'" not in (row[0] or "")


def _migrate_guide_operator_guide_notifications_exchange(
    conn: sqlite3.Connection,
) -> None:
    """Widen the notification type and shape CHECKs for Guide Exchange (EX-2).

    SQLite cannot alter a CHECK, so the table is rebuilt. The whole rebuild is one
    BEGIN IMMEDIATE transaction: any failure rolls back and leaves the old table and its
    rows untouched. The need is re-checked under the write lock, so concurrent or repeated
    startups are no-ops. Every row keeps every column value, including its id; the
    AUTOINCREMENT high-water mark and both indexes are restored.
    """
    if not _guide_notifications_need_exchange_rebuild(conn):
        return
    temporary = "guide_operator_guide_notifications__ex2"
    conn.execute("PRAGMA foreign_keys = OFF")
    try:
        conn.execute("BEGIN IMMEDIATE")
        try:
            if not _guide_notifications_need_exchange_rebuild(conn):
                conn.rollback()
                return
            present = {
                row[1]
                for row in conn.execute(
                    "PRAGMA table_info(guide_operator_guide_notifications)"
                ).fetchall()
            }
            if not set(_GUIDE_NOTIFICATION_COLUMNS) <= present or present - set(
                _GUIDE_NOTIFICATION_COLUMNS
            ):
                raise RuntimeError("Unexpected guide notification table shape")
            before = conn.execute(
                "SELECT COUNT(*) FROM guide_operator_guide_notifications"
            ).fetchone()[0]
            sequence = conn.execute(
                "SELECT seq FROM sqlite_sequence "
                "WHERE name='guide_operator_guide_notifications'"
            ).fetchone()
            columns = ", ".join(_GUIDE_NOTIFICATION_COLUMNS)
            conn.execute(_guide_notifications_table_sql(temporary, if_not_exists=False))
            conn.execute(
                f"INSERT INTO {temporary} ({columns}) "
                f"SELECT {columns} FROM guide_operator_guide_notifications ORDER BY id"
            )
            conn.execute("DROP TABLE guide_operator_guide_notifications")
            conn.execute(
                f"ALTER TABLE {temporary} RENAME TO guide_operator_guide_notifications"
            )
            for statement in _GUIDE_NOTIFICATION_INDEXES:
                conn.execute(statement)
            if sequence is not None:
                conn.execute(
                    "UPDATE sqlite_sequence SET seq = MAX(seq, ?) "
                    "WHERE name='guide_operator_guide_notifications'",
                    (sequence[0],),
                )
            after = conn.execute(
                "SELECT COUNT(*) FROM guide_operator_guide_notifications"
            ).fetchone()[0]
            if after != before:
                raise RuntimeError("Guide notification rebuild lost rows")
            conn.commit()
        except BaseException:
            conn.rollback()
            raise
        logger.info(
            "Guide Operator notification table rebuilt for Guide Exchange rows=%s", before
        )
    finally:
        conn.execute("PRAGMA foreign_keys = ON")


def _create_guide_exchange_tables(cursor: sqlite3.Cursor) -> None:
    """Guide Exchange recipient view, response history and inbox (contract 1.2)."""
    cursor.execute("""
    CREATE TABLE IF NOT EXISTS guide_exchange_requests (
        recipient_id TEXT PRIMARY KEY,
        request_id TEXT NOT NULL,
        guide_os_id TEXT NOT NULL,
        company_id TEXT NOT NULL,
        company_name TEXT NOT NULL,
        connection_id TEXT NOT NULL,
        days_json TEXT NOT NULL,
        start_date TEXT NOT NULL,
        end_date TEXT NOT NULL,
        day_count INTEGER NOT NULL CHECK(day_count BETWEEN 1 AND 31),
        total_usd INTEGER NOT NULL CHECK(total_usd >= 1),
        average_usd_cents INTEGER NOT NULL CHECK(average_usd_cents >= 0),
        city_codes_json TEXT NOT NULL,
        custom_cities_json TEXT NOT NULL,
        role TEXT NOT NULL,
        role_other_label TEXT,
        language TEXT,
        group_size INTEGER,
        description TEXT,
        response_deadline TEXT NOT NULL,
        published_at TEXT NOT NULL,
        state TEXT NOT NULL CHECK(
            state IN ('open', 'guide_selected', 'you_selected', 'closed')
        ),
        close_reason TEXT CHECK(
            close_reason IS NULL OR close_reason IN (
                'filled', 'cancelled', 'removed', 'offer_declined', 'offer_withdrawn'
            )
        ),
        state_seq INTEGER NOT NULL CHECK(state_seq >= 1),
        assignment_id TEXT,
        my_response_state TEXT NOT NULL DEFAULT 'none' CHECK(
            my_response_state IN ('none', 'active', 'withdrawn', 'lapsed')
        ),
        response_seq INTEGER NOT NULL DEFAULT 0 CHECK(response_seq >= 0),
        notified_at TEXT,
        created_at TEXT NOT NULL,
        updated_at TEXT NOT NULL,
        CHECK(start_date <= end_date),
        CHECK((state = 'closed') = (close_reason IS NOT NULL))
    )
    """)
    cursor.execute("""
    CREATE INDEX IF NOT EXISTS idx_guide_exchange_requests_guide_state
    ON guide_exchange_requests(guide_os_id, state, end_date)
    """)
    cursor.execute("""
    CREATE TABLE IF NOT EXISTS guide_exchange_responses (
        response_id TEXT PRIMARY KEY,
        recipient_id TEXT NOT NULL REFERENCES guide_exchange_requests(recipient_id),
        response_seq INTEGER NOT NULL CHECK(response_seq >= 1),
        action TEXT NOT NULL CHECK(action IN ('respond', 'withdraw', 'lapse')),
        kind TEXT CHECK(kind IS NULL OR kind IN ('accept_rate', 'counter')),
        total_usd INTEGER CHECK(total_usd IS NULL OR total_usd >= 1),
        comment TEXT,
        decision_event_id TEXT UNIQUE,
        outbox_event_id TEXT NOT NULL UNIQUE,
        created_at TEXT NOT NULL,
        UNIQUE(recipient_id, response_seq),
        CHECK(
            (action = 'respond' AND kind IS NOT NULL AND total_usd IS NOT NULL)
            OR (action != 'respond' AND kind IS NULL AND total_usd IS NULL
                AND comment IS NULL)
        )
    )
    """)
    cursor.execute("""
    CREATE TABLE IF NOT EXISTS guide_exchange_inbox (
        event_id TEXT PRIMARY KEY,
        event_type TEXT NOT NULL,
        recipient_id TEXT NOT NULL,
        payload_hash TEXT NOT NULL,
        result TEXT NOT NULL CHECK(result IN ('applied', 'stale')),
        received_at TEXT NOT NULL
    )
    """)


def init_db() -> None:
    """Initialize schema under an exclusive SQLite write lock.

    BEGIN IMMEDIATE serializes concurrent init_db callers so PRAGMA inspection
    and ALTER TABLE decisions cannot race. The lock is held until commit so
    writers that take BEGIN IMMEDIATE wait for migration to finish.

    WAL mode is enabled before BEGIN IMMEDIATE (it cannot change inside a
    transaction) and is not set on every connection, which previously raced
    with the exclusive init lock.
    """
    last_error: sqlite3.OperationalError | None = None

    for attempt in range(1, SQLITE_WRITE_RETRY_ATTEMPTS + 1):
        try:
            with get_db_connection() as conn:
                try:
                    mode = conn.execute("PRAGMA journal_mode").fetchone()[0]
                    if str(mode).lower() != "wal":
                        conn.execute("PRAGMA journal_mode = WAL")
                    # Autocommit: CHECK rebuild requires toggling foreign_keys.
                    _migrate_guide_operator_assignments_cancellation(conn)
                    _migrate_guide_operator_assignments_lifecycle(conn)
                    _migrate_guide_operator_guide_notifications_exchange(conn)
                    conn.execute("BEGIN IMMEDIATE")
                    if _INIT_DB_PAUSE_HOOK is not None:
                        _INIT_DB_PAUSE_HOOK()
                    _init_db_schema(conn)
                    conn.commit()
                    logger.info(
                        "SQLite initialized with WAL, busy_timeout and indexes"
                    )
                    return
                except Exception:
                    conn.rollback()
                    raise
        except sqlite3.OperationalError as exc:
            error_text = str(exc).lower()
            if "locked" not in error_text and "busy" not in error_text:
                raise
            last_error = exc
            logger.warning(
                "SQLite init attempt %s/%s failed due to lock: %s",
                attempt,
                SQLITE_WRITE_RETRY_ATTEMPTS,
                exc,
            )
            if attempt < SQLITE_WRITE_RETRY_ATTEMPTS:
                time.sleep(SQLITE_WRITE_RETRY_DELAY_SECONDS)

    if last_error is not None:
        raise last_error
    raise RuntimeError("Unexpected SQLite init retry flow reached")



def ensure_db_ready() -> None:
    """Deterministic readiness before operations that require migrated schema."""
    init_db()


def create_sqlite_backup(source_path: str, destination_path: str) -> None:
    """Create and verify an online SQLite backup, including committed WAL data."""
    source = sqlite3.connect(source_path, timeout=SQLITE_TIMEOUT_SECONDS)
    destination = sqlite3.connect(
        destination_path,
        timeout=SQLITE_TIMEOUT_SECONDS,
    )
    try:
        source.execute(f"PRAGMA busy_timeout = {SQLITE_BUSY_TIMEOUT_MS}")
        destination.execute(f"PRAGMA busy_timeout = {SQLITE_BUSY_TIMEOUT_MS}")
        source.backup(destination)
        result = destination.execute("PRAGMA quick_check").fetchone()
        if result is None or result[0] != "ok":
            raise RuntimeError("SQLite backup verification failed")
    finally:
        destination.close()
        source.close()
