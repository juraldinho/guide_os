"""Explicit, default-off GC3a configuration. No loading at module import time."""
from __future__ import annotations

import base64
import binascii
from collections.abc import Mapping
from dataclasses import dataclass, field
import json
import os
import re
from urllib.parse import urlsplit

ENVIRONMENTS = frozenset({'development', 'test', 'staging', 'production'})
KEY_VERSION = re.compile(r'[A-Za-z0-9_-]{1,32}\Z')
_MAX_KEYRING_JSON = 8192


class GoogleCalendarSettingsError(ValueError):
    """Sanitized configuration failure; never includes supplied values."""


def _invalid() -> None:
    raise GoogleCalendarSettingsError('Invalid Google Calendar configuration')


def _pairs(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            _invalid()
        result[key] = value
    return result


def _redirect_valid(uri: str, environment: str | None) -> bool:
    if (not isinstance(uri, str) or len(uri) > 2048 or not uri.isascii()
            or any(ord(c) <= 32 or ord(c) == 127 for c in uri)
            or '\\' in uri or '%' in uri or '?' in uri or '#' in uri):
        return False
    try:
        parts = urlsplit(uri)
        port = parts.port
        host = parts.hostname
    except ValueError:
        return False
    if (not host or parts.username is not None or parts.password is not None
            or parts.query or parts.fragment or not parts.path.startswith('/')
            or (port is not None and not 1 <= port <= 65535)):
        return False
    loopback = host in {'localhost', '127.0.0.1', '::1'}
    if parts.scheme == 'http':
        return environment in {'development', 'test'} and loopback and port is not None
    if parts.scheme != 'https' or (loopback and environment in {'staging', 'production'}):
        return False
    # Conservative ASCII hostname / IP structure, without DNS lookup.
    if host == '::1':
        return True
    return (len(host) <= 253 and not parts.netloc.endswith(':')
            and all(re.fullmatch(r'[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?', label)
                    for label in host.split('.')))


@dataclass(frozen=True)
class GoogleCalendarSettings:
    enabled: bool = False
    app_env: str | None = None
    client_id: str = field(default='', repr=False)
    client_secret: str = field(default='', repr=False)
    redirect_uri: str = field(default='', repr=False)
    active_key_version: str = field(default='', repr=False)
    keyring: tuple[tuple[str, bytes], ...] = field(default=(), repr=False)

    def __post_init__(self):
        if type(self.enabled) is not bool:
            _invalid()
        if self.app_env is not None and (not isinstance(self.app_env, str)
                                         or self.app_env not in ENVIRONMENTS):
            _invalid()
        for value in (self.client_id, self.client_secret, self.redirect_uri, self.active_key_version):
            if (not isinstance(value, str) or len(value) > 4096
                    or any(ord(c) < 32 or ord(c) == 127 for c in value)
                    or (value and value != value.strip())):
                _invalid()
        if self.redirect_uri and not _redirect_valid(self.redirect_uri, self.app_env):
            _invalid()
        if type(self.keyring) is not tuple or len(self.keyring) > 8:
            _invalid()
        seen = set()
        for item in self.keyring:
            if type(item) is not tuple or len(item) != 2:
                _invalid()
            version, key = item
            if (not isinstance(version, str) or not KEY_VERSION.fullmatch(version)
                    or version in seen or type(key) is not bytes or len(key) != 32):
                _invalid()
            seen.add(version)
        if self.active_key_version and self.active_key_version not in seen:
            _invalid()
        if self.keyring and not self.active_key_version:
            _invalid()
        if self.enabled and not all((self.app_env, self.client_id, self.client_secret,
                                     self.redirect_uri, self.active_key_version, self.keyring)):
            _invalid()

    @classmethod
    def from_env(cls, values: Mapping[str, str] | None = None) -> GoogleCalendarSettings:
        values = os.environ if values is None else values
        if 'APP_ENV' in values and (not isinstance(values['APP_ENV'], str)
                                    or values['APP_ENV'] not in ENVIRONMENTS):
            _invalid()
        raw_flag = values.get('GOOGLE_CALENDAR_INTEGRATION_ENABLED', 'false')
        if not isinstance(raw_flag, str):
            _invalid()
        flag = raw_flag.strip().lower()
        if flag not in {'true', '1', 'yes', 'on', 'false', '0', 'no', 'off'}:
            _invalid()
        raw_keys = values.get('GOOGLE_CALENDAR_ENCRYPTION_KEYRING', '{}')
        if not isinstance(raw_keys, str) or len(raw_keys) > _MAX_KEYRING_JSON:
            _invalid()
        try:
            encoded = json.loads(raw_keys, object_pairs_hook=_pairs)
            if not isinstance(encoded, dict):
                _invalid()
            keys = []
            for version, value in encoded.items():
                if not isinstance(value, str) or len(value) != 44:
                    _invalid()
                key = base64.b64decode(value, validate=True)
                if base64.b64encode(key).decode('ascii') != value:
                    _invalid()
                keys.append((version, key))
        except (ValueError, TypeError, binascii.Error, RecursionError):
            raise GoogleCalendarSettingsError('Invalid Google Calendar configuration') from None
        return cls(
            enabled=flag in {'true', '1', 'yes', 'on'},
            app_env=values.get('APP_ENV'),
            client_id=values.get('GOOGLE_CALENDAR_CLIENT_ID', ''),
            client_secret=values.get('GOOGLE_CALENDAR_CLIENT_SECRET', ''),
            redirect_uri=values.get('GOOGLE_CALENDAR_REDIRECT_URI', ''),
            active_key_version=values.get('GOOGLE_CALENDAR_ENCRYPTION_ACTIVE_KEY_VERSION', ''),
            keyring=tuple(keys),
        )
