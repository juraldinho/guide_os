"""GC3b2 provider protocol. Fixed endpoints, no automatic retries or runtime wiring."""
from __future__ import annotations

import asyncio
from dataclasses import dataclass
from datetime import datetime, timedelta
import json
import re
import time
from urllib.parse import urlencode, quote

import aiohttp

from services.google_calendar_crypto import CredentialPayload
from services.google_calendar_settings import GoogleCalendarSettings

AUTHORIZATION_ENDPOINT = 'https://accounts.google.com/o/oauth2/v2/auth'
TOKEN_ENDPOINT = 'https://oauth2.googleapis.com/token'
USERINFO_ENDPOINT = 'https://www.googleapis.com/oauth2/v2/userinfo'
REVOCATION_ENDPOINT = 'https://oauth2.googleapis.com/revoke'
REQUIRED_SCOPES = frozenset({
    'https://www.googleapis.com/auth/calendar.calendarlist.readonly',
    'https://www.googleapis.com/auth/calendar.events.readonly',
    'https://www.googleapis.com/auth/userinfo.profile',
})
MAX_RESPONSE_BYTES = 65536
_TIMEOUT = aiohttp.ClientTimeout(total=15, connect=5, sock_read=10)


class GoogleOAuthError(ValueError):
    """Sanitized errors: construction never incorporates untrusted provider content."""
    message = 'Google Calendar authorization failed'

    def __init__(self):
        super().__init__(self.message)


class GoogleOAuthTransientError(GoogleOAuthError):
    message = 'Google Calendar provider temporarily unavailable'


class GoogleOAuthAuthorizationError(GoogleOAuthError):
    message = 'Google Calendar authorization invalid or denied'


class GoogleOAuthInsufficientGrants(GoogleOAuthError):
    message = 'Google Calendar permissions insufficient'


class GoogleOAuthRevokedCredentials(GoogleOAuthError):
    message = 'Google Calendar reauthorization required'


class GoogleOAuthProtocolError(GoogleOAuthError):
    message = 'Google Calendar provider response invalid'


class GoogleOAuthSyncTokenExpired(GoogleOAuthError):
    message = 'Google Calendar event synchronization requires a full rescan'


def _opaque(value, maximum=8192):
    if (not isinstance(value, str) or not 1 <= len(value) <= maximum
            or any(not 33 <= ord(c) <= 126 for c in value)):
        raise GoogleOAuthProtocolError()
    return value


def _unique(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise GoogleOAuthProtocolError()
        result[key] = value
    return result


@dataclass(frozen=True, repr=False)
class GoogleTokenGrant:
    credentials: CredentialPayload
    granted_scopes: frozenset[str]

    def __repr__(self):
        return 'GoogleTokenGrant(<redacted>)'


@dataclass(frozen=True, repr=False)
class VerifiedGoogleAccount:
    account_key: str

    def __repr__(self):
        return 'VerifiedGoogleAccount(<redacted>)'


@dataclass(frozen=True, repr=False)
class GoogleEventSyncPage:
    items: tuple[dict, ...]
    next_page_token: str | None
    next_sync_token: str | None

    def __repr__(self):
        return 'GoogleEventSyncPage(<redacted>)'


def _event_params(window_start=None, window_end=None):
    params = {'singleEvents': 'true', 'showDeleted': 'true', 'maxResults': '250',
              'timeZone': 'Asia/Tashkent',
              'fields': 'nextPageToken,items(id,etag,status,summary,description,location,start,end,'
                        'recurringEventId,originalStartTime,recurrence,endTimeUnspecified)'}
    if window_start is not None:
        # Padding covers floating all-day dates. The loader applies the exact business window.
        params['timeMin'] = (window_start - timedelta(days=2)).isoformat()
        params['timeMax'] = (window_end + timedelta(days=2)).isoformat()
    return params


class GoogleCalendarOAuthClient:
    def __init__(self, settings: GoogleCalendarSettings, *, transport=None,
                 owns_transport=False, clock=None):
        if (not isinstance(settings, GoogleCalendarSettings) or type(owns_transport) is not bool
                or (clock is not None and not callable(clock))):
            raise GoogleOAuthProtocolError()
        self._settings = settings
        self._transport = transport
        self._owns_transport = transport is None or owns_transport
        self._clock = clock if clock is not None else lambda: int(time.time())
        self._closed = False

    def __repr__(self):
        return 'GoogleCalendarOAuthClient(<redacted>)'

    def configured_for(self, settings):
        return settings == self._settings

    def _enabled(self):
        if self._closed or not self._settings.enabled:
            raise GoogleOAuthAuthorizationError()

    async def __aenter__(self):
        self._enabled()
        return self

    async def __aexit__(self, *args):
        await self.close()

    async def close(self):
        if not self._closed:
            self._closed = True
            if self._owns_transport and self._transport is not None:
                await self._transport.close()

    def authorization_url(self, issued):
        self._enabled()
        # This is an internal GC3b1 result, never caller-selected scopes/endpoints.
        from services.google_calendar_oauth_state import IssuedOAuthAttempt
        if (not isinstance(issued, IssuedOAuthAttempt) or issued.code_challenge_method != 'S256'
                or not re.fullmatch(r'[A-Za-z0-9_-]{43}', issued.state)
                or not re.fullmatch(r'[A-Za-z0-9_-]{43}', issued.code_challenge)):
            raise GoogleOAuthProtocolError()
        return AUTHORIZATION_ENDPOINT + '?' + urlencode({
            'client_id': self._settings.client_id, 'redirect_uri': self._settings.redirect_uri,
            'response_type': 'code', 'scope': ' '.join(sorted(REQUIRED_SCOPES)),
            'state': issued.state, 'code_challenge': issued.code_challenge,
            'code_challenge_method': 'S256', 'access_type': 'offline',
            'prompt': 'consent', 'include_granted_scopes': 'false',
        })

    async def _request(self, operation, *, data=None, token=None, params=None, calendar=None):
        self._enabled()
        endpoints = {'exchange': TOKEN_ENDPOINT, 'refresh': TOKEN_ENDPOINT,
                     'identity': USERINFO_ENDPOINT, 'revoke': REVOCATION_ENDPOINT,
                     'calendars': 'https://www.googleapis.com/calendar/v3/users/me/calendarList'}
        if operation == 'events':
            if _opaque(calendar, 1024) in ('.', '..'):
                raise GoogleOAuthProtocolError()
            endpoints['events'] = ('https://www.googleapis.com/calendar/v3/calendars/'
                                   + quote(_opaque(calendar, 1024), safe='') + '/events')
        if operation not in endpoints:
            raise GoogleOAuthProtocolError()
        response = None
        try:
            if self._transport is None:
                self._transport = aiohttp.ClientSession(timeout=_TIMEOUT, trust_env=False)
            headers = {'Accept': 'application/json'}
            kwargs = dict(headers=headers, allow_redirects=False, timeout=_TIMEOUT)
            if operation in ('identity', 'calendars', 'events'):
                headers['Authorization'] = 'Bearer ' + _opaque(token)
                kwargs['params'] = {'fields': 'id'} if operation == 'identity' else params
            else:
                kwargs['data'] = data
            response = await self._transport.request(
                'GET' if operation in ('identity', 'calendars', 'events') else 'POST', endpoints[operation], **kwargs)
            status = response.status
            if type(status) is not int:
                raise GoogleOAuthProtocolError()
            if status == 429 or 500 <= status <= 599:
                raise GoogleOAuthTransientError()
            if status == 410 and operation == 'events' and params and 'syncToken' in params:
                raise GoogleOAuthSyncTokenExpired()
            if 300 <= status <= 399:
                raise GoogleOAuthProtocolError()
            length = response.content_length
            if length is not None and (type(length) is not int or length < 0 or length > MAX_RESPONSE_BYTES):
                raise GoogleOAuthProtocolError()
            body = bytearray()
            while len(body) <= MAX_RESPONSE_BYTES:
                chunk = await response.content.read(min(8192, MAX_RESPONSE_BYTES + 1 - len(body)))
                if not chunk:
                    break
                body.extend(chunk)
            if len(body) > MAX_RESPONSE_BYTES:
                raise GoogleOAuthProtocolError()
            if operation == 'revoke' and status == 200:
                if body.strip() and json.loads(body.decode('utf-8'), object_pairs_hook=_unique) != {}:
                    raise GoogleOAuthProtocolError()
                return None
            if response.headers.get('Content-Type', '').split(';')[0].strip().lower() != 'application/json':
                raise GoogleOAuthProtocolError()
            parsed = json.loads(body.decode('utf-8'), object_pairs_hook=_unique)
            if not isinstance(parsed, dict):
                raise GoogleOAuthProtocolError()
            if status != 200:
                error = parsed.get('error')
                if status in (400, 401, 403) and (error in ('invalid_grant', 'invalid_token')
                        or (operation in ('identity', 'calendars', 'events') and status == 401)):
                    if operation in ('refresh', 'identity', 'revoke', 'calendars', 'events'):
                        raise GoogleOAuthRevokedCredentials()
                    raise GoogleOAuthAuthorizationError()
                if status in (400, 401, 403) and isinstance(error, str):
                    raise GoogleOAuthAuthorizationError()
                raise GoogleOAuthProtocolError()
            if 'error' in parsed:
                raise GoogleOAuthProtocolError()
            return parsed
        except (asyncio.TimeoutError, aiohttp.ClientError, OSError):
            raise GoogleOAuthTransientError() from None
        except GoogleOAuthError:
            raise
        except (UnicodeError, ValueError, TypeError, RecursionError):
            raise GoogleOAuthProtocolError() from None
        finally:
            if response is not None:
                response.release()

    def _grant(self, data):
        now = self._clock()
        expires = data.get('expires_in')
        if (type(now) is not int or not 0 <= now <= 253402300799 - 604800
                or type(expires) is not int or not 1 <= expires <= 604800
                or data.get('token_type') != 'Bearer'):
            raise GoogleOAuthProtocolError()
        scope = data.get('scope')
        if (not isinstance(scope, str) or not 1 <= len(scope) <= 8192
                or any(not 32 <= ord(c) <= 126 for c in scope)):
            raise GoogleOAuthInsufficientGrants()
        granted = frozenset(scope.split())
        if not REQUIRED_SCOPES <= granted:
            raise GoogleOAuthInsufficientGrants()
        access = _opaque(data.get('access_token'))
        refresh = _opaque(data['refresh_token']) if 'refresh_token' in data else None
        return GoogleTokenGrant(CredentialPayload(access, refresh, now + expires), granted)

    async def exchange(self, code, verifier):
        self._enabled()
        _opaque(code, 4096)
        if not isinstance(verifier, str) or not re.fullmatch(r'[A-Za-z0-9._~-]{43,128}', verifier):
            raise GoogleOAuthProtocolError()
        data = await self._request('exchange', data={
            'grant_type': 'authorization_code', 'code': code, 'code_verifier': verifier,
            'client_id': self._settings.client_id, 'client_secret': self._settings.client_secret,
            'redirect_uri': self._settings.redirect_uri,
        })
        return self._grant(data)

    async def identity(self, access_token):
        data = await self._request('identity', token=_opaque(access_token))
        identifier = data.get('id')
        if not isinstance(identifier, str) or not re.fullmatch(r'[A-Za-z0-9_-]{1,255}', identifier):
            raise GoogleOAuthProtocolError()
        return VerifiedGoogleAccount(identifier)

    async def refresh(self, refresh_token):
        self._enabled()
        data = await self._request('refresh', data={
            'grant_type': 'refresh_token', 'refresh_token': _opaque(refresh_token),
            'client_id': self._settings.client_id, 'client_secret': self._settings.client_secret,
        })
        return self._grant(data)

    async def revoke(self, token):
        """Low-level primitive only. A durable revocation fence is required before wiring."""
        self._enabled()
        await self._request('revoke', data={'token': _opaque(token)})


    async def calendars(self, access_token):
        """Bounded complete listing; no partial result is published on page failure.

        https://developers.google.com/workspace/calendar/api/v3/reference/calendarList/list
        """
        result, seen, pages = [], set(), set()
        page = None
        for _ in range(20):
            params = {'maxResults': '250', 'minAccessRole': 'reader',
                      'fields': 'items(id,summary,timeZone,accessRole),nextPageToken'}
            if page is not None:
                params['pageToken'] = page
            data = await self._request('calendars', token=_opaque(access_token), params=params)
            items = data.get('items', [])
            if not isinstance(items, list) or len(items) > 250:
                raise GoogleOAuthProtocolError()
            for item in items:
                if not isinstance(item, dict):
                    raise GoogleOAuthProtocolError()
                identifier = _opaque(item.get('id'), 1024)
                title, zone = item.get('summary', ''), item.get('timeZone')
                if (identifier in seen or not isinstance(title, str) or len(title) > 1024
                        or not isinstance(zone, str) or not 1 <= len(zone) <= 128
                        or item.get('accessRole') not in ('reader', 'writer', 'owner')):
                    raise GoogleOAuthProtocolError()
                seen.add(identifier)
                result.append({'id': identifier, 'title': title, 'timezone': zone})
            page = data.get('nextPageToken')
            if page is None:
                return result
            _opaque(page, 4096)
            if page in pages:
                raise GoogleOAuthProtocolError()
            pages.add(page)
        raise GoogleOAuthProtocolError()


    async def _event_page(self, access_token, calendar, params):
        data = await self._request('events', token=_opaque(access_token), calendar=calendar, params=params)
        items = data.get('items', [])
        if not isinstance(items, list) or len(items) > 250 or any(not isinstance(event, dict) for event in items):
            raise GoogleOAuthProtocolError()
        return data, items

    async def events(self, access_token, calendar, window_start, window_end):
        """Complete bounded expanded scan; page errors never return partial items.

        See https://developers.google.com/workspace/calendar/api/v3/reference/events/list
        Padding covers floating all-day dates in calendars outside the business zone.
        The loader enforces the exact business window after normalization.
        """
        params = _event_params(window_start, window_end)
        result, pages = [], set()
        for _ in range(100):
            data, items = await self._event_page(access_token, calendar, dict(params))
            result.extend(items)
            page = data.get('nextPageToken')
            if page is None:
                return result
            _opaque(page, 4096)
            if page in pages:
                raise GoogleOAuthProtocolError()
            pages.add(page)
            params['pageToken'] = page
        raise GoogleOAuthProtocolError()

    async def event_sync_page(self, access_token, calendar, *, window_start=None, window_end=None,
                              sync_token=None, page_token=None):
        """Read one page. The caller keeps the original window or sync token for every continuation."""
        self._enabled()
        if sync_token is None:
            if any(not isinstance(bound, datetime) or bound.utcoffset() is None
                   for bound in (window_start, window_end)) or window_start >= window_end:
                raise GoogleOAuthProtocolError()
            try:
                params = _event_params(window_start, window_end)
            except OverflowError:
                raise GoogleOAuthProtocolError() from None
        else:
            if window_start is not None or window_end is not None:
                raise GoogleOAuthProtocolError()
            params = _event_params()
            params['syncToken'] = _opaque(sync_token, 4096)
        params['fields'] += ',nextSyncToken'
        if page_token is not None:
            params['pageToken'] = _opaque(page_token, 4096)
        data, items = await self._event_page(access_token, calendar, params)
        if 'nextPageToken' in data and 'nextSyncToken' not in data:
            next_page = _opaque(data['nextPageToken'], 4096)
            if next_page == page_token:
                raise GoogleOAuthProtocolError()
            return GoogleEventSyncPage(tuple(items), next_page, None)
        if 'nextSyncToken' in data and 'nextPageToken' not in data:
            return GoogleEventSyncPage(tuple(items), None, _opaque(data['nextSyncToken'], 4096))
        raise GoogleOAuthProtocolError()
