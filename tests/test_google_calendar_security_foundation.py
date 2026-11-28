"""Unwired GC3a: ephemeral keys, synthetic credentials, temp SQLite only."""
import base64
from dataclasses import replace
import json
import secrets
import socket

import pytest
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from database import db, google_calendar_queries as storage
from database.queries import register_user
from services.google_calendar_settings import GoogleCalendarSettings, GoogleCalendarSettingsError
from services.google_calendar_crypto import (
    CredentialContext, CredentialPayload, GoogleCalendarCredentialCipher,
    GoogleCalendarCryptoError, MAX_ENVELOPE_BYTES,
)


@pytest.fixture(autouse=True)
def no_network(monkeypatch):
    def forbidden(*args, **kwargs):
        raise AssertionError('GC3a must not use network')
    monkeypatch.setattr(socket, 'socket', forbidden)
    monkeypatch.setattr(socket, 'getaddrinfo', forbidden)


def settings(*, active='old', keys=None, environment='staging'):
    keys = keys if keys is not None else (('old', secrets.token_bytes(32)),)
    return GoogleCalendarSettings(True, environment, 'synthetic-client', 'synthetic-secret',
                                  'https://staging.example.invalid/google/callback', active, keys)


def environment():
    return {
        'GOOGLE_CALENDAR_INTEGRATION_ENABLED': 'true', 'APP_ENV': 'staging',
        'GOOGLE_CALENDAR_CLIENT_ID': 'synthetic-client',
        'GOOGLE_CALENDAR_CLIENT_SECRET': 'synthetic-secret',
        'GOOGLE_CALENDAR_REDIRECT_URI': 'https://staging.example.invalid/google/callback',
        'GOOGLE_CALENDAR_ENCRYPTION_ACTIVE_KEY_VERSION': 'old',
        'GOOGLE_CALENDAR_ENCRYPTION_KEYRING': json.dumps({
            'old': base64.b64encode(secrets.token_bytes(32)).decode('ascii')}),
    }


def payload():
    return CredentialPayload('synthetic-access', 'synthetic-refresh', 1800000000)


def context():
    return CredentialContext('staging', 101, 'opaque-account')


def test_default_off_explicit_loading(monkeypatch):
    monkeypatch.setenv('GOOGLE_CALENDAR_INTEGRATION_ENABLED', 'invalid-unused')
    assert GoogleCalendarSettings() == GoogleCalendarSettings.from_env({})
    assert not GoogleCalendarSettings.from_env({'APP_ENV': 'staging'}).enabled
    assert not GoogleCalendarSettings.from_env({'GOOGLE_CALENDAR_INTEGRATION_ENABLED': 'false'}).enabled
    with pytest.raises(GoogleCalendarCryptoError):
        GoogleCalendarCredentialCipher(GoogleCalendarSettings())
    with pytest.raises(GoogleCalendarSettingsError):
        GoogleCalendarSettings.from_env()


@pytest.mark.parametrize('name', [
    'APP_ENV', 'GOOGLE_CALENDAR_CLIENT_ID', 'GOOGLE_CALENDAR_CLIENT_SECRET',
    'GOOGLE_CALENDAR_REDIRECT_URI', 'GOOGLE_CALENDAR_ENCRYPTION_ACTIVE_KEY_VERSION',
    'GOOGLE_CALENDAR_ENCRYPTION_KEYRING',
])
def test_enabled_missing_required(name):
    values = environment()
    values.pop(name)
    with pytest.raises(GoogleCalendarSettingsError):
        GoogleCalendarSettings.from_env(values)


@pytest.mark.parametrize('flag', ['', 'maybe', '2', True, None])
def test_invalid_explicit_flags(flag):
    with pytest.raises(GoogleCalendarSettingsError):
        GoogleCalendarSettings.from_env({'GOOGLE_CALENDAR_INTEGRATION_ENABLED': flag})


@pytest.mark.parametrize('uri', [
    'http://app.example.invalid/callback', 'http://localhost:8000/callback',
    'https://user:password@app.example.invalid/callback',
    'https://app.example.invalid/callback?secret=value',
    'https://app.example.invalid/callback#fragment', 'https://app.example.invalid/callback?',
    'https://app.example.invalid/callback#', 'https://app.example.invalid',
    'https://app.example.invalid:99999/callback', 'https://app.example.invalid:/callback',
    'https://app.example.invalid/\ncallback', 'https://app.example.invalid/%63allback',
    'https://app.example.invalid\\@other.invalid/callback',
    '//app.example.invalid/callback', 'https://-bad.invalid/callback',
    'https://app..invalid/callback', 'https://localhost/callback',
])
def test_bad_staging_redirects(uri):
    with pytest.raises(GoogleCalendarSettingsError):
        replace(settings(), redirect_uri=uri)


@pytest.mark.parametrize('env', ['development', 'test'])
@pytest.mark.parametrize('uri', ['http://localhost:8000/callback',
                                'http://127.0.0.1:8000/callback',
                                'http://[::1]:8000/callback'])
def test_narrow_local_http_exception(env, uri):
    assert replace(settings(), app_env=env, redirect_uri=uri).enabled


@pytest.mark.parametrize('uri', ['http://localhost/callback',
    'http://127.0.0.2:8000/callback', 'http://app.example.invalid:8000/callback'])
def test_local_http_rejects_other_hosts_or_missing_port(uri):
    with pytest.raises(GoogleCalendarSettingsError):
        replace(settings(), app_env='test', redirect_uri=uri)


def test_production_redirect_and_environment_isolation():
    with pytest.raises(GoogleCalendarSettingsError):
        replace(settings(), app_env='production', redirect_uri='http://localhost:8000/callback')
    values = environment()
    values['GOOGLE_CALENDAR_CLIENT_SECRET'] = ''
    values['PRODUCTION_GOOGLE_CALENDAR_CLIENT_SECRET'] = 'synthetic-unrelated'
    with pytest.raises(GoogleCalendarSettingsError):
        GoogleCalendarSettings.from_env(values)
    for bad in ['unknown', '', None, []]:
        with pytest.raises(GoogleCalendarSettingsError):
            replace(settings(), app_env=bad)


@pytest.mark.parametrize('keyring', ['[]', 'null', '{', '{"old":"bad"}',
                                    '{"old":"' + 'A' * 44 + '"}', ' ' * 8193])
def test_bad_keyring_encoding(keyring):
    values = environment()
    values['GOOGLE_CALENDAR_ENCRYPTION_KEYRING'] = keyring
    with pytest.raises(GoogleCalendarSettingsError):
        GoogleCalendarSettings.from_env(values)


@pytest.mark.parametrize('size', [16, 24, 31, 33])
def test_invalid_key_lengths(size):
    values = environment()
    values['GOOGLE_CALENDAR_ENCRYPTION_KEYRING'] = json.dumps({
        'old': base64.b64encode(secrets.token_bytes(size)).decode('ascii')})
    with pytest.raises(GoogleCalendarSettingsError):
        GoogleCalendarSettings.from_env(values)


def test_valid_keyring_duplicate_and_unknown_versions():
    values = environment()
    assert GoogleCalendarSettings.from_env(values).enabled
    encoded = json.loads(values['GOOGLE_CALENDAR_ENCRYPTION_KEYRING'])['old']
    values['GOOGLE_CALENDAR_ENCRYPTION_KEYRING'] = '{"old":' + json.dumps(encoded) + ',"old":' + json.dumps(encoded) + '}'
    with pytest.raises(GoogleCalendarSettingsError):
        GoogleCalendarSettings.from_env(values)
    with pytest.raises(GoogleCalendarSettingsError):
        settings(active='unknown')
    key = secrets.token_bytes(32)
    with pytest.raises(GoogleCalendarSettingsError):
        settings(keys=(('old', key), ('old', key)))
    with pytest.raises(GoogleCalendarSettingsError):
        settings(active='invalid/version', keys=(('invalid/version', key),))
    with pytest.raises(GoogleCalendarSettingsError):
        settings(keys=tuple((f'key{i}', key) for i in range(9)), active='key0')


def test_secret_safe_repr_errors_and_no_logs(caplog):
    values = environment()
    cfg = GoogleCalendarSettings.from_env(values)
    cipher = GoogleCalendarCredentialCipher(cfg)
    result = cipher.encrypt(payload(), context())
    representations = repr(cfg) + repr(cipher) + repr(result) + repr(payload()) + repr(context())
    assert 'synthetic-secret' not in representations
    assert 'synthetic-access' not in representations
    assert 'opaque-account' not in representations
    assert all(base64.b64encode(key).decode() not in representations for _, key in cfg.keyring)
    with pytest.raises(GoogleCalendarCryptoError) as error:
        cipher.decrypt(b'synthetic-private-input', context(), key_version='old')
    assert str(error.value) == 'Invalid Google Calendar credentials or context'
    assert error.value.__suppress_context__
    values['GOOGLE_CALENDAR_CLIENT_SECRET'] = 'synthetic-secret\ninvalid'
    with pytest.raises(GoogleCalendarSettingsError) as error:
        GoogleCalendarSettings.from_env(values)
    assert str(error.value) == 'Invalid Google Calendar configuration'
    assert caplog.text == ''


def test_round_trip_fresh_nonce_and_rotation():
    key_old, key_new = secrets.token_bytes(32), secrets.token_bytes(32)
    old = GoogleCalendarCredentialCipher(settings(keys=(('old', key_old),)))
    rotated = GoogleCalendarCredentialCipher(settings(active='new', keys=(('old', key_old), ('new', key_new))))
    first = old.encrypt(payload(), context())
    second = old.encrypt(payload(), context())
    assert first.ciphertext != second.ciphertext
    assert rotated.decrypt(first.ciphertext, context(), key_version=first.key_version) == payload()
    new = rotated.encrypt(payload(), context())
    assert new.key_version == 'new'
    assert rotated.decrypt(new.ciphertext, context(), key_version='new') == payload()
    retired = GoogleCalendarCredentialCipher(settings(active='new', keys=(('new', key_new),)))
    with pytest.raises(GoogleCalendarCryptoError):
        retired.decrypt(first.ciphertext, context(), key_version='old')


@pytest.mark.parametrize('changed', [CredentialContext('staging', 202, 'opaque-account'),
    CredentialContext('staging', 101, 'other-account'), CredentialContext('production', 101, 'opaque-account')])
def test_wrong_context(changed):
    cfg = settings()
    encrypted = GoogleCalendarCredentialCipher(cfg).encrypt(payload(), context())
    # Same material in another environment still cannot authenticate old context.
    cipher = GoogleCalendarCredentialCipher(replace(cfg, app_env=changed.environment))
    with pytest.raises(GoogleCalendarCryptoError):
        cipher.decrypt(encrypted.ciphertext, changed, key_version=encrypted.key_version)


@pytest.mark.parametrize('args', [('staging', True, 'account'), ('staging', 0, 'account'),
    ('unknown', 101, 'account'), ('staging', 101, ''), ('staging', 101, ' account'),
    ('staging', 101, '\naccount'), ('staging', 101, 'a' * 1025)])
def test_bad_context(args):
    with pytest.raises(GoogleCalendarCryptoError):
        CredentialContext(*args)


def test_wrong_version_even_if_same_key_material():
    key = secrets.token_bytes(32)
    cipher = GoogleCalendarCredentialCipher(settings(keys=(('old', key), ('new', key))))
    encrypted = cipher.encrypt(payload(), context())
    with pytest.raises(GoogleCalendarCryptoError):
        cipher.decrypt(encrypted.ciphertext, context(), key_version='new')
    # Rename header and row version together: version is also authenticated AAD.
    renamed = encrypted.ciphertext[:4] + b'new' + encrypted.ciphertext[7:]
    with pytest.raises(GoogleCalendarCryptoError):
        cipher.decrypt(renamed, context(), key_version='new')


def test_corrupt_envelopes():
    cipher = GoogleCalendarCredentialCipher(settings())
    envelope = cipher.encrypt(payload(), context()).ciphertext
    corruptions = [b'', b'garbage', envelope[:20], envelope[:-1],
        envelope + b'x', envelope[:2] + b'\x02' + envelope[3:],
        envelope[:3] + b'\xff' + envelope[4:],
        envelope[:-1] + bytes([envelope[-1] ^ 1]),
        b'x' * (MAX_ENVELOPE_BYTES + 1), 'not-bytes', bytearray(envelope)]
    for broken in corruptions:
        with pytest.raises(GoogleCalendarCryptoError):
            cipher.decrypt(broken, context(), key_version='old')
    with pytest.raises(GoogleCalendarCryptoError):
        cipher.decrypt(envelope, context(), key_version='unknown')


@pytest.mark.parametrize('kwargs', [dict(), dict(access_token=''), dict(access_token='with space'),
    dict(access_token='a' * 8193), dict(access_token=True), dict(access_token='synthetic', expires_at=True),
    dict(refresh_token='synthetic', expires_at=10), dict(access_token='synthetic', expires_at=-1),
    dict(access_token='synthetic', token_type='Other'), dict(access_token='synthetic', expires_at=1.5)])
def test_bad_payload(kwargs):
    with pytest.raises(GoogleCalendarCryptoError):
        CredentialPayload(**kwargs)


def test_authenticated_but_invalid_payload_rejected():
    cfg = settings()
    cipher = GoogleCalendarCredentialCipher(cfg)
    valid = cipher.encrypt(payload(), context()).ciphertext
    header = valid[:7]
    aad = header + json.dumps(['guide-os-google-credentials', 1, 'staging', 101,
        'opaque-account', 'old'], separators=(',', ':')).encode('ascii')
    for body in [b'[]', b'not-json', b'{"access_token":"synthetic","unknown":true}',
                 b'{"access_token":"a","access_token":"b"}', b'x' * 18001]:
        nonce = secrets.token_bytes(12)
        envelope = header + nonce + AESGCM(cfg.keyring[0][1]).encrypt(nonce, body, aad)
        with pytest.raises(GoogleCalendarCryptoError):
            cipher.decrypt(envelope, context(), key_version='old')


def test_gc2_storage_round_trip_and_rollback():
    register_user(101)
    cipher = GoogleCalendarCredentialCipher(settings())
    encrypted = cipher.encrypt(payload(), context())
    generation = db.run_write_with_retry(lambda c: storage.create_connection(c, 101, 'opaque-account'))
    db.run_write_with_retry(lambda c: storage.store_credentials(c, 101, 'opaque-account', generation,
        encrypted.ciphertext, encrypted.key_version))
    with db.get_db_connection() as conn:
        row = storage.get_credentials(conn, 101, 'opaque-account')
        assert cipher.decrypt(row['ciphertext'], context(), key_version=row['key_version']) == payload()
        conn.execute('BEGIN IMMEDIATE')
        replacement = cipher.encrypt(CredentialPayload(refresh_token='synthetic-replacement'), context())
        storage.store_credentials(conn, 101, 'opaque-account', generation,
                                  replacement.ciphertext, replacement.key_version)
        conn.rollback()
        row = storage.get_credentials(conn, 101, 'opaque-account')
        assert cipher.decrypt(row['ciphertext'], context(), key_version=row['key_version']) == payload()
    new_generation = db.run_write_with_retry(lambda c: storage.reconnect(c, 101, 'opaque-account', generation))
    assert new_generation != generation
    with pytest.raises(storage.GoogleCalendarStorageError):
        db.run_write_with_retry(lambda c: storage.store_credentials(c, 101, 'opaque-account', generation,
            encrypted.ciphertext, encrypted.key_version))


@pytest.mark.parametrize('name,value', [
    ('APP_ENV', 'invalid-env'), ('APP_ENV', None),
    ('GOOGLE_CALENDAR_ENCRYPTION_KEYRING', 'invalid-json'),
    ('GOOGLE_CALENDAR_ENCRYPTION_ACTIVE_KEY_VERSION', 'unknown'),
    ('GOOGLE_CALENDAR_REDIRECT_URI', 'http://production.example.invalid/callback'),
    ('GOOGLE_CALENDAR_CLIENT_SECRET', 'synthetic-secret\ninvalid'),
])
def test_disabled_still_rejects_explicit_malformed_configuration(name, value):
    with pytest.raises(GoogleCalendarSettingsError):
        GoogleCalendarSettings.from_env({name: value})


def test_wrong_material_missing_context_and_ambiguous_looking_accounts():
    cfg = settings()
    cipher = GoogleCalendarCredentialCipher(cfg)
    encrypted = cipher.encrypt(payload(), context())
    other = GoogleCalendarCredentialCipher(settings())
    with pytest.raises(GoogleCalendarCryptoError):
        other.decrypt(encrypted.ciphertext, context(), key_version='old')
    for missing in [None, {}, 'staging:101:opaque-account']:
        with pytest.raises(GoogleCalendarCryptoError):
            cipher.encrypt(payload(), missing)
        with pytest.raises(GoogleCalendarCryptoError):
            cipher.decrypt(encrypted.ciphertext, missing, key_version='old')
    weird = CredentialContext('staging', 101, 'account",101,"other')
    encrypted = cipher.encrypt(payload(), weird)
    with pytest.raises(GoogleCalendarCryptoError):
        cipher.decrypt(encrypted.ciphertext, context(), key_version='old')


def test_storage_version_mismatch_rejected():
    register_user(101)
    key = secrets.token_bytes(32)
    cipher = GoogleCalendarCredentialCipher(settings(keys=(('old', key), ('new', key))))
    encrypted = cipher.encrypt(payload(), context())
    generation = db.run_write_with_retry(lambda c: storage.create_connection(c, 101, 'opaque-account'))
    # Raw GC2 storage is intentionally opaque; crypto boundary must reject a mismatched row.
    db.run_write_with_retry(lambda c: storage.store_credentials(c, 101, 'opaque-account', generation,
        encrypted.ciphertext, 'new'))
    with db.get_db_connection() as conn:
        row = storage.get_credentials(conn, 101, 'opaque-account')
        with pytest.raises(GoogleCalendarCryptoError):
            cipher.decrypt(row['ciphertext'], context(), key_version=row['key_version'])
