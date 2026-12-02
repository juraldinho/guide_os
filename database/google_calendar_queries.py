"""Google Calendar storage primitives on caller-owned connections.

Mutations must run inside database.db.run_write_with_retry (or an explicit write
transaction). No helper opens, commits or rolls back a connection. OAuth attempts
are storage primitives only: no provider requests, encryption or tour creation.
Source linking/deletion suppression share caller transactions; no reimport path.
"""
from dataclasses import dataclass, replace
from datetime import date, datetime, timezone
import json
import hashlib


class GoogleCalendarStorageError(ValueError):
    """Invalid, stale, suppressed or inaccessible storage operation (no payload)."""


class GoogleCalendarSyncBusy(GoogleCalendarStorageError):
    """A current, compatible connection already has a live synchronization claim."""


@dataclass(frozen=True, repr=False)
class GoogleCalendarSyncClaim:
    scope: tuple[int, str, str]
    generation: int
    grant_epoch: int
    credential_tag: bytes
    query_version: str
    window_start: str
    window_end: str
    query_fingerprint: bytes
    claim_epoch: int
    lease_until: int
    mode: str
    position: int
    page_token: str | None
    sync_token: str | None


@dataclass(frozen=True, repr=False)
class GoogleCalendarSyncTask:
    id: int
    scope: tuple[int, str, str]
    generation: int
    revision: int
    failures: int


SYNC_SUCCESS_DELAY = 30 * 60
SYNC_BATCH_LIMIT = 8
_SYNC_DISPATCH_HOLD = 150
_SYNC_PAGE_LIMIT = 100
_SYNC_LEASE_LIMIT = 300


def _text(value):
    if not isinstance(value, str) or not value.strip():
        raise GoogleCalendarStorageError("Invalid storage value")
    return value


def _write(conn):
    if not conn.in_transaction:
        raise GoogleCalendarStorageError("Caller write transaction required")


def get_connection_state(conn, owner, account):
    row = conn.execute(
        "SELECT * FROM google_calendar_connections WHERE user_id=? AND account_key=?",
        (owner, account),
    ).fetchone()
    return dict(row) if row else None


def _active(conn, owner, account, generation):
    _write(conn)
    state = get_connection_state(conn, owner, account)
    if (type(generation) is not int or not state or state['status'] != 'connected'
            or state['generation'] != generation):
        raise GoogleCalendarStorageError("Stale or inaccessible connection")


def _next_generation(conn):
    generation = conn.execute("INSERT INTO google_calendar_generations DEFAULT VALUES").lastrowid
    conn.execute("DELETE FROM google_calendar_generations WHERE id=?", (generation,))
    return generation


def create_connection(conn, owner, account):
    _write(conn)
    _text(account)
    generation = _next_generation(conn)
    conn.execute(
        "INSERT INTO google_calendar_connections(user_id,account_key,status,generation) "
        "VALUES (?,?,'connected',?)", (owner, account, generation),
    )
    return generation


def reconnect(conn, owner, account, generation):
    _write(conn)
    state = get_connection_state(conn, owner, account)
    if type(generation) is not int or not state or state['generation'] != generation:
        raise GoogleCalendarStorageError("Stale or inaccessible connection")
    _invalidate_owner_oauth(conn, owner)
    # Reauthorization invalidates previous jobs and credentials; suppression is retained.
    _purge_content(conn, owner, account)
    next_generation = _next_generation(conn)
    conn.execute(
        "UPDATE google_calendar_connections SET status='connected',generation=?,"
        "updated_at=CURRENT_TIMESTAMP WHERE user_id=? AND account_key=?",
        (next_generation, owner, account),
    )
    return next_generation


def store_credentials(conn, owner, account, generation, ciphertext, key_version, grant_epoch=None):
    _active(conn, owner, account, generation)
    if type(ciphertext) is not bytes or not ciphertext:
        raise GoogleCalendarStorageError("Opaque ciphertext bytes required")
    _text(key_version)
    current_grant = grant_publication_epoch(conn, account)
    if (grant_epoch is None and current_grant != 0) or (grant_epoch is not None and
            (type(grant_epoch) is not int or grant_epoch != current_grant)):
        raise GoogleGrantFenceError("Google grant publication unavailable")
    conn.execute(
        "INSERT INTO google_calendar_credentials VALUES (?,?,?,?) "
        "ON CONFLICT(user_id,account_key) DO UPDATE SET "
        "ciphertext=excluded.ciphertext,key_version=excluded.key_version",
        (owner, account, ciphertext, key_version),
    )

    conn.execute("INSERT INTO google_calendar_credential_publications VALUES (?,?,?) "
                 "ON CONFLICT(user_id,account_key) DO UPDATE SET grant_epoch=excluded.grant_epoch",
                 (owner, account, current_grant))


def get_credentials(conn, owner, account):
    row = conn.execute(
        "SELECT ciphertext,key_version FROM google_calendar_credentials "
        "WHERE user_id=? AND account_key=?", (owner, account),
    ).fetchone()
    return dict(row) if row else None


def upsert_calendar(conn, owner, account, generation, calendar, *, selected, timezone_name):
    _active(conn, owner, account, generation)
    _text(calendar)
    _text(timezone_name)
    if type(selected) is not bool:
        raise GoogleCalendarStorageError("Selection must be boolean")
    conn.execute(
        "INSERT INTO google_calendar_calendars "
        "(user_id,account_key,calendar_key,selected,timezone) VALUES (?,?,?,?,?) "
        "ON CONFLICT(user_id,account_key,calendar_key) DO UPDATE SET "
        "selected=excluded.selected,timezone=excluded.timezone",
        (owner, account, calendar, int(selected), timezone_name),
    )


def list_calendars(conn, owner, account):
    return [dict(row) for row in conn.execute(
        "SELECT * FROM google_calendar_calendars WHERE user_id=? AND account_key=? "
        "ORDER BY calendar_key", (owner, account),
    )]


def occurrence_identity(event_id, *, series_id=None, original_start_type=None, original_start=None):
    """JSON tuple avoids delimiter collisions; dateTime is canonical UTC microseconds."""
    _text(event_id)
    if series_id is None:
        if original_start_type is not None or original_start is not None:
            raise GoogleCalendarStorageError("Incomplete recurrence identity")
        return json.dumps(['event', event_id], separators=(',', ':')), None
    _text(series_id)
    try:
        if original_start_type == 'date':
            normalized = date.fromisoformat(original_start).isoformat()
            if normalized != original_start:
                raise ValueError
        elif original_start_type == 'dateTime':
            parsed = datetime.fromisoformat(original_start)
            if parsed.tzinfo is None:
                raise ValueError
            normalized = parsed.astimezone(timezone.utc).isoformat(timespec='microseconds')
        else:
            raise ValueError
    except (ValueError, TypeError):
        raise GoogleCalendarStorageError("Invalid recurrence identity") from None
    return json.dumps(['recurring', series_id, original_start_type, normalized],
                      separators=(',', ':')), normalized


def get_source(conn, owner, account, calendar, occurrence):
    row = conn.execute(
        "SELECT * FROM google_calendar_sources WHERE user_id=? AND account_key=? "
        "AND calendar_key=? AND occurrence_key=?", (owner, account, calendar, occurrence),
    ).fetchone()
    return dict(row) if row else None


def upsert_source(conn, owner, account, generation, calendar, event_id, revision, *,
                  series_id=None, original_start_type=None, original_start=None):
    _active(conn, owner, account, generation)
    _text(revision)
    key, normalized = occurrence_identity(event_id, series_id=series_id,
        original_start_type=original_start_type, original_start=original_start)
    existing = get_source(conn, owner, account, calendar, key)
    if existing and existing['event_id'] != event_id:
        raise GoogleCalendarStorageError("Conflicting source alias")
    # UNIQUE event alias rejects a different occurrence using the same event ID.
    conn.execute(
        "INSERT INTO google_calendar_sources "
        "(user_id,account_key,calendar_key,occurrence_key,event_id,series_id,"
        "original_start_type,original_start,source_revision) VALUES (?,?,?,?,?,?,?,?,?) "
        "ON CONFLICT(user_id,account_key,calendar_key,occurrence_key) "
        "DO UPDATE SET source_revision=excluded.source_revision",
        (owner, account, calendar, key, event_id, series_id,
         original_start_type, normalized, revision),
    )
    return key


def store_candidate(conn, owner, account, generation, calendar, occurrence, revision, *,
                    source_snapshot, draft_content, daily_rate=None, rate_explicit=False):
    _active(conn, owner, account, generation)
    source = get_source(conn, owner, account, calendar, occurrence)
    if not source or source['disposition'] != 'candidate' or source['source_revision'] != revision:
        raise GoogleCalendarStorageError("Suppressed or stale source")
    if (type(rate_explicit) is not bool or
            (not rate_explicit and daily_rate is not None) or
            (rate_explicit and (type(daily_rate) is not int or
                               not 0 <= daily_rate <= 9223372036854775807))):
        raise GoogleCalendarStorageError("Invalid daily rate state")
    if not isinstance(source_snapshot, dict) or not isinstance(draft_content, dict):
        raise GoogleCalendarStorageError("Content objects required")
    snapshot = json.dumps(source_snapshot, allow_nan=False)
    draft = json.dumps(draft_content, allow_nan=False)
    conn.execute(
        "INSERT INTO google_calendar_candidates VALUES (?,?,?,?,?,?,?,?,?,?) "
        "ON CONFLICT(user_id,account_key,calendar_key,occurrence_key) DO UPDATE SET "
        "generation=excluded.generation,source_revision=excluded.source_revision,"
        "source_snapshot=excluded.source_snapshot,draft_content=excluded.draft_content,"
        "daily_rate=excluded.daily_rate,rate_explicit=excluded.rate_explicit",
        (owner, account, calendar, occurrence, generation, revision, snapshot, draft,
         daily_rate, int(rate_explicit)),
    )


def get_candidate(conn, owner, account, calendar, occurrence):
    row = conn.execute(
        "SELECT * FROM google_calendar_candidates WHERE user_id=? AND account_key=? "
        "AND calendar_key=? AND occurrence_key=?", (owner, account, calendar, occurrence),
    ).fetchone()
    return dict(row) if row else None


def suppress_source(conn, owner, account, generation, calendar, occurrence, disposition):
    _active(conn, owner, account, generation)
    source = get_source(conn, owner, account, calendar, occurrence)
    if not source or disposition not in ('ignored', 'source_removed', 'tour_deleted'):
        raise GoogleCalendarStorageError("Invalid suppression")
    if source['disposition'] in ('linked', 'tour_deleted'):
        if disposition != 'tour_deleted':
            raise GoogleCalendarStorageError("Linked source cannot be reset")
    elif disposition == 'tour_deleted':
        raise GoogleCalendarStorageError("Source has no tour link")
    conn.execute(
        "UPDATE google_calendar_sources SET disposition=? WHERE user_id=? AND account_key=? "
        "AND calendar_key=? AND occurrence_key=?", (disposition, owner, account, calendar, occurrence),
    )
    conn.execute("DELETE FROM google_calendar_source_reviews WHERE user_id=? AND account_key=? "
                 "AND calendar_key=? AND occurrence_key=?", (owner, account, calendar, occurrence))
    _delete_candidate(conn, owner, account, calendar, occurrence)


def link_tour_group(conn, owner, account, generation, calendar, occurrence, group_id, fingerprint):
    """Storage link only: caller creates the personal tour in its future transaction.

    Legacy ungrouped rows are deliberately unsupported. No tour creation or deletion.
    """
    _active(conn, owner, account, generation)
    _text(group_id)
    _text(fingerprint)
    source = get_source(conn, owner, account, calendar, occurrence)
    if source and source['disposition'] == 'linked':
        if (source['tour_group_id'], source['confirmation_fingerprint']) == (group_id, fingerprint):
            return
    if not source or source['disposition'] != 'candidate':
        raise GoogleCalendarStorageError("Source cannot be linked")
    rows = conn.execute(
        "SELECT entry_type,source FROM tours WHERE user_id=? AND tour_group_id=?",
        (owner, group_id),
    ).fetchall()
    if not rows or any(r['entry_type'] != 'tour' or r['source'] == 'guide_operator' for r in rows):
        raise GoogleCalendarStorageError("Personal owner group required")
    candidate = get_candidate(conn, owner, account, calendar, occurrence)
    if candidate:
        record_source_review(conn, owner, account, generation, calendar, occurrence,
                             json.loads(candidate['source_snapshot']), accept_baseline=True)
    conn.execute(
        "UPDATE google_calendar_sources SET disposition='linked',tour_group_id=?,"
        "confirmation_fingerprint=?,confirmation_revision=source_revision "
        "WHERE user_id=? AND account_key=? AND calendar_key=? "
        "AND occurrence_key=?", (group_id, fingerprint, owner, account, calendar, occurrence),
    )
    _delete_candidate(conn, owner, account, calendar, occurrence)


def _delete_candidate(conn, owner, account, calendar, occurrence):
    conn.execute("DELETE FROM google_calendar_candidates WHERE user_id=? AND account_key=? "
                 "AND calendar_key=? AND occurrence_key=?", (owner, account, calendar, occurrence))


def _purge_content(conn, owner, account):
    for table in ('google_calendar_credentials', 'google_calendar_candidates', 'google_calendar_source_reviews'):
        conn.execute(f"DELETE FROM {table} WHERE user_id=? AND account_key=?", (owner, account))
    conn.execute("UPDATE google_calendar_calendars SET checkpoint=NULL,selected=0 "
                 "WHERE user_id=? AND account_key=?", (owner, account))


def disconnect(conn, owner, account, generation):
    _active(conn, owner, account, generation)
    _invalidate_owner_oauth(conn, owner)
    _purge_content(conn, owner, account)
    next_generation = _next_generation(conn)
    conn.execute("UPDATE google_calendar_connections SET status='disconnected',"
                 "generation=?,updated_at=CURRENT_TIMESTAMP "
                 "WHERE user_id=? AND account_key=?", (next_generation, owner, account))
    return next_generation


def delete_integration_data(conn, owner, account, generation):
    """Erase one exact account namespace and the owner's pre-account OAuth work."""
    _write(conn)
    if (type(owner) is not int or not 0 < owner <= 2**63 - 1
            or type(generation) is not int or generation <= 0
            or not isinstance(account, str) or not account.strip()):
        raise GoogleCalendarStorageError("Stale or inaccessible connection")
    try:
        account_scope = _apply_account_scope(owner, account)
    except UnicodeError:
        raise GoogleCalendarStorageError("Stale or inaccessible connection") from None
    state = get_connection_state(conn, owner, account)
    if not state or state['generation'] != generation:
        raise GoogleCalendarStorageError("Stale or inaccessible connection")
    # Legacy commands have no account column. Attribute only where all retained
    # links for the owner's recorded tour group agree, before deleting those links.
    conn.execute(f"""
        DELETE FROM google_calendar_apply_commands
        WHERE user_id=? AND CASE WHEN json_valid(result_json) THEN (
            json_extract(result_json, '$._accountScope')=?
            OR (json_type(result_json, '$._accountScope') IS NULL
                AND json_extract(result_json, '$.groupId') IN ({_LEGACY_APPLY_GROUPS}))
        ) END
    """, (owner, account_scope, owner, account, account))
    # Attempts have no verified account yet. Removing this owner's epoch rows
    # cascades pending, consumed and invalidated attempts in every environment.
    conn.execute("DELETE FROM google_calendar_oauth_epochs WHERE user_id=?", (owner,))
    conn.execute("DELETE FROM google_calendar_connections WHERE user_id=? AND account_key=?",
                 (owner, account))
    # The global grant coordinator and monotonic allocators stay intact.


# GC3b1: no account identity is stored on pre-account authorization attempts.
# These helpers have caller-owned transactions, exactly like the GC2 primitives.
def _invalidate_owner_oauth(conn, owner):
    """Conservative lifecycle fence across all of this owner's accounts/environments."""
    _write(conn)
    if conn.execute("SELECT 1 FROM google_calendar_oauth_epochs WHERE user_id=?",
                    (owner,)).fetchone():
        epoch = _next_generation(conn)
        conn.execute("UPDATE google_calendar_oauth_epochs SET epoch=? WHERE user_id=?", (epoch, owner))
        conn.execute("UPDATE google_calendar_oauth_attempts SET status='invalidated',"
                     "verifier_ciphertext=NULL,key_version=NULL,consumed_at=NULL "
                     "WHERE user_id=? AND status IN ('pending','consumed')", (owner,))


def begin_oauth_epoch(conn, owner, environment):
    """A new attempt supersedes all older attempts for the owner/environment."""
    _write(conn)
    epoch = _next_generation(conn)
    conn.execute("INSERT INTO google_calendar_oauth_epochs VALUES (?,?,?) "
                 "ON CONFLICT(user_id,environment) DO UPDATE SET epoch=excluded.epoch",
                 (owner, environment, epoch))
    conn.execute("UPDATE google_calendar_oauth_attempts SET status='invalidated',"
                 "verifier_ciphertext=NULL,key_version=NULL,consumed_at=NULL "
                 "WHERE user_id=? AND environment=? AND status IN ('pending','consumed')",
                 (owner, environment))
    return epoch


def insert_oauth_attempt(conn, owner, environment, *, state_digest, session_binding, epoch,
                         redirect_uri, client_binding, created_at, expires_at,
                         verifier_ciphertext, key_version):
    _write(conn)
    current = conn.execute("SELECT epoch FROM google_calendar_oauth_epochs "
                           "WHERE user_id=? AND environment=?", (owner, environment)).fetchone()
    if not current or current['epoch'] != epoch:
        raise GoogleCalendarStorageError("Stale OAuth attempt")
    conn.execute("INSERT INTO google_calendar_oauth_attempts "
                 "(state_digest,user_id,environment,session_binding,guard_epoch,redirect_uri,"
                 "client_binding,created_at,expires_at,status,verifier_ciphertext,key_version) "
                 "VALUES (?,?,?,?,?,?,?,?,?,'pending',?,?)",
                 (state_digest, owner, environment, session_binding, epoch, redirect_uri,
                  client_binding, created_at, expires_at, verifier_ciphertext, key_version))


def consume_oauth_attempt(conn, environment, state_digest, redirect_uri, client_binding, now):
    """Capability lookup: callback has state, not a trusted owner/session parameter.

    The service calls this inside BEGIN IMMEDIATE and releases material after commit.
    Returned row is the pre-consume snapshot; persisted verifier is erased immediately.
    """
    _write(conn)
    row = conn.execute("SELECT a.* FROM google_calendar_oauth_attempts a "
        "JOIN google_calendar_oauth_epochs e ON e.user_id=a.user_id AND e.environment=a.environment "
        "WHERE a.state_digest=? AND a.environment=? AND a.redirect_uri=? AND a.client_binding=? "
        "AND a.status='pending' AND a.guard_epoch=e.epoch AND a.created_at<=? AND a.expires_at>?",
        (state_digest, environment, redirect_uri, client_binding, now, now)).fetchone()
    if row is None:
        return None
    changed = conn.execute("UPDATE google_calendar_oauth_attempts SET status='consumed',"
        "consumed_at=?,verifier_ciphertext=NULL,key_version=NULL "
        "WHERE state_digest=? AND environment=? AND status='pending'",
        (now, state_digest, environment)).rowcount
    return dict(row) if changed == 1 else None


def oauth_attempt_is_current(conn, owner, environment, *, state_digest, session_binding,
                             epoch, redirect_uri, client_binding, now):
    """Must be called in the same write transaction as future connection finalization."""
    _write(conn)
    return conn.execute("SELECT 1 FROM google_calendar_oauth_attempts a "
        "JOIN google_calendar_oauth_epochs e ON e.user_id=a.user_id AND e.environment=a.environment "
        "WHERE a.user_id=? AND a.environment=? AND a.state_digest=? AND a.session_binding=? "
        "AND a.guard_epoch=? AND a.guard_epoch=e.epoch AND a.status='consumed' "
        "AND a.redirect_uri=? AND a.client_binding=? AND a.created_at<=? AND a.expires_at>?",
        (owner, environment, state_digest, session_binding, epoch, redirect_uri,
         client_binding, now, now)).fetchone() is not None


def invalidate_oauth_session(conn, owner, environment, session_binding):
    _write(conn)
    return conn.execute("UPDATE google_calendar_oauth_attempts SET status='invalidated',"
        "verifier_ciphertext=NULL,key_version=NULL,consumed_at=NULL "
        "WHERE user_id=? AND environment=? AND session_binding=? AND status IN ('pending','consumed')",
        (owner, environment, session_binding)).rowcount


def cleanup_oauth_attempts(conn, owner, environment, now, limit=100):
    _write(conn)
    if type(limit) is not int or not 1 <= limit <= 100:
        raise GoogleCalendarStorageError("Invalid cleanup bound")
    return conn.execute("DELETE FROM google_calendar_oauth_attempts WHERE state_digest IN "
        "(SELECT state_digest FROM google_calendar_oauth_attempts WHERE user_id=? AND environment=? "
        "AND expires_at<=? ORDER BY expires_at,state_digest LIMIT ?)",
        (owner, environment, now, limit)).rowcount


class GoogleGrantFenceError(GoogleCalendarStorageError):
    """Generic grant publication denial; never identifies another local owner."""


def google_grant_key(account):
    """Conservative account-wide deployment boundary, independent of client/env/keyring.

    Unkeyed SHA-256 pseudonym, NOT anonymization. No new secret or rotation scheme.
    """
    _text(account)
    if len(account) > 1024:
        raise GoogleCalendarStorageError("Invalid grant binding")
    return hashlib.sha256(json.dumps(['guide-os-google-account-fence-v1', account],
        ensure_ascii=True, separators=(',', ':')).encode('ascii')).digest()


def get_grant_fence(conn, grant_key):
    """Privileged coordinator lookup, not an owner-facing API."""
    if type(grant_key) is not bytes or len(grant_key) != 32:
        raise GoogleCalendarStorageError("Invalid grant binding")
    row = conn.execute("SELECT * FROM google_calendar_grant_fences WHERE grant_key=?",
                       (grant_key,)).fetchone()
    return dict(row) if row else None


def grant_publication_epoch(conn, account, *, attempt_epoch=None, expected_epoch=None):
    row = get_grant_fence(conn, google_grant_key(account))
    epoch = row['epoch'] if row else 0
    if (row and row['phase'] != 'clear') or (attempt_epoch is not None and
            (type(attempt_epoch) is not int or attempt_epoch <= epoch)) or (expected_epoch is not None and
            (type(expected_epoch) is not int or expected_epoch != epoch)):
        raise GoogleGrantFenceError("Google grant publication unavailable")
    return epoch


def credential_publication_epoch(conn, owner, account):
    row = conn.execute("SELECT grant_epoch FROM google_calendar_credential_publications "
                       "WHERE user_id=? AND account_key=?", (owner, account)).fetchone()
    return row['grant_epoch'] if row else 0  # Pre-GC3b2r credentials predate any fence.


def invalidate_oauth_owner(conn, owner):
    _invalidate_owner_oauth(conn, owner)


def begin_grant_revocation(conn, grant_key, operation_id, now):
    _write(conn)
    row = get_grant_fence(conn, grant_key)
    if row and row['phase'] != 'clear':
        return None  # Never transfer dispatch ownership to duplicate disconnect callers.
    if type(operation_id) is not bytes or len(operation_id) != 32:
        raise GoogleCalendarStorageError("Invalid revocation operation")
    epoch = _next_generation(conn)
    conn.execute("INSERT INTO google_calendar_grant_fences VALUES (?,?,'not_dispatched',?,?) "
                 "ON CONFLICT(grant_key) DO UPDATE SET epoch=excluded.epoch,phase=excluded.phase,"
                 "operation_id=excluded.operation_id,updated_at=excluded.updated_at",
                 (grant_key, epoch, operation_id, now))
    return epoch


def dispatch_grant_revocation(conn, grant_key, epoch, operation_id, now):
    _write(conn)
    return conn.execute("UPDATE google_calendar_grant_fences SET phase='in_flight',updated_at=? "
        "WHERE grant_key=? AND epoch=? AND operation_id=? AND phase='not_dispatched'",
        (now, grant_key, epoch, operation_id)).rowcount == 1


def finish_grant_revocation(conn, grant_key, epoch, operation_id, phase, now):
    _write(conn)
    if phase not in ('succeeded', 'rejected', 'ambiguous'):
        raise GoogleCalendarStorageError("Invalid revocation result")
    # A terminal response is evidence, NOT permission to publish: Google effect may lag.
    return conn.execute("UPDATE google_calendar_grant_fences SET phase=?,updated_at=? "
        "WHERE grant_key=? AND epoch=? AND operation_id=? AND phase='in_flight'",
        (phase, now, grant_key, epoch, operation_id)).rowcount == 1


def recover_grant_revocation(conn, grant_key, epoch, operation_id, now):
    """Trusted maintenance only. No force-clear for any potentially dispatched request."""
    _write(conn)
    row = get_grant_fence(conn, grant_key)
    if not row or row['epoch'] != epoch or row['operation_id'] != operation_id:
        raise GoogleGrantFenceError("Revocation recovery unavailable")
    if row['phase'] == 'not_dispatched':
        barrier = _next_generation(conn)
        conn.execute("UPDATE google_calendar_grant_fences SET phase='clear',epoch=?,"
                     "operation_id=NULL,updated_at=? WHERE grant_key=?", (barrier, now, grant_key))
        return 'not_dispatched'
    if row['phase'] == 'in_flight':
        # A crash/lease timeout cannot establish that Google did not receive the request.
        conn.execute("UPDATE google_calendar_grant_fences SET phase='ambiguous',updated_at=? "
                     "WHERE grant_key=?", (now, grant_key))
    return 'recovery_required'


def list_connections(conn, owner):
    return [dict(row) for row in conn.execute(
        "SELECT account_key,status,generation FROM google_calendar_connections WHERE user_id=? ORDER BY account_key",
        (owner,))]


def oauth_session_is_live(conn, owner, binding, now):
    timestamp = datetime.fromtimestamp(now, tz=timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')
    return conn.execute("SELECT 1 FROM miniapp_sessions WHERE user_id=? AND token_hash=? AND expires_at>?",
                        (owner, binding.hex(), timestamp)).fetchone() is not None


def advance_work_generation(conn, owner, account, generation):
    """Invalidate in-flight scans/refreshes, including selection ABA; retain all content.

    The service must verify its credential/publication snapshot in this transaction.
    This is not reconnect: no OAuth invalidation, credential purge or fence mutation.
    """
    _active(conn, owner, account, generation)
    next_generation = _next_generation(conn)
    conn.execute('UPDATE google_calendar_connections SET generation=?,updated_at=CURRENT_TIMESTAMP '
                 'WHERE user_id=? AND account_key=?', (next_generation, owner, account))
    conn.execute('UPDATE google_calendar_candidates SET generation=? WHERE user_id=? AND account_key=?',
                 (next_generation, owner, account))
    return next_generation


def publish_loaded_event(conn, owner, account, generation, calendar, event):
    """One normalized occurrence, in the caller's guarded complete-calendar transaction.

    Never mutate tours. A new snapshot leaves the entire existing draft/rate intact
    for GC6 review. Only explicit cancellation suppresses candidates, never absence.
    """
    _active(conn, owner, account, generation)
    args = dict(series_id=event['series_id'], original_start_type=event['original_type'],
                original_start=event['original_start'])
    if event['cancelled']:
        # Minimal id-only deletion can refer to a stored instance alias or a parent series.
        rows = [dict(r) for r in conn.execute(
            'SELECT * FROM google_calendar_sources WHERE user_id=? AND account_key=? AND calendar_key=? '
            'AND (event_id=? OR series_id=?)', (owner, account, calendar, event['id'], event['id']))]
        if event['series_id']:
            expected, _ = occurrence_identity(event['id'], **args)
            if any(r['event_id'] == event['id'] and r['occurrence_key'] != expected for r in rows):
                raise GoogleCalendarStorageError('Conflicting cancellation alias')
        key = upsert_source(conn, owner, account, generation, calendar, event['id'], event['revision'], **args) \
            if not rows else None
        keys = {r['occurrence_key'] for r in rows}
        if key:
            keys.add(key)
        # A parent cancellation remains a durable barrier for not-yet-seen children.
        if any(r['series_id'] == event['id'] for r in rows):
            keys.add(upsert_source(conn, owner, account, generation, calendar, event['id'], event['revision']))
        for occurrence in keys:
            source = get_source(conn, owner, account, calendar, occurrence)
            conn.execute('UPDATE google_calendar_sources SET source_revision=? WHERE user_id=? AND account_key=? '
                         'AND calendar_key=? AND occurrence_key=?',
                         (event['revision'], owner, account, calendar, occurrence))
            if source['disposition'] == 'candidate':
                suppress_source(conn, owner, account, generation, calendar, occurrence, 'source_removed')
            if source['disposition'] in ('candidate', 'linked', 'source_removed'):
                record_source_review(conn, owner, account, generation, calendar, occurrence, None, removed=True)
        return 'removed'
    key = upsert_source(conn, owner, account, generation, calendar, event['id'], event['revision'], **args)
    source = get_source(conn, owner, account, calendar, key)
    if source['disposition'] != 'candidate':
        if source['disposition'] == 'linked':
            record_source_review(conn, owner, account, generation, calendar, key, event['snapshot'])
        return 'suppressed'
    if event['series_id']:
        parent_key, _ = occurrence_identity(event['series_id'])
        parent = get_source(conn, owner, account, calendar, parent_key)
        if parent and parent['disposition'] == 'source_removed':
            suppress_source(conn, owner, account, generation, calendar, key, 'source_removed')
            return 'suppressed'
    previous = get_candidate(conn, owner, account, calendar, key)
    draft = json.loads(previous['draft_content']) if previous else event['draft']
    snapshot = dict(event['snapshot'])
    old_snapshot = json.loads(previous['source_snapshot']) if previous else {}
    snapshot['draftSourceRevision'] = old_snapshot.get('draftSourceRevision', previous['source_revision'] if previous else event['revision'])
    if 'intervalReviewedRevision' in old_snapshot:
        snapshot['intervalReviewedRevision'] = old_snapshot['intervalReviewedRevision']
    baseline_revision = snapshot['draftSourceRevision']
    baseline_snapshot = (old_snapshot if previous and baseline_revision == previous['source_revision']
                         else event['snapshot'] if baseline_revision == event['revision'] else None)
    record_source_review(conn, owner, account, generation, calendar, key, event['snapshot'],
                         baseline_revision=baseline_revision, baseline_snapshot=baseline_snapshot)
    store_candidate(conn, owner, account, generation, calendar, key, event['revision'],
                    source_snapshot=snapshot, draft_content=draft,
                    daily_rate=previous['daily_rate'] if previous else None,
                    rate_explicit=bool(previous['rate_explicit']) if previous else False)
    return 'candidates'


def read_import_candidates(conn, owner, account, *, candidate_id=None, after=0, limit=51):
    """Internal source+draft join. Public DTO filtering belongs to the service.

    Source rowid survives draft cancellation, while generation protects lifecycle ABA.
    No lookup by a bare rowid or client-supplied owner is exposed.
    """
    sql = ('SELECT s.rowid AS candidate_id,s.calendar_key,s.occurrence_key,s.disposition,s.source_revision,'
           'c.generation AS draft_generation,c.source_snapshot,c.draft_content,c.daily_rate,c.rate_explicit '
           'FROM google_calendar_sources s LEFT JOIN google_calendar_candidates c '
           'ON c.user_id=s.user_id AND c.account_key=s.account_key AND c.calendar_key=s.calendar_key '
           'AND c.occurrence_key=s.occurrence_key WHERE s.user_id=? AND s.account_key=? '
           "AND (s.disposition='source_removed' OR (s.disposition='candidate' AND c.occurrence_key IS NOT NULL)) ")
    if candidate_id is not None:
        return conn.execute(sql + 'AND s.rowid=?', (owner, account, candidate_id)).fetchone()
    return conn.execute(sql + 'AND s.rowid>? ORDER BY s.rowid LIMIT ?', (owner, account, after, limit)).fetchall()


def mark_tour_groups_deleted(conn, owner, groups):
    """Called by both personal-tour deletion paths in the same write transaction.

    Retain confirmation evidence, independent of connection readiness/generation.
    """
    _write(conn)
    for group in groups:
        conn.execute("DELETE FROM google_calendar_source_reviews WHERE user_id=? AND "
                     "(account_key,calendar_key,occurrence_key) IN "
                     "(SELECT account_key,calendar_key,occurrence_key FROM google_calendar_sources "
                     "WHERE user_id=? AND tour_group_id=?)", (owner, owner, group))
        conn.execute("UPDATE google_calendar_sources SET disposition='tour_deleted' "
                     "WHERE user_id=? AND tour_group_id=? AND disposition='linked'", (owner, group))


def confirmation_source(conn, owner, account, candidate_id):
    return conn.execute('SELECT rowid AS candidate_id,* FROM google_calendar_sources '
                        'WHERE user_id=? AND account_key=? AND rowid=?', (owner, account, candidate_id)).fetchone()


def confirmation_replay(conn, owner, request_id):
    """Owner-wide key binding; only bounded, content-free receipts are retained."""
    import json
    for row in conn.execute("SELECT confirmation_fingerprint FROM google_calendar_sources "
                            "WHERE user_id=? AND disposition IN ('linked','tour_deleted')", (owner,)):
        try:
            evidence = json.loads(row[0])
        except (ValueError, TypeError):
            continue  # Pre-GC7 storage-only link, never treated as an HTTP receipt.
        if isinstance(evidence, dict) and evidence.get('schema') == 'gc7-v1' and evidence.get('requestId') == request_id:
            return evidence
    return None


# Explicit allowlist for a future user-reviewed apply. No finance, payment, status,
# company/source/owner/group identity or Guide Operator metadata is source-writable.
SOURCE_CHANGE_APPLY_FIELDS = ('title', 'city', 'notes', 'startDate', 'endDate', 'startTime', 'endTime')
SOURCE_REVIEW_FIELDS = SOURCE_CHANGE_APPLY_FIELDS + ('allDay', 'timezone', 'requiresManualCorrection')


def source_review_snapshot(snapshot):
    """Only normalized review fields and exact original temporal boundaries survive."""
    if not isinstance(snapshot, dict) or not isinstance(snapshot.get('normalized'), dict):
        return None
    normalized = snapshot['normalized']
    result = {}
    for key in SOURCE_REVIEW_FIELDS:
        value = normalized.get(key)
        if value is not None and not isinstance(value, (str, bool)):
            raise GoogleCalendarStorageError('Invalid review snapshot')
        result[key] = value
    result['sourceInterval'] = {field: {key: value for key, value in snapshot.get(field, {}).items()
                                      if key in ('date', 'dateTime', 'timeZone') and isinstance(value, str)}
                                for field in ('start', 'end')}
    return result


def record_source_review(conn, owner, account, generation, calendar, occurrence, snapshot, *,
                         baseline_revision=None, baseline_snapshot=None, accept_baseline=False, removed=False):
    """Content is separate from durable identity/receipt; never inferred from a tour.

    The caller has already normalized the provider response outside the write lock.
    Existing baselines remain immutable on refresh; only explicit candidate review or
    confirmation can accept the current source. Future linked-tour apply is GC9b.
    """
    _active(conn, owner, account, generation)
    source = get_source(conn, owner, account, calendar, occurrence)
    if not source or source['disposition'] not in ('candidate', 'linked', 'source_removed'):
        raise GoogleCalendarStorageError('Suppressed source')
    args = (owner, account, calendar, occurrence)
    previous = conn.execute('SELECT * FROM google_calendar_source_reviews WHERE user_id=? AND account_key=? '
                            'AND calendar_key=? AND occurrence_key=?', args).fetchone()
    current = None if removed else source_review_snapshot(snapshot)
    if accept_baseline:
        if source['disposition'] != 'candidate' or removed:
            raise GoogleCalendarStorageError('Baseline acceptance requires candidate review')
        baseline_revision, baseline = source['source_revision'], current
    elif previous:
        baseline_revision = previous['baseline_revision']
        baseline = json.loads(previous['baseline_snapshot']) if previous['baseline_snapshot'] else None
    else:
        baseline = source_review_snapshot(baseline_snapshot)
        if source['disposition'] == 'linked':
            baseline_revision, baseline = source['confirmation_revision'], None
    if removed and source['disposition'] != 'linked':
        baseline = None  # Cancelled unconfirmed content is private draft content, not a retained receipt.
    encode = lambda value: json.dumps(value, sort_keys=True, separators=(',', ':'), allow_nan=False) if value is not None else None
    conn.execute('INSERT INTO google_calendar_source_reviews VALUES (?,?,?,?,?,?,?,?,?) '
                 'ON CONFLICT(user_id,account_key,calendar_key,occurrence_key) DO UPDATE SET '
                 'baseline_revision=excluded.baseline_revision,baseline_snapshot=excluded.baseline_snapshot,'
                 'current_revision=excluded.current_revision,current_snapshot=excluded.current_snapshot,'
                 'source_removed=excluded.source_removed',
                 (*args, baseline_revision, encode(baseline), source['source_revision'], encode(current), int(removed)))


def read_source_review(conn, owner, account, candidate_id):
    return conn.execute('SELECT s.rowid AS candidate_id,s.disposition,s.source_revision,s.confirmation_revision,'
                        's.tour_group_id,c.source_revision AS draft_source_revision,c.source_snapshot,c.draft_content,c.daily_rate,c.rate_explicit,'
                        'r.baseline_revision,r.baseline_snapshot,r.current_revision,r.current_snapshot,r.source_removed '
                        'FROM google_calendar_sources s LEFT JOIN google_calendar_source_reviews r '
                        'USING(user_id,account_key,calendar_key,occurrence_key) '
                        'LEFT JOIN google_calendar_candidates c USING(user_id,account_key,calendar_key,occurrence_key) '
                        'WHERE s.user_id=? AND s.account_key=? AND s.rowid=? '
                        "AND s.disposition IN ('candidate','linked','source_removed')", (owner, account, candidate_id)).fetchone()


def read_review_tours(conn, owner, group_id):
    """Local owner-scoped tour values, never used as a provider baseline."""
    return [dict(r) for r in conn.execute(
        'SELECT id,title,company,city,note,start_date,end_date,start_time,end_time,status,payment_status,'
        'income,entry_type,source,tour_group_id FROM tours WHERE user_id=? AND tour_group_id=? '
        'ORDER BY start_date,end_date,id', (owner, group_id))]


_LEGACY_APPLY_GROUPS = """
    SELECT tour_group_id FROM google_calendar_sources
    WHERE user_id=? AND tour_group_id IS NOT NULL
    GROUP BY tour_group_id
    HAVING MIN(account_key)=? AND MAX(account_key)=?
"""


def _apply_account_scope(owner, account):
    namespace = f'guide-os:google-apply-account:v1\0{owner}\0'.encode()
    return hashlib.sha256(namespace + account.encode()).hexdigest()


def source_apply_receipt(conn, owner, account, key):
    _write(conn)
    row = conn.execute('SELECT input_hash,result_json FROM google_calendar_apply_commands '
                       'WHERE user_id=? AND command_key=?', (owner, key)).fetchone()
    if row is None:
        return None
    result = json.loads(row['result_json'])
    if '_accountScope' in result:
        matches = result.pop('_accountScope') == _apply_account_scope(owner, account)
    else:
        matches = conn.execute(
            f'SELECT 1 FROM ({_LEGACY_APPLY_GROUPS}) WHERE tour_group_id=?',
            (owner, account, account, result.get('groupId')),
        ).fetchone() is not None
    return {'input_hash': row['input_hash'], 'result': result, 'account_matches': matches}


def finish_source_apply(conn, owner, account, identifier, baseline, revision, key, fingerprint, result):
    _write(conn)
    source = confirmation_source(conn, owner, account, identifier)
    if not source or source['disposition'] != 'linked':
        raise GoogleCalendarStorageError('Source unavailable')
    conn.execute('UPDATE google_calendar_source_reviews SET baseline_snapshot=?,baseline_revision=? '
                 'WHERE user_id=? AND account_key=? AND calendar_key=? AND occurrence_key=?',
                 (json.dumps(baseline,sort_keys=True), revision, owner, account, source['calendar_key'], source['occurrence_key']))
    stored_result = dict(result, _accountScope=_apply_account_scope(owner, account))
    conn.execute('INSERT INTO google_calendar_apply_commands VALUES (?,?,?,?)',
                 (owner, key, fingerprint, json.dumps(stored_result, sort_keys=True)))


def read_linked_source_page(conn, owner, account, after, limit):
    """Keyset page (limit+1 lookahead), one source row per logical link, no tour join fanout."""
    return conn.execute(
        "SELECT s.rowid AS selector,s.source_revision,s.confirmation_revision,"
        "r.baseline_revision,r.baseline_snapshot,r.current_revision,r.current_snapshot,r.source_removed,"
        "(SELECT COALESCE(NULLIF(TRIM(t.title),''),NULLIF(TRIM(t.company),''),'Тур') FROM tours t "
        " WHERE t.user_id=s.user_id AND t.tour_group_id=s.tour_group_id "
        " ORDER BY t.start_date,t.end_date,t.id LIMIT 1) AS tour_title "
        "FROM google_calendar_sources s LEFT JOIN google_calendar_source_reviews r "
        "USING(user_id,account_key,calendar_key,occurrence_key) "
        "WHERE s.user_id=? AND s.account_key=? AND s.disposition='linked' AND s.rowid>? "
        "AND EXISTS (SELECT 1 FROM tours t WHERE t.user_id=s.user_id AND t.tour_group_id=s.tour_group_id) "
        "AND NOT EXISTS (SELECT 1 FROM tours t WHERE t.user_id=s.user_id AND t.tour_group_id=s.tour_group_id "
        "AND (t.entry_type!='tour' OR COALESCE(t.source,'')='guide_operator')) "
        "ORDER BY s.rowid LIMIT ?", (owner,account,after,limit+1)).fetchall()


def _sync_digest(value):
    return hashlib.sha256(json.dumps(value, ensure_ascii=True, separators=(',', ':')).encode()).digest()


def sync_credential_tag(ciphertext, key_version):
    """Bind a claim to the credential snapshot that the caller checked for readiness."""
    if type(ciphertext) is not bytes or not ciphertext:
        raise GoogleCalendarStorageError("Invalid synchronization credentials")
    return _sync_digest([hashlib.sha256(ciphertext).hexdigest(), _text(key_version)])


def _sync_token(value, limit=4096):
    if (not isinstance(value, str) or not 1 <= len(value) <= limit
            or any(not 33 <= ord(char) <= 126 for char in value)):
        raise GoogleCalendarStorageError("Invalid synchronization context")
    return value


def _sync_now(now):
    if type(now) is not int or not 0 <= now <= 2**63 - 1 - _SYNC_LEASE_LIMIT:
        raise GoogleCalendarStorageError("Invalid synchronization clock")


def _sync_ready(conn, scope, generation, grant_epoch, credential_tag):
    owner, account, calendar = scope
    if type(owner) is not int or not 0 < owner <= 2**63 - 1 or type(grant_epoch) is not int:
        raise GoogleCalendarStorageError("Invalid synchronization scope")
    _text(account)
    _text(calendar)
    _active(conn, owner, account, generation)
    grant_publication_epoch(conn, account, expected_epoch=grant_epoch)
    credentials = get_credentials(conn, owner, account)
    if (not credentials or credential_publication_epoch(conn, owner, account) != grant_epoch
            or sync_credential_tag(credentials['ciphertext'], credentials['key_version']) != credential_tag):
        raise GoogleCalendarStorageError("Stale synchronization credentials")
    row = conn.execute(
        "SELECT selected, timezone FROM google_calendar_calendars "
        "WHERE user_id=? AND account_key=? AND calendar_key=?", scope,
    ).fetchone()
    if not row or not row['selected']:
        raise GoogleCalendarStorageError("Calendar is not selected")
    return row['timezone']


def _sync_context(query_version, window_start, window_end, calendar_timezone):
    _sync_token(query_version, 128)
    if (not isinstance(window_start, datetime) or not isinstance(window_end, datetime)
            or window_start.utcoffset() is None or window_end.utcoffset() is None
            or window_start >= window_end):
        raise GoogleCalendarStorageError("Invalid synchronization window")
    start, end = window_start.isoformat(), window_end.isoformat()
    return start, end, _sync_digest([query_version, calendar_timezone, start, end])


def _sync_progress(conn, scope):
    return conn.execute(
        "SELECT * FROM google_calendar_sync_progress WHERE user_id=? AND account_key=? AND calendar_key=?", scope,
    ).fetchone()


def _sync_checkpoint(conn, scope):
    return conn.execute(
        "SELECT * FROM google_calendar_sync_checkpoints WHERE user_id=? AND account_key=? AND calendar_key=?", scope,
    ).fetchone()


def check_sync_available(conn, scope, generation, grant_epoch, credential_tag, now):
    """Reject a competing live claim, including a manual GC5 scan."""
    _sync_now(now)
    calendar_timezone = _sync_ready(conn, scope, generation, grant_epoch, credential_tag)
    progress = _sync_progress(conn, scope)
    current = progress and (progress['generation'], progress['grant_epoch'], progress['credential_tag']) == (
        generation, grant_epoch, credential_tag)
    if current and not progress['complete'] and now < progress['lease_until']:
        raise GoogleCalendarSyncBusy("Synchronization already claimed")
    return calendar_timezone, progress if current else None


def _sync_claim(scope, row):
    return GoogleCalendarSyncClaim(
        scope, row['generation'], row['grant_epoch'], row['credential_tag'], row['query_version'],
        row['window_start'], row['window_end'], row['query_fingerprint'], row['claim_epoch'],
        row['lease_until'], row['mode'], row['position'], row['next_page_token'], row['base_sync_token'],
    )


def claim_sync(conn, owner, account, calendar, generation, *, grant_epoch, credential_tag,
               query_version, window_start, window_end, now, lease_seconds=60, restart=False):
    """Claim in a short write transaction; do provider work only after that transaction ends.

    The caller checks feature enablement and decrypted credential readiness. A deliberate
    restart discards only pending traversal metadata, after lease expiry or completion.
    """
    _write(conn)
    _sync_now(now)
    if type(lease_seconds) is not int or not 1 <= lease_seconds <= _SYNC_LEASE_LIMIT or type(restart) is not bool:
        raise GoogleCalendarStorageError("Invalid synchronization lease")
    scope = (owner, account, calendar)
    zone, progress = check_sync_available(conn, scope, generation, grant_epoch, credential_tag, now)
    start, end, fingerprint = _sync_context(query_version, window_start, window_end, zone)

    epoch = _next_generation(conn)
    if progress and not progress['complete'] and progress['query_fingerprint'] == fingerprint and not restart:
        conn.execute(
            "UPDATE google_calendar_sync_progress SET claim_epoch=?, lease_until=? "
            "WHERE user_id=? AND account_key=? AND calendar_key=?",
            (epoch, now + lease_seconds, *scope),
        )
    else:
        checkpoint = _sync_checkpoint(conn, scope)
        eligible = checkpoint and (checkpoint['generation'], checkpoint['grant_epoch']) == (generation, grant_epoch)
        mode, base_token = 'initial', None
        if eligible and checkpoint['needs_rescan']:
            mode = 'recovery'
        elif eligible and checkpoint['query_fingerprint'] == fingerprint:
            mode, base_token = 'incremental', checkpoint['sync_token']
        conn.execute(
            "DELETE FROM google_calendar_sync_progress WHERE user_id=? AND account_key=? AND calendar_key=?", scope,
        )
        conn.execute(
            "INSERT INTO google_calendar_sync_progress (user_id, account_key, calendar_key, generation, grant_epoch, "
            "credential_tag, query_version, window_start, window_end, query_fingerprint, claim_epoch, lease_until, "
            "mode, position, base_sync_token, next_page_token, seen_pages, last_transition, complete) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,0,?,NULL,'[]',NULL,0)",
            (*scope, generation, grant_epoch, credential_tag, query_version, start, end, fingerprint,
             epoch, now + lease_seconds, mode, base_token),
        )
    return _sync_claim(scope, _sync_progress(conn, scope))


def _checked_sync_claim(conn, claim, now):
    _write(conn)
    _sync_now(now)
    _sync_ready(conn, claim.scope, claim.generation, claim.grant_epoch, claim.credential_tag)
    progress = _sync_progress(conn, claim.scope)
    if (not progress or progress['claim_epoch'] != claim.claim_epoch or now >= progress['lease_until']):
        raise GoogleCalendarStorageError("Stale synchronization claim")
    actual = _sync_claim(claim.scope, progress)
    if replace(actual, position=claim.position, page_token=claim.page_token) != claim:
        raise GoogleCalendarStorageError("Stale synchronization context")
    return progress


def publish_sync_page(conn, claim, *, now, page_digest, apply_page, next_page_token=None, next_sync_token=None):
    """Apply one exact page and its progress under the caller's write transaction.

    The caller supplies a SHA-256 digest of the page contents and a SQL-only callback
    on this connection. Let exceptions escape the transaction to roll back both effects
    and progress. Returns (advanced/completed/replayed, continuation claim or None).
    """
    progress = _checked_sync_claim(conn, claim, now)
    if (type(page_digest) is not bytes or len(page_digest) != 32 or not callable(apply_page)
            or (next_page_token is None) == (next_sync_token is None)):
        raise GoogleCalendarStorageError("Invalid synchronization page")
    terminal = next_sync_token is not None
    _sync_token(next_sync_token if terminal else next_page_token)
    transition = _sync_digest([claim.position, claim.page_token, next_page_token, next_sync_token, page_digest.hex()])
    if claim.position + 1 == progress['position'] and transition == progress['last_transition']:
        return 'replayed', None if progress['complete'] else _sync_claim(claim.scope, progress)
    if (progress['complete'] or claim.position != progress['position']
            or claim.page_token != progress['next_page_token']):
        raise GoogleCalendarStorageError("Stale synchronization page")
    seen_pages = json.loads(progress['seen_pages'])
    if not terminal:
        cursor_digest = _sync_digest(next_page_token).hex()
        if cursor_digest in seen_pages or claim.position + 1 >= _SYNC_PAGE_LIMIT:
            raise GoogleCalendarStorageError("Synchronization page limit or repeated cursor")
        seen_pages.append(cursor_digest)

    apply_page(conn)
    after_effects = _checked_sync_claim(conn, claim, now)
    if (after_effects['position'] != claim.position or after_effects['complete']
            or after_effects['next_page_token'] != claim.page_token):
        raise GoogleCalendarStorageError("Stale synchronization page")
    conn.execute(
        "UPDATE google_calendar_sync_progress SET position=position+1, next_page_token=?, seen_pages=?, "
        "last_transition=?, complete=? WHERE user_id=? AND account_key=? AND calendar_key=?",
        (next_page_token, json.dumps(seen_pages), transition, int(terminal), *claim.scope),
    )
    if not terminal:
        return 'advanced', _sync_claim(claim.scope, _sync_progress(conn, claim.scope))
    conn.execute(
        "INSERT INTO google_calendar_sync_checkpoints VALUES (?,?,?,?,?,?,?,0) "
        "ON CONFLICT(user_id,account_key,calendar_key) DO UPDATE SET generation=excluded.generation, "
        "grant_epoch=excluded.grant_epoch, query_fingerprint=excluded.query_fingerprint, "
        "sync_token=excluded.sync_token, needs_rescan=0",
        (*claim.scope, claim.generation, claim.grant_epoch, claim.query_fingerprint, next_sync_token),
    )
    record_sync_success(conn, claim.scope, now=now)
    return 'completed', None


def require_sync_rescan(conn, claim, *, now):
    """Handle incremental 410. Keep the checkpoint for evidence, but do not reuse it."""
    progress = _checked_sync_claim(conn, claim, now)
    if (claim.mode != 'incremental' or progress['complete'] or claim.position != progress['position']
            or claim.page_token != progress['next_page_token']):
        raise GoogleCalendarStorageError("Stale synchronization page")
    marked = conn.execute(
        "UPDATE google_calendar_sync_checkpoints SET needs_rescan=1 "
        "WHERE user_id=? AND account_key=? AND calendar_key=? AND generation=? "
        "AND grant_epoch=? AND query_fingerprint=? AND sync_token=? AND needs_rescan=0",
        (*claim.scope, claim.generation, claim.grant_epoch, claim.query_fingerprint, claim.sync_token),
    ).rowcount
    if marked != 1:
        raise GoogleCalendarStorageError("Stale synchronization checkpoint")
    _delete_pending_events(conn, claim.scope)
    conn.execute(
        "UPDATE google_calendar_sync_progress SET claim_epoch=?, mode='recovery', position=0, "
        "base_sync_token=NULL, next_page_token=NULL, seen_pages='[]', last_transition=NULL "
        "WHERE user_id=? AND account_key=? AND calendar_key=?",
        (_next_generation(conn), *claim.scope),
    )
    return _sync_claim(claim.scope, _sync_progress(conn, claim.scope))


def begin_manual_sync(conn, owner, account, generation, calendars, *, grant_epoch, credential_tag,
                      window_start, window_end, now):
    """Reserve all selected calendars before GC5 advances its public generation."""
    for calendar in calendars:
        check_sync_available(conn, (owner, account, calendar), generation, grant_epoch, credential_tag, now)
    next_generation = advance_work_generation(conn, owner, account, generation)
    # GC5 still scans without tokens. Its generation bump fences stale reads,
    # while compatible completed sync checkpoints keep their original query.
    conn.execute(
        "UPDATE google_calendar_sync_checkpoints SET generation=? "
        "WHERE user_id=? AND account_key=? AND generation=? AND grant_epoch=?",
        (next_generation, owner, account, generation, grant_epoch),
    )
    claims = [claim_sync(
        conn, owner, account, calendar, next_generation, grant_epoch=grant_epoch, credential_tag=credential_tag,
        query_version='gc5-manual-v1', window_start=window_start, window_end=window_end, now=now, lease_seconds=300,
    ) for calendar in calendars]
    return next_generation, claims


def validate_sync_position(conn, claim, *, now):
    progress = _checked_sync_claim(conn, claim, now)
    if (progress['complete'] or progress['position'] != claim.position
            or progress['next_page_token'] != claim.page_token):
        raise GoogleCalendarStorageError("Stale synchronization page")


def release_sync_claim(conn, claim, *, now, manual=False):
    """Release only the still-current position; a superseded holder is a no-op."""
    try:
        validate_sync_position(conn, claim, now=now)
    except GoogleCalendarStorageError:
        return False
    if manual:
        if claim.query_version != 'gc5-manual-v1':
            raise GoogleCalendarStorageError("Invalid manual synchronization claim")
        conn.execute(
            "DELETE FROM google_calendar_sync_progress WHERE user_id=? AND account_key=? AND calendar_key=?", claim.scope,
        )
    else:
        conn.execute(
            "UPDATE google_calendar_sync_progress SET lease_until=? "
            "WHERE user_id=? AND account_key=? AND calendar_key=?", (max(now, 1), *claim.scope),
        )
    return True


def _delete_pending_events(conn, scope):
    conn.execute(
        "DELETE FROM google_calendar_pending_events WHERE user_id=? AND account_key=? AND calendar_key=?", scope,
    )


def stage_sync_events(conn, claim, events, *, final, max_events):
    """SQL-only callback for publish_sync_page; preserve GC5's cross-page ordering."""
    _write(conn)
    for key, event in events:
        payload = json.dumps(event, sort_keys=True, separators=(',', ':'), allow_nan=False)
        order = 2 * event['cancelled'] + (event['series_id'] is None)
        inserted = conn.execute(
            "INSERT INTO google_calendar_pending_events VALUES (?,?,?,?,?,?) "
            "ON CONFLICT(user_id,account_key,calendar_key,occurrence_key) DO NOTHING",
            (*claim.scope, key, order, payload),
        )
        if not inserted.rowcount and conn.execute(
            "SELECT event_json FROM google_calendar_pending_events "
            "WHERE user_id=? AND account_key=? AND calendar_key=? AND occurrence_key=?", (*claim.scope, key),
        ).fetchone()['event_json'] != payload:
            raise GoogleCalendarStorageError("Conflicting synchronization occurrence")
    where = "WHERE user_id=? AND account_key=? AND calendar_key=?"
    if conn.execute(f"SELECT COUNT(*) FROM google_calendar_pending_events {where}", claim.scope).fetchone()[0] > max_events:
        raise GoogleCalendarStorageError("Synchronization event limit exceeded")
    if not final:
        return
    owner, account, calendar = claim.scope
    for row in conn.execute(f"SELECT occurrence_key,event_json FROM google_calendar_pending_events {where} "
                            "ORDER BY processing_order,rowid", claim.scope):
        event = json.loads(row['event_json'])
        if event.get('outside_window') and not get_source(conn, owner, account, calendar, row['occurrence_key']):
            continue
        publish_loaded_event(conn, owner, account, claim.generation, calendar, event)
    _delete_pending_events(conn, claim.scope)


_SYNC_TASK_SELECT = """
    SELECT s.id, s.user_id, s.account_key, s.calendar_key, a.generation, s.revision, s.failures
    FROM google_calendar_schedule s
    JOIN google_calendar_calendars c USING (user_id, account_key, calendar_key)
    JOIN google_calendar_connections a USING (user_id, account_key)
    JOIN google_calendar_credentials k USING (user_id, account_key)
    LEFT JOIN google_calendar_credential_publications p USING (user_id, account_key)
    LEFT JOIN google_calendar_grant_fences f ON f.grant_key = gc_schedule_grant_key(s.account_key)
    WHERE s.due_at <= ? AND c.selected = 1 AND a.status = 'connected'
      AND (f.phase IS NULL OR f.phase = 'clear')
      AND coalesce(f.epoch, 0) = coalesce(p.grant_epoch, 0)
"""


def _schedule_grant_key(account):
    try:
        return google_grant_key(account)
    except GoogleCalendarStorageError:
        return None


def _select_sync_tasks(conn, now, allowlist, tail, args):
    _sync_now(now)
    conn.create_function("gc_schedule_grant_key", 1, _schedule_grant_key, deterministic=True)
    # No SQL parameter per allowlisted user, and no in-memory calendar filtering.
    clause = " AND s.user_id IN (SELECT value FROM json_each(?))" if allowlist else ""
    parameters = (now, json.dumps(sorted(allowlist))) if allowlist else (now,)
    return conn.execute(_SYNC_TASK_SELECT + clause + tail, (*parameters, *args))


def read_due_sync_tasks(conn, *, now, allowlist, limit):
    """Oldest due first, with a stable tie-break independent of process restarts."""
    if type(limit) is not int or not 1 <= limit <= SYNC_BATCH_LIMIT:
        raise GoogleCalendarStorageError("Invalid synchronization batch")
    rows = _select_sync_tasks(conn, now, allowlist,
        " ORDER BY s.due_at, s.user_id, s.account_key, s.calendar_key LIMIT ?", (limit,))
    return [GoogleCalendarSyncTask(row['id'], (row['user_id'], row['account_key'], row['calendar_key']),
                                   row['generation'], row['revision'], row['failures']) for row in rows]


def reserve_sync_task(conn, task, *, now, allowlist):
    """Short dispatch reservation; GC10a claims still exclusively fence publication."""
    _write(conn)
    row = _select_sync_tasks(conn, now, allowlist,
                            " AND s.id=? AND s.revision=? AND a.generation=?", (
                                task.id, task.revision, task.generation)).fetchone()
    if row is None:
        return None
    conn.execute("UPDATE google_calendar_schedule SET revision=revision+1, due_at=? WHERE id=?",
                 (now + _SYNC_DISPATCH_HOLD, task.id))
    return replace(task, revision=task.revision + 1)


def settle_sync_task(conn, task, *, now, delay, failures):
    _write(conn)
    _sync_now(now)
    conn.execute(
        "UPDATE google_calendar_schedule SET revision=revision+1, due_at=?, failures=? "
        "WHERE id=? AND revision=? AND EXISTS (SELECT 1 FROM google_calendar_connections "
        "WHERE user_id=? AND account_key=? AND generation=? AND status='connected')",
        (now + delay, failures, task.id, task.revision, *task.scope[:2], task.generation),
    )


def record_sync_success(conn, scope, *, now):
    """Shared evidence written in the manual or terminal sync publication transaction."""
    _write(conn)
    _sync_now(now)
    conn.execute(
        "UPDATE google_calendar_schedule SET revision=revision+1, due_at=?, failures=0 "
        "WHERE user_id=? AND account_key=? AND calendar_key=?",
        (now + SYNC_SUCCESS_DELAY, *scope),
    )
