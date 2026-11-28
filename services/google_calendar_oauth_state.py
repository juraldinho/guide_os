"""GC3b1 durable state/PKCE only. No provider, routes, or runtime wiring.

The initiator binding is a trusted backend session digest, never a bearer token.
Callback consumption resolves that binding from opaque state. Finalization MUST
recheck assert_current in the transaction writing the verified connection.
"""
from __future__ import annotations

import base64
from collections.abc import Callable
from dataclasses import dataclass, field
import hashlib
import json
import re
import secrets
import sqlite3
import time

from cryptography.exceptions import InvalidTag, UnsupportedAlgorithm
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from database.db import run_write_with_retry
from database import google_calendar_queries as queries
from services.google_calendar_settings import GoogleCalendarSettings, KEY_VERSION

ATTEMPT_TTL_SECONDS = 600
_MAGIC = b'GP\x01'  # Purpose separation from GC3a credential envelope b'GC\x01'.
_MAX_ENVELOPE = 512
_URLSAFE_43 = re.compile(r'[A-Za-z0-9_-]{43}\Z')


class GoogleCalendarOAuthStateError(ValueError):
    """Single sanitized error: no state, verifier, owner, or underlying details."""


def _fail():
    raise GoogleCalendarOAuthStateError('Google Calendar authorization attempt unavailable')


def _owner_binding(owner: int, session_binding: bytes):
    if (type(owner) is not int or not 0 < owner <= 2**63 - 1
            or type(session_binding) is not bytes or len(session_binding) != 32):
        _fail()


def _urlsafe(value: bytes) -> str:
    return base64.urlsafe_b64encode(value).rstrip(b'=').decode('ascii')


def _state_digest(state: str) -> bytes:
    if not isinstance(state, str) or not _URLSAFE_43.fullmatch(state):
        _fail()
    raw = base64.b64decode(state + '=', altchars=b'-_', validate=True)
    if _urlsafe(raw) != state:
        _fail()
    return hashlib.sha256(state.encode('ascii')).digest()


@dataclass(frozen=True, repr=False)
class IssuedOAuthAttempt:
    state: str
    code_challenge: str
    expires_at: int
    code_challenge_method: str = field(default='S256', init=False)

    def __repr__(self):
        return 'IssuedOAuthAttempt(<redacted>)'


@dataclass(frozen=True, repr=False)
class ConsumedOAuthAttempt:
    owner_user_id: int
    environment: str
    session_binding: bytes
    state_digest: bytes
    guard_epoch: int
    redirect_uri: str
    client_binding: bytes
    expires_at: int
    verifier: str

    def __repr__(self):
        return 'ConsumedOAuthAttempt(<redacted>)'


def _aad(row: dict, header: bytes, key_version: str) -> bytes:
    return header + json.dumps([
        'guide-os-google-oauth-pkce', 1, row['environment'], row['user_id'],
        row['state_digest'].hex(), row['session_binding'].hex(), row['guard_epoch'],
        row['redirect_uri'], row['client_binding'].hex(), row['created_at'],
        row['expires_at'], key_version,
    ], ensure_ascii=True, separators=(',', ':')).encode('ascii')


class GoogleCalendarOAuthStateService:
    def __init__(self, settings: GoogleCalendarSettings,
                 *, clock: Callable[[], int] | None = None):
        if not isinstance(settings, GoogleCalendarSettings) or (clock is not None and not callable(clock)):
            _fail()
        self._settings = settings
        self._clock = clock if clock is not None else lambda: int(time.time())
        self._keys = dict(settings.keyring)

    def __repr__(self):
        return 'GoogleCalendarOAuthStateService(<redacted>)'

    def _enabled(self):
        if not self._settings.enabled:
            _fail()

    def _now(self):
        now = self._clock()
        if type(now) is not int or not 0 <= now <= 253402300799 - ATTEMPT_TTL_SECONDS:
            _fail()
        return now

    def _client_binding(self):
        try:
            return hashlib.sha256(self._settings.client_id.encode('utf-8')).digest()
        except UnicodeError:
            raise GoogleCalendarOAuthStateError('Google Calendar authorization attempt unavailable') from None

    def _encrypt_verifier(self, row, verifier):
        version = self._settings.active_key_version
        encoded = version.encode('ascii')
        header = _MAGIC + bytes([len(encoded)]) + encoded
        nonce = secrets.token_bytes(12)
        body = AESGCM(self._keys[version]).encrypt(nonce, verifier.encode('ascii'), _aad(row, header, version))
        return header + nonce + body, version

    def _decrypt_verifier(self, row):
        envelope, version = row['verifier_ciphertext'], row['key_version']
        if (type(envelope) is not bytes or not 33 <= len(envelope) <= _MAX_ENVELOPE
                or not envelope.startswith(_MAGIC) or not isinstance(version, str)
                or not KEY_VERSION.fullmatch(version) or version not in self._keys):
            _fail()
        size = envelope[3]
        offset = 4 + size
        if (not 1 <= size <= 32 or len(envelope) < offset + 12 + 16
                or envelope[4:offset].decode('ascii') != version):
            _fail()
        verifier = AESGCM(self._keys[version]).decrypt(
            envelope[offset:offset + 12], envelope[offset + 12:], _aad(row, envelope[:offset], version),
        ).decode('ascii')
        # We generate 32 random octets -> 43 base64url chars, a subset of RFC 7636.
        if not _URLSAFE_43.fullmatch(verifier):
            _fail()
        return verifier

    def issue(self, owner: int, session_binding: bytes) -> IssuedOAuthAttempt:
        """Only the authenticated backend initiator may supply owner/session binding."""
        self._enabled()
        _owner_binding(owner, session_binding)
        now = self._now()
        state, verifier = _urlsafe(secrets.token_bytes(32)), _urlsafe(secrets.token_bytes(32))
        digest = _state_digest(state)
        try:
            def operation(conn):
                epoch = queries.begin_oauth_epoch(conn, owner, self._settings.app_env)
                row = dict(state_digest=digest, user_id=owner, environment=self._settings.app_env,
                           session_binding=session_binding, guard_epoch=epoch,
                           redirect_uri=self._settings.redirect_uri, client_binding=self._client_binding(),
                           created_at=now, expires_at=now + ATTEMPT_TTL_SECONDS)
                ciphertext, version = self._encrypt_verifier(row, verifier)
                queries.insert_oauth_attempt(conn, owner, self._settings.app_env,
                    state_digest=digest, session_binding=session_binding, epoch=epoch,
                    redirect_uri=row['redirect_uri'], client_binding=row['client_binding'],
                    created_at=now, expires_at=row['expires_at'],
                    verifier_ciphertext=ciphertext, key_version=version)
            run_write_with_retry(operation)
        except (sqlite3.Error, queries.GoogleCalendarStorageError, ValueError, TypeError,
                KeyError, UnsupportedAlgorithm):
            raise GoogleCalendarOAuthStateError('Google Calendar authorization attempt unavailable') from None
        return IssuedOAuthAttempt(state, _urlsafe(hashlib.sha256(verifier.encode('ascii')).digest()),
                                  now + ATTEMPT_TTL_SECONDS)

    def consume(self, state: str) -> ConsumedOAuthAttempt:
        """No callback-supplied owner/bearer. Commit single-use claim before returning material.

        Once a pending row is claimed, crypto failure also burns it. Provider failure
        later does not reopen it: the initiator must explicitly start another attempt.
        """
        self._enabled()
        now = self._now()
        try:
            digest = _state_digest(state)
            def operation(conn):
                row = queries.consume_oauth_attempt(conn, self._settings.app_env, digest,
                    self._settings.redirect_uri, self._client_binding(), now)
                if row is None:
                    return None
                try:
                    verifier = self._decrypt_verifier(row)
                except (InvalidTag, UnsupportedAlgorithm, ValueError, TypeError, KeyError, AttributeError):
                    return None  # Claim/wipe still commits; never reopen corrupted attempts.
                return ConsumedOAuthAttempt(row['user_id'], row['environment'], row['session_binding'],
                    row['state_digest'], row['guard_epoch'], row['redirect_uri'], row['client_binding'],
                    row['expires_at'], verifier)
            consumed = run_write_with_retry(operation)
        except (sqlite3.Error, queries.GoogleCalendarStorageError, ValueError, TypeError, KeyError):
            raise GoogleCalendarOAuthStateError('Google Calendar authorization attempt unavailable') from None
        if consumed is None:
            _fail()
        return consumed

    def assert_current(self, conn, attempt: ConsumedOAuthAttempt) -> None:
        """Future provider orchestrator MUST call under its final write transaction.

        This is an in-process receipt, never a client DTO. No connection is created here.
        """
        self._enabled()
        if (not isinstance(attempt, ConsumedOAuthAttempt)
                or attempt.environment != self._settings.app_env
                or attempt.redirect_uri != self._settings.redirect_uri
                or attempt.client_binding != self._client_binding()):
            _fail()
        try:
            current = queries.oauth_attempt_is_current(conn, attempt.owner_user_id, attempt.environment,
                state_digest=attempt.state_digest, session_binding=attempt.session_binding,
                epoch=attempt.guard_epoch, redirect_uri=self._settings.redirect_uri,
                client_binding=self._client_binding(), now=self._now())
        except (sqlite3.Error, queries.GoogleCalendarStorageError, ValueError, TypeError):
            raise GoogleCalendarOAuthStateError('Google Calendar authorization attempt unavailable') from None
        if not current:
            _fail()

    def invalidate(self, owner: int, session_binding: bytes) -> int:
        self._enabled()
        _owner_binding(owner, session_binding)
        try:
            return run_write_with_retry(lambda conn: queries.invalidate_oauth_session(
                conn, owner, self._settings.app_env, session_binding))
        except (sqlite3.Error, queries.GoogleCalendarStorageError):
            raise GoogleCalendarOAuthStateError('Google Calendar authorization attempt unavailable') from None

    def cleanup(self, owner: int, *, limit: int = 100) -> int:
        self._enabled()
        if type(owner) is not int or not 0 < owner <= 2**63 - 1:
            _fail()
        try:
            return run_write_with_retry(lambda conn: queries.cleanup_oauth_attempts(
                conn, owner, self._settings.app_env, self._now(), limit))
        except (sqlite3.Error, queries.GoogleCalendarStorageError, ValueError, TypeError):
            raise GoogleCalendarOAuthStateError('Google Calendar authorization attempt unavailable') from None
