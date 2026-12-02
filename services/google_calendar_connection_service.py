"""Google Calendar connection orchestration, used by the GC3c HTTP boundary.

Explicit remote revocation uses a durable account-wide deployment fence. A sent
request is never automatically retried or unfenced on a timer.
"""
from __future__ import annotations

from dataclasses import dataclass, replace
import asyncio
import hashlib
import json
import logging
import secrets
import sqlite3
import time

from database.db import get_db_connection, run_write_with_retry
from database import google_calendar_queries as queries
from services.google_calendar_crypto import (
    CredentialContext, GoogleCalendarCredentialCipher, GoogleCalendarCryptoError,
)
from services.google_calendar_oauth_state import GoogleCalendarOAuthStateService, GoogleCalendarOAuthStateError
from services.google_calendar_oauth_client import (
    GoogleCalendarOAuthClient, GoogleOAuthAuthorizationError, GoogleOAuthProtocolError,
    GoogleOAuthRevokedCredentials, GoogleOAuthError, GoogleOAuthTransientError, GoogleOAuthSyncTokenExpired,
)
from services.google_calendar_settings import GoogleCalendarSettings
from services.miniapp_api_settings import MiniAppApiSettings


_SYNC_QUERY_VERSION = 'gc10-expanded-p2-v1'
_SYNC_MAX_PAGES_PER_CALL = 4
_SYNC_MAX_PENDING_EVENTS = 2500
_sync_logger = logging.getLogger("guide_os.google_calendar_sync_worker")


class GoogleCalendarConnectionError(ValueError):
    def __init__(self):
        super().__init__('Google Calendar connection operation unavailable')


class GoogleCalendarCandidateStale(GoogleCalendarConnectionError):
    pass


class GoogleCalendarRecoveryRequired(GoogleCalendarConnectionError):
    def __init__(self):
        ValueError.__init__(self, 'Google Calendar recovery required')


@dataclass(frozen=True, repr=False)
class _RevocationWork:
    grant_key: bytes
    epoch: int
    operation_id: bytes
    token: str


@dataclass(frozen=True, repr=False)
class AuthorizationStart:
    url: str
    expires_at: int

    def __repr__(self):
        return 'AuthorizationStart(<redacted>)'


@dataclass(frozen=True)
class ConnectionState:
    status: str
    revocation: str = 'not_requested'


@dataclass(frozen=True, repr=False)
class _Snapshot:
    generation: int
    ciphertext: bytes
    key_version: str
    grant_epoch: int


class GoogleCalendarConnectionService:
    def __init__(self, settings: GoogleCalendarSettings, provider: GoogleCalendarOAuthClient, *, clock=None, require_session=False):
        if (not isinstance(settings, GoogleCalendarSettings) or not isinstance(provider, GoogleCalendarOAuthClient)
                or not provider.configured_for(settings) or (clock is not None and not callable(clock))):
            raise GoogleCalendarConnectionError()
        self._settings = settings
        self._require_session = require_session
        self._provider = provider  # Borrowed: caller owns async context / close.
        self._clock = clock if clock is not None else lambda: int(time.time())
        self._attempts = GoogleCalendarOAuthStateService(settings, clock=self._clock)
        self._cipher = GoogleCalendarCredentialCipher(settings) if settings.enabled else None

    def __repr__(self):
        return 'GoogleCalendarConnectionService(<redacted>)'

    def _enabled(self):
        if not self._settings.enabled:
            raise GoogleCalendarConnectionError()

    def _context(self, owner, account):
        return CredentialContext(self._settings.app_env, owner, account)

    def _usable(self, credentials):
        now = self._clock()
        if (not credentials.refresh_token or not credentials.access_token
                or type(now) is not int or credentials.expires_at is None or credentials.expires_at <= now):
            raise GoogleOAuthRevokedCredentials()
        return credentials

    def start(self, owner, session_binding):
        self._enabled()
        issued = self._attempts.issue(owner, session_binding)
        return AuthorizationStart(self._provider.authorization_url(issued), issued.expires_at)

    async def callback(self, state, *, code=None, error=None):
        self._enabled()
        receipt = self._attempts.consume(state)
        self._check_session(receipt)
        if error is not None:
            if code is not None or error != 'access_denied':
                raise GoogleOAuthAuthorizationError()
            return ConnectionState('denied')
        grant = await self._provider.exchange(code, receipt.verifier)
        identity = await self._provider.identity(grant.credentials.access_token)
        owner, account = receipt.owner_user_id, identity.account_key
        try:
            def check_before_fallback(conn):
                self._check_session(receipt, conn)
                self._attempts.assert_current(conn, receipt)
                return queries.grant_publication_epoch(conn, account, attempt_epoch=receipt.guard_epoch)
            run_write_with_retry(check_before_fallback)
            credentials = grant.credentials
            fallback_snapshot = None
            if not credentials.refresh_token:
                try:
                    fallback_snapshot = self._snapshot(owner, account)
                except GoogleCalendarConnectionError:
                    raise GoogleOAuthRevokedCredentials() from None
                existing = self._cipher.decrypt(fallback_snapshot.ciphertext, self._context(owner, account),
                                                key_version=fallback_snapshot.key_version)
                if not existing.refresh_token:
                    raise GoogleOAuthRevokedCredentials()
                # Presence alone is not proof of refresh capability. Validate it without a DB lock.
                refreshed = await self._provider.refresh(existing.refresh_token)
                refreshed_identity = await self._provider.identity(refreshed.credentials.access_token)
                if refreshed_identity.account_key != account:
                    raise GoogleOAuthProtocolError()
                credentials = replace(refreshed.credentials,
                    refresh_token=refreshed.credentials.refresh_token or existing.refresh_token)
            self._usable(credentials)
            encrypted = self._cipher.encrypt(credentials, self._context(owner, account))
            def finalize(conn):
                self._check_session(receipt, conn)
                self._attempts.assert_current(conn, receipt)  # Before ANY connection/credential write.
                grant_epoch = queries.grant_publication_epoch(conn, account, attempt_epoch=receipt.guard_epoch)
                current = queries.get_connection_state(conn, owner, account)
                if fallback_snapshot is not None and not self._matches(conn, owner, account, fallback_snapshot):
                    raise GoogleCalendarConnectionError()
                if current:
                    generation = queries.reconnect(conn, owner, account, current['generation'])
                else:
                    generation = queries.create_connection(conn, owner, account)
                queries.store_credentials(conn, owner, account, generation,
                                          encrypted.ciphertext, encrypted.key_version, grant_epoch)
            run_write_with_retry(finalize)
        except queries.GoogleGrantFenceError:
            raise GoogleCalendarRecoveryRequired() from None
        except (sqlite3.Error, queries.GoogleCalendarStorageError, GoogleCalendarCryptoError):
            raise GoogleCalendarConnectionError() from None
        return ConnectionState('connected')

    def _check_session(self, receipt, conn=None):
        if self._require_session:
            def check(c):
                if not queries.oauth_session_is_live(c, receipt.owner_user_id,
                                                     receipt.session_binding, self._clock()):
                    raise GoogleCalendarConnectionError()
            if conn is None:
                run_write_with_retry(check)
            else:
                check(conn)

    def _snapshot(self, owner, account):
        self._context(owner, account)  # Validate trusted management binding before lookup.
        def read(conn):
            state = queries.get_connection_state(conn, owner, account)
            row = queries.get_credentials(conn, owner, account)
            if not state or state['status'] != 'connected' or row is None:
                raise GoogleCalendarConnectionError()
            grant_epoch = queries.grant_publication_epoch(conn, account)
            if queries.credential_publication_epoch(conn, owner, account) != grant_epoch:
                raise queries.GoogleGrantFenceError('Google grant publication unavailable')
            return _Snapshot(state['generation'], row['ciphertext'], row['key_version'], grant_epoch)
        return run_write_with_retry(read)

    @staticmethod
    def _matches(conn, owner, account, snapshot):
        try:
            queries.grant_publication_epoch(conn, account, expected_epoch=snapshot.grant_epoch)
        except queries.GoogleGrantFenceError:
            return False
        if queries.credential_publication_epoch(conn, owner, account) != snapshot.grant_epoch:
            return False
        state = queries.get_connection_state(conn, owner, account)
        row = queries.get_credentials(conn, owner, account)
        return bool(state and state['status'] == 'connected' and state['generation'] == snapshot.generation
                    and row and row['ciphertext'] == snapshot.ciphertext and row['key_version'] == snapshot.key_version)

    async def refresh(self, owner, account, *, expected=None, load_guard=None):
        self._enabled()
        try:
            snapshot = self._snapshot(owner, account)
            if expected is not None and expected != snapshot:
                return ConnectionState('stale')
            old = self._cipher.decrypt(snapshot.ciphertext, self._context(owner, account),
                                       key_version=snapshot.key_version)
            if not old.refresh_token:
                return ConnectionState('reauthorization_required')
            try:
                grant = await self._provider.refresh(old.refresh_token)  # No write lock held.
                identity = await self._provider.identity(grant.credentials.access_token)
                if identity.account_key != account:
                    raise GoogleOAuthProtocolError()
            except GoogleOAuthRevokedCredentials:
                current = run_write_with_retry(lambda c: self._matches(c, owner, account, snapshot))
                return ConnectionState('reauthorization_required' if current else 'stale')
            credentials = grant.credentials
            if not credentials.refresh_token:
                credentials = replace(credentials, refresh_token=old.refresh_token)
            self._usable(credentials)
            encrypted = self._cipher.encrypt(credentials, self._context(owner, account))
            def store(conn):
                if not self._matches(conn, owner, account, snapshot):
                    return ConnectionState('stale')
                if load_guard is not None:
                    load_guard(conn, snapshot)
                queries.store_credentials(conn, owner, account, snapshot.generation,
                                          encrypted.ciphertext, encrypted.key_version, snapshot.grant_epoch)
                return ConnectionState('connected')
            return run_write_with_retry(store)
        except queries.GoogleGrantFenceError:
            return ConnectionState('recovery_required')
        except queries.GoogleCalendarSyncBusy:
            raise
        except (sqlite3.Error, queries.GoogleCalendarStorageError, GoogleCalendarCryptoError):
            raise GoogleCalendarConnectionError() from None

    def _revocation_now(self):
        now = self._clock()
        if type(now) is not int or not 0 <= now <= 253402300799:
            raise GoogleCalendarConnectionError()
        return now

    def _prepare_disconnect(self, owner, account, revoke):
        self._enabled()
        self._context(owner, account)
        if type(revoke) is not bool:
            raise GoogleCalendarConnectionError()
        now = self._revocation_now()
        def prepare(conn):
            state = queries.get_connection_state(conn, owner, account)
            if not state:
                raise GoogleCalendarConnectionError()
            key = queries.google_grant_key(account)
            existing = queries.get_grant_fence(conn, key)
            blocked = existing and existing['phase'] != 'clear'
            token = None
            published_epoch = queries.credential_publication_epoch(conn, owner, account)
            current_epoch = existing['epoch'] if existing else 0
            if (revoke and not blocked and state['status'] == 'connected'
                    and published_epoch == current_epoch):
                row = queries.get_credentials(conn, owner, account)
                if row:
                    try:
                        payload = self._cipher.decrypt(row['ciphertext'], self._context(owner, account),
                                                       key_version=row['key_version'])
                        token = payload.refresh_token or payload.access_token
                    except GoogleCalendarCryptoError:
                        pass  # Purge must succeed even when credentials cannot be decrypted.
            if state['status'] == 'connected':
                queries.disconnect(conn, owner, account, state['generation'])
            else:
                queries.invalidate_oauth_owner(conn, owner)
            if blocked:
                return ConnectionState('disconnected', 'recovery_required'), None
            if not revoke:
                # Legacy local-only contract: no captured token or future dispatch authority.
                return ConnectionState('disconnected', 'deferred_guard_required'), None
            if token is None:
                return ConnectionState('disconnected', 'not_dispatched'), None
            operation_id = secrets.token_bytes(32)
            epoch = queries.begin_grant_revocation(conn, key, operation_id, now)
            if epoch is None:
                return ConnectionState('disconnected', 'recovery_required'), None
            return None, _RevocationWork(key, epoch, operation_id, token)
        try:
            return run_write_with_retry(prepare)
        except (sqlite3.Error, queries.GoogleCalendarStorageError, GoogleCalendarCryptoError):
            raise GoogleCalendarConnectionError() from None

    def _finish_revocation(self, work, phase):
        return run_write_with_retry(lambda conn: queries.finish_grant_revocation(
            conn, work.grant_key, work.epoch, work.operation_id, phase, self._revocation_now()))

    async def _dispatch_revocation(self, work):
        self._enabled()
        dispatched = False
        try:
            # Cancellation before claim leaves a provably not-dispatched operation.
            await asyncio.sleep(0)
            dispatched = run_write_with_retry(lambda conn: queries.dispatch_grant_revocation(
                conn, work.grant_key, work.epoch, work.operation_id, self._revocation_now()))
            if not dispatched:
                return ConnectionState('disconnected', 'recovery_required')
            try:
                await self._provider.revoke(work.token)  # No SQLite lock held.
            except (GoogleOAuthRevokedCredentials, GoogleOAuthAuthorizationError):
                phase = 'rejected'  # Known error response, still no effect-settlement proof.
            except Exception:
                # Unknown failures are also ambiguous; never echo transport details.
                phase = 'ambiguous'
            else:
                phase = 'succeeded'
            finalized = self._finish_revocation(work, phase)
            if not finalized:
                return ConnectionState('disconnected', 'recovery_required')
            return ConnectionState('disconnected', 'confirmed_recovery_required' if phase == 'succeeded'
                                   else 'recovery_required')
        except asyncio.CancelledError:
            if dispatched:
                try:
                    self._finish_revocation(work, 'ambiguous')
                except (sqlite3.Error, queries.GoogleCalendarStorageError, GoogleCalendarConnectionError):
                    pass  # Persistent in_flight remains blocking after a failed finalization.
            raise
        except (sqlite3.Error, queries.GoogleCalendarStorageError, GoogleCalendarConnectionError):
            # Never compensate a committed purge or resend a potentially dispatched request.
            return ConnectionState('disconnected', 'recovery_required')
        finally:
            del work  # Tokens are memory-only; no retry queue or credential capture in storage.

    async def disconnect(self, owner, account, *, revoke=False):
        """Immediate atomic local purge. Explicit revoke=True opts into remote coordination.

        The GC3c user API calls only this default local-only behavior.
        Once dispatched, even a 200 remains fenced pending external effect settlement.
        """
        outcome, work = self._prepare_disconnect(owner, account, revoke)
        if work is None:
            return outcome
        return await self._dispatch_revocation(work)

    @staticmethod
    def deletion_accounts(owner):
        """Local owner-scoped selectors, independent of Google authorization."""
        with get_db_connection() as conn:
            return {'accounts': [
                {'accountId': row['account_key'], 'status': row['status'],
                 'generation': row['generation']}
                for row in queries.list_connections(conn, owner)
            ]}

    @staticmethod
    def delete_integration_data(owner, account, generation):
        """Erase an exact local account. The caller supplies a trusted owner."""
        try:
            run_write_with_retry(lambda conn: queries.delete_integration_data(
                conn, owner, account, generation))
        except queries.GoogleCalendarStorageError:
            raise GoogleCalendarConnectionError() from None

    def recover_revocation(self, grant_key, epoch, operation_id):
        """Trusted operator primitive, NEVER expose as an owner-facing endpoint.

        Only not_dispatched can be safely cancelled. Any dispatch uncertainty is
        recovery_required; neither elapsed time nor an operator flag force-clears it.
        """
        self._enabled()
        try:
            outcome = run_write_with_retry(lambda conn: queries.recover_grant_revocation(
                conn, grant_key, epoch, operation_id, self._revocation_now()))
        except (sqlite3.Error, queries.GoogleCalendarStorageError):
            raise GoogleCalendarRecoveryRequired() from None
        return ConnectionState('reauthorization_required' if outcome == 'not_dispatched' else 'recovery_required',
                               outcome)

    async def status(self, owner):
        """Effective readiness, never the raw connected column alone.

        An expired access token with a usable refresh grant is refreshed before
        reporting readiness; provider failures never become a ready fallback.
        """
        self._enabled()
        rows = run_write_with_retry(lambda c: queries.list_connections(c, owner))
        for row in rows:
            if row['status'] != 'connected':
                continue
            account = row['account_key']
            try:
                snapshot = self._snapshot(owner, account)
                payload = self._cipher.decrypt(snapshot.ciphertext, self._context(owner, account),
                                               key_version=snapshot.key_version)
                if payload.expires_at is None or payload.expires_at <= self._clock():
                    await self.refresh(owner, account)
            except (queries.GoogleGrantFenceError, GoogleCalendarConnectionError, GoogleCalendarCryptoError):
                pass  # Final owner-scoped snapshot determines the conservative state.
        def read(conn):
            result = []
            for row in queries.list_connections(conn, owner):
                account = row['account_key']
                status = row['status']
                try:
                    epoch = queries.grant_publication_epoch(conn, account)
                    if status == 'connected':
                        if queries.credential_publication_epoch(conn, owner, account) != epoch:
                            raise queries.GoogleGrantFenceError('Unavailable')
                        stored = queries.get_credentials(conn, owner, account)
                        if not stored:
                            raise GoogleCalendarCryptoError()
                        payload = self._cipher.decrypt(stored['ciphertext'], self._context(owner, account),
                                                       key_version=stored['key_version'])
                        self._usable(payload)
                except queries.GoogleGrantFenceError:
                    status = 'recovery_required'
                except (GoogleCalendarCryptoError, GoogleOAuthRevokedCredentials):
                    status = 'reauthorization_required'
                result.append({'accountId': account, 'status': status,
                               'ready': status == 'connected', 'generation': row['generation']})
            return {'connections': result}
        return run_write_with_retry(read)

    async def calendars(self, owner, account):
        self._enabled()
        snapshot = self._snapshot(owner, account)
        credentials = self._cipher.decrypt(snapshot.ciphertext, self._context(owner, account),
                                           key_version=snapshot.key_version)
        if credentials.expires_at is None or credentials.expires_at <= self._clock():
            result = await self.refresh(owner, account)
            if result.status != 'connected':
                if result.status == 'recovery_required':
                    raise GoogleCalendarRecoveryRequired()
                raise GoogleOAuthRevokedCredentials()
            snapshot = self._snapshot(owner, account)
            credentials = self._cipher.decrypt(snapshot.ciphertext, self._context(owner, account),
                                               key_version=snapshot.key_version)
        self._usable(credentials)
        items = await self._provider.calendars(credentials.access_token)
        def publish(conn):
            if not self._matches(conn, owner, account, snapshot):
                raise GoogleCalendarConnectionError()
            old = {row['calendar_key']: row for row in queries.list_calendars(conn, owner, account)}
            ids = {item['id'] for item in items}
            # Removed calendars lose selection; retained source dedup is untouched.
            for key, row in old.items():
                if key not in ids:
                    queries.upsert_calendar(conn, owner, account, snapshot.generation, key,
                                            selected=False, timezone_name=row['timezone'])
            for item in items:
                selected = bool(old.get(item['id'], {}).get('selected', False))
                queries.upsert_calendar(conn, owner, account, snapshot.generation, item['id'],
                                        selected=selected, timezone_name=item['timezone'])
            generation = snapshot.generation
            if any(r['selected'] and k not in ids for k, r in old.items()):
                generation = queries.advance_work_generation(conn, owner, account, generation)
            return {'generation': generation, 'calendars': [
                dict(item, selected=bool(old.get(item['id'], {}).get('selected', False))) for item in items]}
        return run_write_with_retry(publish)

    async def select_calendars(self, owner, account, generation, calendar_ids):
        self._enabled()
        if (type(generation) is not int or not isinstance(calendar_ids, list) or len(calendar_ids) > 5000
                or any(not isinstance(k, str) or not 1 <= len(k) <= 1024 for k in calendar_ids)
                or len(set(calendar_ids)) != len(calendar_ids)):
            raise ValueError('Invalid selection')
        listing = await self.calendars(owner, account)
        if not set(calendar_ids) <= {item['id'] for item in listing['calendars']}:
            raise ValueError('Invalid selection')
        snapshot = self._snapshot(owner, account)
        def select(conn):
            if generation != snapshot.generation or not self._matches(conn, owner, account, snapshot):
                raise GoogleCalendarConnectionError()
            rows = queries.list_calendars(conn, owner, account)
            if not set(calendar_ids) <= {r['calendar_key'] for r in rows}:
                raise ValueError('Invalid selection')
            for row in rows:
                queries.upsert_calendar(conn, owner, account, generation, row['calendar_key'],
                                        selected=row['calendar_key'] in calendar_ids,
                                        timezone_name=row['timezone'])
            next_generation = queries.advance_work_generation(conn, owner, account, generation)
            return {'generation': next_generation, 'selectedCalendarIds': calendar_ids}
        return run_write_with_retry(select)


    def candidates(self, owner, account, generation, *, candidate_id=None, after=0):
        self._enabled()
        generation = _candidate_integer(generation)
        after = _candidate_integer(after, zero=True)
        if candidate_id is not None:
            candidate_id = _candidate_integer(candidate_id)
        def read(conn):
            self._guard_candidate_access(conn, owner, account, generation)
            if candidate_id is not None:
                row = queries.read_import_candidates(conn, owner, account, candidate_id=candidate_id)
                if row is None:
                    raise GoogleCalendarCandidateStale()
                return _candidate_dto(dict(row), generation, detail=True)
            rows = queries.read_import_candidates(conn, owner, account, after=after)
            return {'generation': generation,
                    'candidates': [_candidate_dto(dict(r), generation) for r in rows[:50]],
                    'nextCursor': str(rows[49]['candidate_id']) if len(rows) > 50 else None}
        return run_write_with_retry(read)

    def _guard_candidate_access(self, conn, owner, account, generation):
        # Reuse the same active-credential/fence guard as provider operations.
        self._context(owner, account)
        state = queries.get_connection_state(conn, owner, account)
        stored = queries.get_credentials(conn, owner, account)
        if not state or state['status'] != 'connected' or state['generation'] != generation or not stored:
            raise GoogleCalendarCandidateStale()
        epoch = queries.grant_publication_epoch(conn, account)
        if queries.credential_publication_epoch(conn, owner, account) != epoch:
            raise queries.GoogleGrantFenceError('Unavailable')
        payload = self._cipher.decrypt(stored['ciphertext'], self._context(owner, account), key_version=stored['key_version'])
        self._usable(payload)

    def mutate_candidate(self, owner, account, candidate_id, data, *, ignore=False):
        self._enabled()
        candidate_id = _candidate_integer(candidate_id)
        required = {'generation', 'version'} if ignore else {'generation', 'version', 'draft', 'dailyRate', 'reviewSource', 'intervalReviewed'}
        if not isinstance(data, dict) or set(data) != required:
            raise ValueError('Invalid candidate request')
        if type(data['generation']) is not int:
            raise ValueError('Invalid generation')
        generation = _candidate_integer(data['generation'])
        if not isinstance(data['version'], str) or len(data['version']) != 64:
            raise ValueError('Invalid candidate version')
        def mutate(conn):
            self._guard_candidate_access(conn, owner, account, generation)
            row = queries.read_import_candidates(conn, owner, account, candidate_id=candidate_id)
            if row is None:
                raise GoogleCalendarCandidateStale()
            row = dict(row)
            if _candidate_version(row, generation) != data['version']:
                raise GoogleCalendarCandidateStale()
            if ignore:
                queries.suppress_source(conn, owner, account, generation, row['calendar_key'], row['occurrence_key'], 'ignored')
                return {'ignored': True, 'generation': generation}
            if row['disposition'] != 'candidate':
                raise GoogleCalendarCandidateStale()
            draft, days = _validated_google_draft(data['draft'])
            rate = _candidate_rate(data['dailyRate'])
            if type(data['reviewSource']) is not bool or type(data['intervalReviewed']) is not bool:
                raise ValueError('Invalid review')
            import json
            snapshot = json.loads(row['source_snapshot'])
            if snapshot.get('normalized', {}).get('requiresManualCorrection'):
                if snapshot.get('intervalReviewedRevision') != row['source_revision'] and not data['intervalReviewed']:
                    raise ValueError('Correct and review the interval')
                snapshot['intervalReviewedRevision'] = row['source_revision']
            if data['reviewSource']:
                snapshot['draftSourceRevision'] = row['source_revision']
                queries.record_source_review(conn, owner, account, generation, row['calendar_key'],
                                             row['occurrence_key'], snapshot, accept_baseline=True)
            draft['requiresManualCorrection'] = False
            queries.store_candidate(conn, owner, account, generation, row['calendar_key'], row['occurrence_key'],
                                    row['source_revision'], source_snapshot=snapshot, draft_content=draft,
                                    daily_rate=rate, rate_explicit=rate is not None)
            updated = queries.read_import_candidates(conn, owner, account, candidate_id=candidate_id)
            return _candidate_dto(dict(updated), generation, detail=True)
        return run_write_with_retry(mutate)

    def linked_sources(self, owner, account, generation, *, page_size=20, cursor=None):
        """Informational bounded discovery. Each page is current, not a frozen traversal."""
        import base64
        import hashlib
        import json
        from cryptography.hazmat.primitives.ciphers.aead import AESGCM
        self._enabled()
        if type(generation) is not int or generation <= 0 or generation > 2**63-1:
            raise ValueError('Invalid generation')
        if type(page_size) is not int or not 1 <= page_size <= 50:
            raise ValueError('Invalid page size')
        if cursor is not None and (not isinstance(cursor,str) or not 1 <= len(cursor) <= 2048):
            raise ValueError('Invalid cursor')
        key = dict(self._settings.keyring)[self._settings.active_key_version]
        cipher = AESGCM(hashlib.sha256(key+b'guide-os:linked-source-cursor:v1').digest())
        aad = json.dumps([self._settings.app_env,owner,account],separators=(',',':')).encode()
        def read(conn):
            self._guard_candidate_access(conn,owner,account,generation)
            credentials = queries.get_credentials(conn,owner,account)
            context = [generation,page_size,queries.grant_publication_epoch(conn,account),
                       hashlib.sha256(credentials['ciphertext']).hexdigest()]
            after = 0
            if cursor is not None:
                try:
                    raw = base64.b64decode(cursor.encode('ascii'),altchars=b'-_',validate=True)
                    if base64.urlsafe_b64encode(raw).decode() != cursor:
                        raise ValueError()
                    payload = json.loads(cipher.decrypt(raw[:12],raw[12:],aad))
                    if not isinstance(payload,list) or len(payload)!=2 or payload[0]!=context or type(payload[1]) is not int or not 0 < payload[1] <= 2**63-1:
                        raise ValueError()
                    after = payload[1]
                except Exception:
                    raise GoogleCalendarCandidateStale() from None
            rows = queries.read_linked_source_page(conn,owner,account,after,page_size)
            items = []
            for row in rows[:page_size]:
                baseline = json.loads(row['baseline_snapshot']) if row['baseline_snapshot'] else None
                current = json.loads(row['current_snapshot']) if row['current_snapshot'] and row['current_revision']==row['source_revision'] else None
                known = baseline is not None and row['baseline_revision'] is not None
                removed = bool(row['source_removed']) or row['source_revision'].startswith('cancelled:')
                differences = baseline != current if known and current is not None and not removed else None
                state = ('source_removed' if removed else 'baseline_unknown' if not known else
                         'source_unavailable' if current is None else 'changed' if differences else 'unchanged')
                items.append({'id':str(row['selector']),'title':row['tour_title'],'state':state,
                              'baselineKnown':known,'hasDifferences':differences,'sourceRemoved':removed})
            next_cursor = None
            if len(rows)>page_size:
                nonce = secrets.token_bytes(12)
                payload = json.dumps([context,rows[page_size-1]['selector']],separators=(',',':')).encode()
                next_cursor = base64.urlsafe_b64encode(nonce+cipher.encrypt(nonce,payload,aad)).decode()
            return {'generation':generation,'items':items,'nextCursor':next_cursor}
        return run_write_with_retry(read)

    def source_change_review(self, owner, account, candidate_id, generation, *, conn=None):
        """GC9a read model only. No HTTP wiring, baseline acceptance or tour apply."""
        import hashlib
        import json
        self._enabled()
        candidate_id = _candidate_integer(candidate_id)
        generation = _candidate_integer(generation)
        def read(conn):
            self._guard_candidate_access(conn, owner, account, generation)
            row = queries.read_source_review(conn, owner, account, candidate_id)
            if row is None:
                raise GoogleCalendarCandidateStale()
            row = dict(row)
            baseline = json.loads(row['baseline_snapshot']) if row['baseline_snapshot'] else None
            current = json.loads(row['current_snapshot']) if row['current_snapshot'] and row['current_revision'] == row['source_revision'] else None
            removed = row['disposition'] == 'source_removed' or bool(row['source_removed']) or row['source_revision'].startswith('cancelled:')
            baseline_revision = row['baseline_revision'] or row['confirmation_revision']
            if row['disposition'] == 'candidate' and row['draft_source_revision'] == row['source_revision']:
                snapshot = json.loads(row['source_snapshot'])
                if current is None:
                    current = queries.source_review_snapshot(snapshot)
                baseline_revision = baseline_revision or snapshot.get('draftSourceRevision')
            known = baseline is not None and baseline_revision is not None
            changes = None if not known or current is None else [
                {'field': key, 'before': baseline.get(key), 'after': current.get(key)}
                for key in (*queries.SOURCE_REVIEW_FIELDS, 'sourceInterval') if baseline.get(key) != current.get(key)]
            local = None
            if row['disposition'] == 'candidate':
                candidate = queries.read_import_candidates(conn, owner, account, candidate_id=candidate_id)
                if candidate is None:
                    raise GoogleCalendarCandidateStale()
                detail = _candidate_dto(dict(candidate), generation, detail=True)
                local = {key: detail[key] for key in ('draft', 'dailyRate', 'version', 'requiresCorrection')}
            tours = queries.read_review_tours(conn, owner, row['tour_group_id']) if row['tour_group_id'] else []
            eligible = bool(tours) and all(t['entry_type'] == 'tour' and t['source'] != 'guide_operator' for t in tours)
            # Includes local edits, not just provider revision: a future apply must re-read
            # this evidence and conflicts in its own transaction. This is not an apply token.
            evidence = [generation, candidate_id, row, tours]
            version = hashlib.sha256(json.dumps(evidence, sort_keys=True, ensure_ascii=True, separators=(',', ':')).encode()).hexdigest()
            return {'id': str(candidate_id), 'generation': generation, 'version': version,
                    'state': 'source_removed' if removed else row['disposition'],
                    'sourceLabel': 'Google Calendar', 'sourceRemoved': removed,
                    'baselineKnown': known, 'baselineRevision': baseline_revision,
                    'currentRevision': row['source_revision'], 'confirmationRevision': row['confirmation_revision'],
                    'sourceChanged': baseline_revision != row['source_revision'] if baseline_revision else None,
                    'baseline': baseline, 'currentSource': None if removed else current, 'changes': changes,
                    'candidate': local, 'tourGroupId': row['tour_group_id'],
                    'linkedTourEligible': eligible, 'localTours': tours,
                    'futureApplyFields': list(queries.SOURCE_CHANGE_APPLY_FIELDS)}
        return read(conn) if conn is not None else run_write_with_retry(read)

    def apply_source_changes(self, owner, account, candidate_id, data):
        """Explicit GC9b1 command. All reads/writes share one BEGIN IMMEDIATE."""
        import hashlib
        import json
        from uuid import UUID
        from services.tour_service import TourEntryDraft, check_entry_conflicts, update_tour_entry
        from database.queries import get_tours_in_range
        self._enabled()
        identifier = _candidate_integer(candidate_id)
        if not isinstance(data, dict) or set(data) != {'generation','version','commandKey','groups','conflictToken'}:
            raise ValueError('Invalid apply command')
        if type(data['generation']) is not int:
            raise ValueError('Invalid generation')
        _candidate_integer(data['generation'])
        import re
        for field in ('version','conflictToken'):
            value = data[field]
            if field == 'conflictToken' and value is None:
                continue
            if not isinstance(value,str) or not re.fullmatch('[0-9a-f]{64}',value):
                raise ValueError('Invalid evidence')
        key = data['commandKey']
        if not isinstance(key,str) or str(UUID(key)) != key or UUID(key).version != 4:
            raise ValueError('Invalid command key')
        groups = data['groups']
        if not isinstance(groups,list) or not groups or any(not isinstance(g,str) for g in groups) or len(set(groups)) != len(groups) or set(groups)-{'title','city','notes','schedule'}:
            raise ValueError('Select explicit field groups')
        def digest(value):
            return hashlib.sha256(json.dumps(value,sort_keys=True,separators=(',',':'),ensure_ascii=True).encode()).hexdigest()
        semantic = dict(data,groups=sorted(groups))
        fingerprint = digest([owner,account,identifier,semantic])
        def apply(conn):
            receipt = queries.source_apply_receipt(conn,owner,account,key)
            if receipt:
                if not receipt['account_matches'] or receipt['input_hash'] != fingerprint:
                    raise GoogleCalendarCandidateStale()
                return receipt['result']
            review = self.source_change_review(owner,account,identifier,data['generation'],conn=conn)
            if review['version'] != data['version']:
                raise GoogleCalendarCandidateStale()
            if review['state'] != 'linked' or not review['linkedTourEligible']:
                raise GoogleCalendarCandidateStale()
            if not review['baselineKnown'] or not review['currentSource'] or len(review['localTours']) != 1:
                return {'status':'review_required'}
            current, baseline = review['currentSource'], dict(review['baseline'])
            if current.get('requiresManualCorrection'):
                return {'status':'correction_required'}
            row = review['localTours'][0]
            local = dict(title=row['title'] or '',city=row['city'] or '',notes=row['note'] or '',
                         startDate=row['start_date'],endDate=row['end_date'],startTime=row['start_time'],endTime=row['end_time'],
                         status=row['status'],paymentStatus=row['payment_status'])
            selected = set(groups)-{'schedule'}
            if 'schedule' in groups:
                selected.update(('startDate','endDate','startTime','endTime'))
            for field in selected:
                local[field] = current[field]
            validated, _ = _validated_google_draft(local)
            draft = TourEntryDraft(title=validated['title'],company=row.get('company',''),location=validated['city'],
                start_date=validated['startDate'],end_date=validated['endDate'],start_time=validated['startTime'],end_time=validated['endTime'],
                status=row['status'],payment=row['payment_status'],income=row['income'],note=validated['notes'],source=row['source'])
            # Company is not source-writable; read it through the same connection.
            from database.queries import get_tour_by_id
            stored = get_tour_by_id(owner,row['id'],conn=conn)
            draft.company = stored['company'] or ''
            for field, value in (('title',row['title']),('city',row['city']),('notes',row['note'])):
                if field not in selected and value != ((value or '').strip() or (None if field == 'notes' else '')):
                    return {'status':'review_required'}
            if stored['company'] != draft.company.strip():
                return {'status':'review_required'}
            conflict = check_entry_conflicts(owner,draft,exclude_id=str(row['id']),conn=conn)
            # Token input excludes the acknowledgement itself, so it remains reproducible.
            token = digest([owner,account,identifier,data['version'],sorted(groups),
                            get_tours_in_range(owner,draft.start_date,draft.end_date,conn=conn)])
            if conflict and conflict.get('block'):
                return {'status':'blocked','date':conflict['date'],'reason':conflict['reason']}
            if data['conflictToken'] is not None and data['conflictToken'] != token:
                return {'status':'review_required'}
            if conflict and data['conflictToken'] is None:
                return {'status':'conflict','date':conflict['date'],'conflictToken':token}
            cleared = []
            if 'notes' in selected and not draft.note.strip():
                cleared.append('note')
            if 'schedule' in groups and draft.start_time is None:
                cleared.extend(('start_time','end_time'))
            updated = update_tour_entry(owner,str(row['id']),draft,conn=conn,clear_fields=cleared)
            if updated is None:
                raise GoogleCalendarCandidateStale()
            accepted = selected | ({'allDay','timezone','requiresManualCorrection','sourceInterval'} if 'schedule' in groups else set())
            for field in accepted:
                baseline[field] = current[field]
            revision = review['currentRevision'] if baseline == current else 'fields-v1:' + digest(baseline)
            result = {'status':'applied','entryId':str(row['id']),'groupId':review['tourGroupId']}
            queries.finish_source_apply(conn,owner,account,identifier,baseline,revision,key,fingerprint,result)
            return result
        return run_write_with_retry(apply)

    @staticmethod
    def _validate_confirmation(data):
        import re
        from uuid import UUID
        if not isinstance(data, dict) or set(data) != {'generation', 'version', 'requestId', 'conflictToken'}:
            raise ValueError('Invalid confirmation')
        if type(data['generation']) is not int:
            raise ValueError('Invalid generation')
        _candidate_integer(data['generation'])
        if not isinstance(data['version'], str) or not re.fullmatch('[0-9a-f]{64}', data['version']):
            raise ValueError('Invalid version')
        request_id = data['requestId']
        if not isinstance(request_id, str) or str(UUID(request_id)) != request_id or UUID(request_id).version != 4:
            raise ValueError('Invalid request key')
        token = data['conflictToken']
        if token is not None and (not isinstance(token, str) or not re.fullmatch('[0-9a-f]{64}', token)):
            raise ValueError('Invalid conflict review')

    def confirm_batch(self, owner, account, data):
        """Bounded GC7 orchestration; never owns a transaction across items."""
        self._enabled()
        if not isinstance(data, dict) or set(data) != {'items'} or not isinstance(data['items'], list) or not 1 <= len(data['items']) <= 20:
            raise ValueError('Invalid batch')
        ids, keys = set(), set()
        for item in data['items']:
            if not isinstance(item, dict) or set(item) != {'id', 'confirmation'}:
                raise ValueError('Invalid batch item')
            identifier = _candidate_integer(item['id'])
            if not isinstance(item['id'], str):
                raise ValueError('Invalid selector')
            self._validate_confirmation(item['confirmation'])
            key = item['confirmation']['requestId']
            if identifier in ids or key in keys:
                raise ValueError('Duplicate batch item')
            ids.add(identifier)
            keys.add(key)
        results = []
        for item in data['items']:
            try:
                result = self.confirm_candidate(owner, account, item['id'], item['confirmation'])
            except GoogleCalendarCandidateStale:
                result = {'status': 'stale'}
            except (GoogleCalendarRecoveryRequired, queries.GoogleGrantFenceError):
                result = {'status': 'recovery_required'}
            except GoogleOAuthRevokedCredentials:
                result = {'status': 'reauthorization_required'}
            except (GoogleCalendarConnectionError, GoogleCalendarCryptoError, queries.GoogleCalendarStorageError):
                result = {'status': 'unavailable'}
            except (ValueError, TypeError):
                result = {'status': 'invalid'}
            except Exception:
                # A commit/transport boundary may be ambiguous. Never claim rollback here.
                result = {'status': 'unknown'}
            results.append({'id': item['id'], 'requestId': item['confirmation']['requestId'], 'result': result})
        return {'items': results}

    def confirm_candidate(self, owner, account, candidate_id, data):
        """GC7: exact reviewed draft → personal tour + source receipt, atomically."""
        import hashlib
        import json
        import re
        from database.queries import get_tours_in_range
        from services.tour_service import TourEntryDraft, check_entry_conflicts, create_tour_entry
        self._enabled()
        candidate_id = _candidate_integer(candidate_id)
        self._validate_confirmation(data)
        generation = data['generation']
        request_id = data['requestId']
        token = data['conflictToken']
        def digest(value):
            return hashlib.sha256(json.dumps(value, sort_keys=True, ensure_ascii=True, separators=(',', ':')).encode()).hexdigest()
        fingerprint = digest([owner, account, candidate_id, data])
        def confirm(conn):
            # Safe read-only replay remains possible after deletion/disconnect. It never restores a tour.
            receipt = queries.confirmation_replay(conn, owner, request_id)
            if receipt is not None:
                if receipt.get('fingerprint') != fingerprint:
                    raise GoogleCalendarCandidateStale()
                return receipt['result']
            self._guard_candidate_access(conn, owner, account, generation)
            source = queries.confirmation_source(conn, owner, account, candidate_id)
            if source is None or source['disposition'] != 'candidate':
                raise GoogleCalendarCandidateStale()
            row = queries.read_import_candidates(conn, owner, account, candidate_id=candidate_id)
            if row is None:
                raise GoogleCalendarCandidateStale()
            row = dict(row)
            detail = _candidate_dto(row, generation, detail=True)
            if detail['version'] != data['version'] or detail['sourceChanged'] is not False or detail['requiresCorrection']:
                raise GoogleCalendarCandidateStale()
            draft, _ = _validated_google_draft(detail['draft'])
            if detail['dailyRate'] is None:
                raise ValueError('Explicit daily rate required')
            tour = TourEntryDraft(title=draft['title'], company='', location=draft['city'],
                                 start_date=draft['startDate'], end_date=draft['endDate'],
                                 start_time=draft['startTime'], end_time=draft['endTime'],
                                 status=draft['status'], payment=draft['paymentStatus'],
                                 income=int(detail['dailyRate']), note=draft['notes'])
            # The established Mini App rules block time overlap/day off and warn on a shared date.
            conflict = check_entry_conflicts(owner, tour, conn=conn)
            current_rows = get_tours_in_range(owner, tour.start_date, tour.end_date, conn=conn)
            current_token = digest([generation, detail['version'], current_rows])
            if conflict and conflict.get('block'):
                return {'status': 'blocked', 'date': conflict['date'], 'reason': conflict['reason']}
            # An old acknowledgement cannot authorize a changed or disappeared conflict snapshot.
            if token is not None and token != current_token:
                return {'status': 'review_required'}
            if conflict and token is None:
                return {'status': 'conflict', 'date': conflict['date'], 'conflictToken': current_token}
            entry = create_tour_entry(owner, tour, conn=conn)
            result = {'status': 'created', 'entryId': entry['id'], 'groupId': entry['group_id']}
            evidence = {'schema': 'gc7-v1', 'requestId': request_id, 'fingerprint': fingerprint, 'result': result}
            queries.link_tour_group(conn, owner, account, generation, row['calendar_key'], row['occurrence_key'],
                                    entry['group_id'], json.dumps(evidence, sort_keys=True, separators=(',', ':')))
            return result
        return run_write_with_retry(confirm)

    async def _loading_credentials(self, owner, account, generation, preflight):
        self._enabled()
        if type(generation) is not int or generation <= 0:
            raise ValueError('Invalid generation')
        snapshot = self._snapshot(owner, account)
        if snapshot.generation != generation:
            raise GoogleCalendarConnectionError()
        run_write_with_retry(lambda c: preflight(c, snapshot))
        credentials = self._cipher.decrypt(snapshot.ciphertext, self._context(owner, account),
                                           key_version=snapshot.key_version)
        if credentials.expires_at is None or credentials.expires_at <= self._clock():
            refreshed = await self.refresh(owner, account, expected=snapshot, load_guard=preflight)
            if refreshed.status == 'recovery_required':
                raise GoogleCalendarRecoveryRequired()
            if refreshed.status == 'stale':
                raise GoogleCalendarConnectionError()
            if refreshed.status != 'connected':
                raise GoogleOAuthRevokedCredentials()
            snapshot = self._snapshot(owner, account)
            if snapshot.generation != generation:
                raise GoogleCalendarConnectionError()
            credentials = self._cipher.decrypt(snapshot.ciphertext, self._context(owner, account),
                                               key_version=snapshot.key_version)
        self._usable(credentials)
        return snapshot, credentials

    def _release_load_claim(self, claim, *, manual=False):
        run_write_with_retry(lambda c: queries.release_sync_claim(c, claim, now=self._clock(), manual=manual))

    async def load_events(self, owner, account, generation):
        """Manual GC5 load, with exclusive durable ownership before advancing generation."""
        window_start, window_end = google_loading_window(self._clock())

        def chosen(conn, snapshot):
            if snapshot.generation != generation or not self._matches(conn, owner, account, snapshot):
                raise GoogleCalendarConnectionError()
            selected = [row for row in queries.list_calendars(conn, owner, account) if row['selected']]
            if not selected:
                raise ValueError('Select calendars first')
            if len(selected) > 100:
                raise ValueError('Too many calendars')
            return selected

        def preflight(conn, snapshot):
            tag = queries.sync_credential_tag(snapshot.ciphertext, snapshot.key_version)
            for calendar in chosen(conn, snapshot):
                queries.check_sync_available(conn, (owner, account, calendar['calendar_key']),
                                             generation, snapshot.grant_epoch, tag, self._clock())

        snapshot, credentials = await self._loading_credentials(owner, account, generation, preflight)

        def begin(conn):
            selected = chosen(conn, snapshot)
            next_generation, claims = queries.begin_manual_sync(
                conn, owner, account, generation, [row['calendar_key'] for row in selected],
                grant_epoch=snapshot.grant_epoch,
                credential_tag=queries.sync_credential_tag(snapshot.ciphertext, snapshot.key_version),
                window_start=window_start, window_end=window_end, now=self._clock(),
            )
            return replace(snapshot, generation=next_generation), selected, claims

        snapshot, selected, claims = run_write_with_retry(begin)
        outcomes = []
        def guard(conn):
            queries.grant_publication_epoch(conn, account, expected_epoch=snapshot.grant_epoch)
            if not self._matches(conn, owner, account, snapshot):
                raise GoogleCalendarConnectionError()
            current = [r for r in queries.list_calendars(conn, owner, account) if r['selected']]
            if [(r['calendar_key'], r['timezone']) for r in current] != [
                    (r['calendar_key'], r['timezone']) for r in selected]:
                raise GoogleCalendarConnectionError()
        try:
            for claim in claims:
                calendar = claim.scope[2]
                def guard_page(conn):
                    guard(conn)
                    queries.validate_sync_position(conn, claim, now=self._clock())
                run_write_with_retry(guard_page)
                try:
                    raw = await self._provider.events(credentials.access_token, calendar, window_start, window_end)
                    events, skipped = _normalize_loading_events(raw, window_start, window_end)
                    events.sort(key=lambda item: (item[1]['cancelled'], item[1]['series_id'] is None))
                    def publish(conn):
                        guard_page(conn)
                        counts = {'candidates': 0, 'suppressed': 0, 'removed': 0, 'skipped': skipped}
                        for _, event in events:
                            outcome = queries.publish_loaded_event(conn, owner, account, snapshot.generation,
                                                                   calendar, event)
                            counts[outcome] += 1
                        queries.record_sync_success(conn, claim.scope, now=self._clock())
                        return counts
                    counts = run_write_with_retry(publish)
                    outcomes.append(dict(calendarId=calendar, status='loaded', **counts))
                except (GoogleOAuthError, queries.GoogleCalendarStorageError) as exc:
                    # A lifecycle or claim race is different from a failed provider page.
                    run_write_with_retry(guard_page)
                    outcomes.append({'calendarId': calendar, 'status': 'failed', 'error': _loading_error(exc)})
        finally:
            for claim in claims:
                self._release_load_claim(claim, manual=True)
        run_write_with_retry(guard)
        loaded = sum(o['status'] == 'loaded' for o in outcomes)
        return {'status': 'loaded' if loaded == len(outcomes) else 'partial' if loaded else 'failed',
                'generation': snapshot.generation,
                'window': {'from': window_start.isoformat(), 'toExclusive': window_end.isoformat(),
                           'timezone': 'Asia/Tashkent'}, 'calendars': outcomes}

    async def sync_calendar(self, owner, account, generation, calendar, *, max_pages=_SYNC_MAX_PAGES_PER_CALL):
        """One selected calendar and at most four event-page requests, including a 410."""
        if type(max_pages) is not int or not 1 <= max_pages <= _SYNC_MAX_PAGES_PER_CALL:
            raise ValueError('Invalid synchronization page budget')
        if not self._settings.enabled:
            return {'status': 'integration_disabled', 'pages': 0}
        pages = 0
        claim = None
        scope = (owner, account, calendar)

        def claim_args(snapshot):
            return dict(grant_epoch=snapshot.grant_epoch,
                        credential_tag=queries.sync_credential_tag(snapshot.ciphertext, snapshot.key_version),
                        now=self._clock())

        def preflight(conn, snapshot):
            queries.check_sync_available(conn, scope, generation, **claim_args(snapshot))

        def validate():
            run_write_with_retry(lambda c: queries.validate_sync_position(c, claim, now=self._clock()))

        def result(status):
            return {'status': status, 'pages': pages}

        try:
            snapshot, credentials = await self._loading_credentials(owner, account, generation, preflight)
            start, end = google_loading_window(self._clock())
            claim = run_write_with_retry(lambda c: queries.claim_sync(
                c, *scope, generation, query_version=_SYNC_QUERY_VERSION, window_start=start, window_end=end,
                lease_seconds=90, **claim_args(snapshot),
            ))
            while pages < max_pages:
                validate()
                self._usable(credentials)
                pages += 1
                params = ({'sync_token': claim.sync_token} if claim.mode == 'incremental'
                          else {'window_start': start, 'window_end': end})
                try:
                    page = await self._provider.event_sync_page(
                        credentials.access_token, calendar, page_token=claim.page_token, **params,
                    )
                except GoogleOAuthSyncTokenExpired:
                    claim = run_write_with_retry(lambda c: queries.require_sync_rescan(c, claim, now=self._clock()))
                    continue
                self._usable(credentials)
                events, _ = _normalize_loading_events(page.items, start, end, retain_moved=True)
                digest = hashlib.sha256(json.dumps(events, sort_keys=True, separators=(',', ':')).encode()).digest()
                try:
                    published, claim = run_write_with_retry(lambda c: queries.publish_sync_page(
                        c, claim, now=self._clock(), page_digest=digest, next_page_token=page.next_page_token,
                        next_sync_token=page.next_sync_token, apply_page=lambda tx: queries.stage_sync_events(
                            tx, claim, events, final=page.next_sync_token is not None, max_events=_SYNC_MAX_PENDING_EVENTS),
                    ))
                except sqlite3.IntegrityError:
                    # For example, contradictory occurrence keys for one provider event ID.
                    raise GoogleOAuthProtocolError() from None
                if claim is None and published in ('completed', 'replayed'):
                    return result('completed')
            return result('more_work')
        except queries.GoogleCalendarSyncBusy:
            return result('busy')
        except (queries.GoogleGrantFenceError, GoogleCalendarRecoveryRequired):
            return result('recovery_required')
        except (GoogleCalendarConnectionError, GoogleCalendarCryptoError):
            return result('stale')
        except (GoogleOAuthError, queries.GoogleCalendarStorageError) as exc:
            if claim is not None:
                try:
                    validate()
                except queries.GoogleGrantFenceError:
                    return result('recovery_required')
                except queries.GoogleCalendarStorageError:
                    return result('stale')
            elif isinstance(exc, queries.GoogleCalendarStorageError):
                return result('stale')
            return result(_loading_error(exc))
        finally:
            if claim is not None:
                self._release_load_claim(claim)

    def background_sync_blocker(self, owner, account, generation):
        """Check local readiness without IO. A stored refresh grant may renew an expired access token."""
        if not self._settings.enabled:
            return 'integration_disabled'
        try:
            snapshot = self._snapshot(owner, account)
            if snapshot.generation != generation:
                return 'stale'
            credentials = self._cipher.decrypt(snapshot.ciphertext, self._context(owner, account),
                                               key_version=snapshot.key_version)
            return None if credentials.refresh_token else 'reauthorization_required'
        except queries.GoogleGrantFenceError:
            return 'recovery_required'
        except GoogleCalendarCryptoError:
            return 'reauthorization_required'
        except GoogleCalendarConnectionError:
            return 'stale'


_SYNC_WORKER_DELAYS = {
    'completed': queries.SYNC_SUCCESS_DELAY, 'more_work': 15, 'busy': 30, 'stale': 60,
    'reauthorization_required': 3600, 'recovery_required': 3600, 'integration_disabled': 3600,
    'provider_invalid': 1800, 'cancelled': 15,
}
_SYNC_TRANSIENT_OUTCOMES = frozenset({'provider_unavailable', 'unexpected_error'})


class GoogleCalendarSyncWorker:
    """Bounded async worker. The caller owns the service and its provider client."""

    def __init__(self, service: GoogleCalendarConnectionService, miniapp: MiniAppApiSettings, *,
                 batch_size=4, clock=None, wake=None, synchronize=None):
        if type(batch_size) is not int or not 1 <= batch_size <= queries.SYNC_BATCH_LIMIT:
            raise ValueError('Invalid synchronization worker batch')
        self._service = service
        self._enabled = service._settings.enabled and miniapp.enabled
        self._allowlist = miniapp.allowlist
        self._batch_size = batch_size
        self._clock = clock if clock is not None else service._clock
        self._wake = wake if wake is not None else self._wait_for_poll
        self._sync = synchronize if synchronize is not None else service.sync_calendar
        self._stop = asyncio.Event()
        self._lock = asyncio.Lock()
        self._runner = None
        self._active_cycle = None

    def start(self):
        if not self._enabled or self._stop.is_set():
            return None
        if self._runner is None:
            self._runner = asyncio.create_task(self.run_forever(), name='google_calendar_sync_worker')
        return self._runner

    def request_stop(self):
        self._stop.set()

    async def shutdown(self, *, timeout=15):
        if type(timeout) not in (int, float) or not 0 <= timeout <= 120:
            raise ValueError('Invalid synchronization worker shutdown timeout')
        self.request_stop()
        tasks = {task for task in (self._runner, self._active_cycle)
                 if task is not None and task is not asyncio.current_task() and not task.done()}
        if not tasks:
            return True
        _, pending = await asyncio.wait(tasks, timeout=timeout)
        if pending:
            _sync_logger.warning("Google Calendar sync worker shutdown timed out")
            for task in pending:
                task.cancel()
            _, pending = await asyncio.wait(pending, timeout=1)
        return not pending

    async def run_forever(self):
        if not self._enabled or self._stop.is_set():
            return
        current = asyncio.current_task()
        if self._runner is not None and self._runner is not current:
            return
        self._runner = current
        try:
            while not self._stop.is_set():
                await self.run_cycle()
                if not self._stop.is_set():
                    try:
                        await self._wake(self._stop, 15)
                    except Exception:
                        _sync_logger.warning("Google Calendar sync worker wake failed")
                        await self._wait_for_poll(self._stop, 15)
        finally:
            self._runner = None

    @staticmethod
    async def _wait_for_poll(stop, seconds):
        try:
            await asyncio.wait_for(stop.wait(), timeout=seconds)
        except TimeoutError:
            pass

    def _due(self):
        with get_db_connection() as conn:
            return queries.read_due_sync_tasks(
                conn, now=self._clock(), allowlist=self._allowlist, limit=self._batch_size,
            )

    def _reserve(self, task):
        return run_write_with_retry(lambda c: queries.reserve_sync_task(
            c, task, now=self._clock(), allowlist=self._allowlist,
        ))

    def _settle(self, task, status):
        if status in _SYNC_TRANSIENT_OUTCOMES:
            failures = min(task.failures + 1, 6)
            delay = min(60 * 2**(failures - 1), 1800)
        else:
            delay = _SYNC_WORKER_DELAYS[status]
            failures = task.failures if status in ('busy', 'stale', 'cancelled') else 0
        run_write_with_retry(lambda c: queries.settle_sync_task(
            c, task, now=self._clock(), delay=delay, failures=failures,
        ))

    async def _settle_safely(self, task, status):
        try:
            await asyncio.to_thread(self._settle, task, status)
        except Exception:
            _sync_logger.warning("Google Calendar sync worker scheduling update failed")

    async def _attempt(self, task):
        owner, account, calendar = task.scope
        try:
            status = await asyncio.to_thread(self._service.background_sync_blocker, owner, account, task.generation)
            if status is None:
                if self._stop.is_set():
                    await self._settle_safely(task, 'cancelled')
                    return 'cancelled'
                result = await self._sync(owner, account, task.generation, calendar, max_pages=_SYNC_MAX_PAGES_PER_CALL)
                status = result.get('status')
                if status not in _SYNC_WORKER_DELAYS and status not in _SYNC_TRANSIENT_OUTCOMES:
                    raise ValueError('Invalid synchronization outcome')
        except asyncio.CancelledError:
            await self._settle_safely(task, 'cancelled')
            raise
        except Exception:
            _sync_logger.warning("Google Calendar sync worker attempt failed unexpectedly")
            status = 'unexpected_error'
        await self._settle_safely(task, status)
        return status

    async def run_cycle(self):
        if not self._enabled or self._stop.is_set() or self._lock.locked():
            return ()
        async with self._lock:
            self._active_cycle = asyncio.current_task()
            try:
                try:
                    due = await asyncio.to_thread(self._due)
                except Exception:
                    _sync_logger.warning("Google Calendar sync worker task selection failed")
                    return ()
                outcomes = []
                for task in due:
                    if self._stop.is_set():
                        break
                    try:
                        reserved = await asyncio.to_thread(self._reserve, task)
                    except Exception:
                        _sync_logger.warning("Google Calendar sync worker reservation failed")
                        continue
                    if reserved is not None:
                        outcomes.append(await self._attempt(reserved))
                if outcomes:
                    _sync_logger.info("Google Calendar sync worker outcomes=%s", tuple(outcomes))
                return tuple(outcomes)
            finally:
                self._active_cycle = None


def _loading_error(error):
    if isinstance(error, GoogleOAuthRevokedCredentials):
        return 'reauthorization_required'
    if isinstance(error, GoogleOAuthTransientError):
        return 'provider_unavailable'
    return 'provider_invalid'


def _normalize_loading_events(raw, start, end, *, retain_moved=False):
    seen, skipped = {}, 0
    for item in raw:
        event = normalize_google_event(item, start, end, retain_moved=retain_moved)
        if event is None:
            skipped += 1
            continue
        key, _ = queries.occurrence_identity(event['id'], series_id=event['series_id'],
            original_start_type=event['original_type'], original_start=event['original_start'])
        previous = seen.setdefault(key, event)
        if previous != event:
            raise GoogleOAuthProtocolError()
    return list(seen.items()), skipped


def google_loading_window(timestamp):
    """Owner-approved P2: twelve calendar months, half-open, leap-day clamp."""
    from datetime import datetime, time
    import calendar
    from zoneinfo import ZoneInfo
    if type(timestamp) is not int:
        raise GoogleOAuthProtocolError()
    zone = ZoneInfo('Asia/Tashkent')
    try:
        today = datetime.fromtimestamp(timestamp, zone).date()
        end = today.replace(year=today.year + 1,
                            day=min(today.day, calendar.monthrange(today.year + 1, today.month)[1]))
        return datetime.combine(today, time.min, zone), datetime.combine(end, time.min, zone)
    except (ValueError, OverflowError, OSError):
        raise GoogleOAuthProtocolError() from None


def _google_point(value):
    """Strict date or RFC3339 point. Ambiguous/nonexistent local times fail closed."""
    from datetime import date, datetime, timezone
    import re
    from zoneinfo import ZoneInfo, ZoneInfoNotFoundError
    if not isinstance(value, dict) or (('date' in value) == ('dateTime' in value)):
        raise GoogleOAuthProtocolError()
    try:
        if 'date' in value:
            text = value['date']
            if not isinstance(text, str) or not re.fullmatch(r'\d{4}-\d{2}-\d{2}', text):
                raise ValueError()
            return 'date', date.fromisoformat(text)
        text = value['dateTime']
        if not isinstance(text, str) or not re.fullmatch(
                r'\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d{1,6})?(?:Z|[+-]\d{2}:\d{2})?', text):
            raise ValueError()
        point = datetime.fromisoformat(text)
        zone = ZoneInfo(value['timeZone']) if 'timeZone' in value else None
        if point.tzinfo is None:
            if zone is None:
                raise ValueError()
            valid = {point.replace(tzinfo=zone, fold=fold).astimezone(timezone.utc) for fold in (0, 1)
                     if point.replace(tzinfo=zone, fold=fold).astimezone(timezone.utc).astimezone(zone).replace(tzinfo=None) == point}
            if len(valid) != 1:
                raise ValueError()
            point = valid.pop()
        return 'dateTime', point
    except (ValueError, TypeError, KeyError, ZoneInfoNotFoundError, OverflowError):
        raise GoogleOAuthProtocolError() from None


def normalize_google_event(raw, window_start, window_end, *, retain_moved=False):
    """Normalize only import fields. All content stays server-side in candidate JSON."""
    from datetime import datetime, time, timedelta
    import hashlib
    import json
    if not isinstance(raw, dict):
        raise GoogleOAuthProtocolError()
    identifier = raw.get('id')
    series = raw.get('recurringEventId')
    for value in (identifier, series) if series is not None else (identifier,):
        if not isinstance(value, str) or not 1 <= len(value) <= 1024 or any(not 33 <= ord(c) <= 126 for c in value):
            raise GoogleOAuthProtocolError()
    status = raw.get('status', 'confirmed')
    if status not in ('confirmed', 'tentative', 'cancelled'):
        raise GoogleOAuthProtocolError()
    original_type, original = None, None
    if series is not None:
        original_type, original = _google_point(raw.get('originalStartTime'))
        original = original.isoformat()
    elif 'originalStartTime' in raw:
        raise GoogleOAuthProtocolError()
    cancelled = status == 'cancelled'
    snapshot = {key: raw[key] for key in ('id', 'etag', 'status', 'summary', 'description', 'location',
                                        'recurringEventId', 'originalStartTime', 'start', 'end') if key in raw}
    # Rebuild temporal objects from a field allowlist (not arbitrary nested provider data).
    for field in ('start', 'end', 'originalStartTime'):
        if field in snapshot:
            if not isinstance(snapshot[field], dict):
                raise GoogleOAuthProtocolError()
            snapshot[field] = {k: snapshot[field][k] for k in ('date', 'dateTime', 'timeZone') if k in snapshot[field]}
    for field, limit in (('summary', 1024), ('description', 32768), ('location', 4096), ('etag', 1024)):
        if field in snapshot and (not isinstance(snapshot[field], str) or len(snapshot[field]) > limit):
            raise GoogleOAuthProtocolError()
    draft = None
    if not cancelled:
        if raw.get('recurrence') or raw.get('endTimeUnspecified'):
            raise GoogleOAuthProtocolError()
        kind, start = _google_point(raw.get('start'))
        end_kind, end = _google_point(raw.get('end'))
        if kind != end_kind or end <= start:
            raise GoogleOAuthProtocolError()
        zone = window_start.tzinfo
        if kind == 'date':
            included = start < window_end.date() and end > window_start.date()
            start_date, end_date = start, end - timedelta(days=1)
            start_time = end_time = None
            manual = False
        else:
            start, end = start.astimezone(zone), end.astimezone(zone)
            included = start < window_end and end > window_start
            start_date, end_date = start.date(), (end - timedelta(microseconds=1)).date()
            start_time, end_time = start.strftime('%H:%M'), end.strftime('%H:%M')
            manual = start.date() != end.date() or bool(start.second or start.microsecond or end.second or end.microsecond)
        if not included and not retain_moved:
            return None
        draft = {'title': raw.get('summary', ''), 'city': raw.get('location', ''), 'notes': raw.get('description', ''),
                 'startDate': start_date.isoformat(), 'endDate': end_date.isoformat(),
                 'startTime': start_time, 'endTime': end_time, 'status': 'reserved', 'paymentStatus': 'unpaid',
                 'requiresManualCorrection': manual}
        snapshot['normalized'] = dict(draft, allDay=kind == 'date', timezone='Asia/Tashkent')
    canonical = json.dumps(snapshot, sort_keys=True, separators=(',', ':'), ensure_ascii=True, allow_nan=False)
    revision = ('cancelled:' if cancelled else 'sha256:') + hashlib.sha256(canonical.encode()).hexdigest()
    return {'id': identifier, 'series_id': series, 'original_type': original_type, 'original_start': original,
            'revision': revision, 'cancelled': cancelled, 'snapshot': snapshot, 'draft': draft,
            **({'outside_window': True} if not cancelled and not included else {})}


_GOOGLE_DRAFT_FIELDS = ('title', 'city', 'notes', 'startDate', 'endDate', 'startTime', 'endTime', 'status', 'paymentStatus')


def _candidate_integer(value, *, zero=False):
    import re
    if isinstance(value, str) and re.fullmatch(r'0|[1-9][0-9]{0,18}', value):
        value = int(value)
    if type(value) is not int or not (0 if zero else 1) <= value <= 2**63 - 1:
        raise ValueError('Invalid candidate selector')
    return value


def _candidate_rate(value):
    import re
    if value is None:
        return None
    if not isinstance(value, str) or not re.fullmatch(r'0|[1-9][0-9]{0,18}', value) or int(value) > 2**63 - 1:
        raise ValueError('Invalid daily rate')
    return int(value)


def _validated_google_draft(value):
    from datetime import date
    import re
    from services.tour_service import _validate_times
    if not isinstance(value, dict) or set(value) != set(_GOOGLE_DRAFT_FIELDS):
        raise ValueError('Invalid draft fields')
    for field, maximum in (('title', 1024), ('city', 4096), ('notes', 32768)):
        if not isinstance(value[field], str) or len(value[field]) > maximum:
            raise ValueError('Invalid draft text')
    if not value['title'].strip():
        raise ValueError('Title required')
    dates = []
    for field in ('startDate', 'endDate'):
        text = value[field]
        if not isinstance(text, str) or not re.fullmatch(r'[0-9]{4}-[0-9]{2}-[0-9]{2}', text):
            raise ValueError('Invalid date')
        dates.append(date.fromisoformat(text))
    if dates[1] < dates[0]:
        raise ValueError('Invalid interval')
    for field in ('startTime', 'endTime'):
        text = value[field]
        if text is not None and (not isinstance(text, str) or not re.fullmatch(r'(?:[01][0-9]|2[0-3]):[0-5][0-9]', text)):
            raise ValueError('Invalid time')
    _validate_times(value['startTime'], value['endTime'])
    if value['status'] not in ('reserved', 'confirmed') or value['paymentStatus'] not in ('unpaid', 'paid'):
        raise ValueError('Invalid draft status')
    return dict(value), (dates[1] - dates[0]).days + 1


def _candidate_version(row, generation):
    import hashlib
    import json
    values = [generation, row['candidate_id'], row['disposition'], row['source_revision'],
              row['source_snapshot'], row['draft_content'], row['daily_rate'], row['rate_explicit']]
    return hashlib.sha256(json.dumps(values, ensure_ascii=True, separators=(',', ':')).encode()).hexdigest()


def _candidate_dto(row, generation, *, detail=False):
    import json
    removed = row['disposition'] == 'source_removed'
    try:
        snapshot = json.loads(row['source_snapshot']) if row['source_snapshot'] else {}
        raw_draft = json.loads(row['draft_content']) if row['draft_content'] else {}
    except (ValueError, TypeError):
        raise GoogleCalendarCandidateStale() from None
    if not isinstance(snapshot, dict) or not isinstance(raw_draft, dict):
        raise GoogleCalendarCandidateStale()
    if not removed and row['draft_generation'] != generation:
        raise GoogleCalendarCandidateStale()
    defaults = dict(title='', city='', notes='', startDate='', endDate='', startTime=None, endTime=None, status='reserved', paymentStatus='unpaid')
    draft = {k: raw_draft.get(k, defaults[k]) for k in _GOOGLE_DRAFT_FIELDS}
    for key in draft:
        if not isinstance(draft[key], str) and not (key in ('startTime', 'endTime') and draft[key] is None):
            draft[key] = defaults[key]
    changed = (snapshot['draftSourceRevision'] != row['source_revision']) if 'draftSourceRevision' in snapshot else None
    correction = False
    days = None
    if not removed:
        try:
            _, days = _validated_google_draft(draft)
        except (ValueError, TypeError):
            correction = True
        correction = correction or (bool(snapshot.get('normalized', {}).get('requiresManualCorrection'))
                                    and snapshot.get('intervalReviewedRevision') != row['source_revision'])
    rate = str(row['daily_rate']) if row['rate_explicit'] else None
    result = {'id': str(row['candidate_id']), 'generation': generation, 'version': _candidate_version(row, generation),
              'state': 'source_removed' if removed else 'candidate', 'sourceLabel': 'Google Calendar',
              'title': None if removed else draft['title'], 'startDate': None if removed else draft['startDate'],
              'endDate': None if removed else draft['endDate'], 'dailyRate': None if removed else rate,
              'sourceChanged': changed if not removed else False, 'requiresCorrection': correction,
              'estimatedTotal': str(int(rate) * days) if rate is not None and days is not None and not correction else None}
    if detail:
        source = snapshot.get('normalized')
        result['draft'] = None if removed else draft
        result['source'] = ({k: source.get(k) if isinstance(source.get(k), str) or source.get(k) is None else None for k in _GOOGLE_DRAFT_FIELDS} if source and not removed else None)
        result['sourceInterval'] = ({k: {f: snapshot[k][f] for f in ('date', 'dateTime', 'timeZone') if isinstance(snapshot[k].get(f), str)}
                                     for k in ('start', 'end') if isinstance(snapshot.get(k), dict)} if not removed else None)
    return result
