"""Bounded AES-256-GCM credential envelopes, no storage/runtime side effects.

Generation is NOT cryptographic context: callers must still use GC2 generation
checks in guarded write transactions. AEAD authenticates context, not freshness.
"""
from __future__ import annotations

from dataclasses import dataclass, field
import json
import secrets

from cryptography.exceptions import InvalidTag, UnsupportedAlgorithm
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from services.google_calendar_settings import ENVIRONMENTS, KEY_VERSION, GoogleCalendarSettings

_MAGIC = b'GC\x01'
_NONCE_SIZE = 12
MAX_ENVELOPE_BYTES = 20000
_MAX_PLAINTEXT_BYTES = 18000


class GoogleCalendarCryptoError(ValueError):
    """Sanitized credential/envelope failure without cryptography internals."""


def _invalid():
    raise GoogleCalendarCryptoError('Invalid Google Calendar credentials or context')


@dataclass(frozen=True, repr=False)
class CredentialContext:
    environment: str
    owner_user_id: int
    account_key: str

    def __post_init__(self):
        if (not isinstance(self.environment, str) or self.environment not in ENVIRONMENTS
                or type(self.owner_user_id) is not int or not 0 < self.owner_user_id <= 2**63 - 1
                or not isinstance(self.account_key, str) or not self.account_key.strip()
                or len(self.account_key) > 1024 or self.account_key != self.account_key.strip()
                or any(ord(c) < 32 or ord(c) == 127 for c in self.account_key)):
            _invalid()
        try:
            self.account_key.encode('utf-8')
        except UnicodeError:
            raise GoogleCalendarCryptoError('Invalid Google Calendar credentials or context') from None

    def __repr__(self):
        return 'CredentialContext(<redacted>)'


@dataclass(frozen=True, repr=False)
class CredentialPayload:
    access_token: str | None = None
    refresh_token: str | None = None
    expires_at: int | None = None
    token_type: str = 'Bearer'

    def __post_init__(self):
        for value in (self.access_token, self.refresh_token):
            if value is not None and (not isinstance(value, str) or not 1 <= len(value) <= 8192
                    or any(not 33 <= ord(c) <= 126 for c in value)):
                _invalid()
        if (not (self.access_token or self.refresh_token) or self.token_type != 'Bearer'
                or (self.expires_at is not None and (type(self.expires_at) is not int
                    or not 0 <= self.expires_at <= 253402300799 or not self.access_token))):
            _invalid()

    def __repr__(self):
        return 'CredentialPayload(<redacted>)'


@dataclass(frozen=True)
class EncryptedCredentials:
    ciphertext: bytes = field(repr=False)
    key_version: str = field(repr=False)


def _aad(header: bytes, context: CredentialContext, version: str) -> bytes:
    return header + json.dumps(
        ['guide-os-google-credentials', 1, context.environment, context.owner_user_id,
         context.account_key, version], ensure_ascii=True, separators=(',', ':'),
    ).encode('ascii')


def _unique_pairs(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            _invalid()
        result[key] = value
    return result


class GoogleCalendarCredentialCipher:
    def __init__(self, settings: GoogleCalendarSettings):
        if not isinstance(settings, GoogleCalendarSettings) or not settings.enabled:
            _invalid()
        self._environment = settings.app_env
        self._active = settings.active_key_version
        self._keys = dict(settings.keyring)

    def __repr__(self):
        return 'GoogleCalendarCredentialCipher(<redacted>)'

    def _check_context(self, context: CredentialContext):
        if not isinstance(context, CredentialContext) or context.environment != self._environment:
            _invalid()

    def encrypt(self, payload: CredentialPayload, context: CredentialContext) -> EncryptedCredentials:
        self._check_context(context)
        if not isinstance(payload, CredentialPayload):
            _invalid()
        body = json.dumps({
            'access_token': payload.access_token, 'refresh_token': payload.refresh_token,
            'expires_at': payload.expires_at, 'token_type': payload.token_type,
        }, separators=(',', ':')).encode('ascii')
        if len(body) > _MAX_PLAINTEXT_BYTES:
            _invalid()
        version = self._active.encode('ascii')
        header = _MAGIC + bytes([len(version)]) + version
        nonce = secrets.token_bytes(_NONCE_SIZE)
        try:
            encrypted = AESGCM(self._keys[self._active]).encrypt(
                nonce, body, _aad(header, context, self._active))
        except (ValueError, TypeError, OverflowError, UnsupportedAlgorithm):
            raise GoogleCalendarCryptoError('Invalid Google Calendar credentials or context') from None
        return EncryptedCredentials(header + nonce + encrypted, self._active)

    def decrypt(self, ciphertext: bytes, context: CredentialContext, *, key_version: str) -> CredentialPayload:
        """key_version must come from the GC2 row; header and authenticated version must match."""
        self._check_context(context)
        try:
            if (type(ciphertext) is not bytes or not 33 <= len(ciphertext) <= MAX_ENVELOPE_BYTES
                    or not ciphertext.startswith(_MAGIC) or not isinstance(key_version, str)
                    or not KEY_VERSION.fullmatch(key_version)):
                _invalid()
            version_size = ciphertext[3]
            if not 1 <= version_size <= 32 or len(ciphertext) < 4 + version_size + _NONCE_SIZE + 16:
                _invalid()
            offset = 4 + version_size
            version = ciphertext[4:offset].decode('ascii')
            if version != key_version or version not in self._keys:
                _invalid()
            body = AESGCM(self._keys[version]).decrypt(
                ciphertext[offset:offset + _NONCE_SIZE], ciphertext[offset + _NONCE_SIZE:],
                _aad(ciphertext[:offset], context, version))
            if len(body) > _MAX_PLAINTEXT_BYTES:
                _invalid()
            data = json.loads(body, object_pairs_hook=_unique_pairs)
            if not isinstance(data, dict) or set(data) != {
                    'access_token', 'refresh_token', 'expires_at', 'token_type'}:
                _invalid()
            return CredentialPayload(**data)
        except (InvalidTag, UnsupportedAlgorithm, ValueError, TypeError, UnicodeError, OverflowError, RecursionError):
            raise GoogleCalendarCryptoError('Invalid Google Calendar credentials or context') from None
