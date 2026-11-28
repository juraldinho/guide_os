"""GC3b2 provider contract with an in-memory aiohttp-shaped transport only."""
import asyncio
import json
import secrets
import socket
from datetime import datetime
from urllib.parse import parse_qs, urlsplit

import pytest

from services.google_calendar_settings import GoogleCalendarSettings
from services.google_calendar_oauth_state import IssuedOAuthAttempt
from services.google_calendar_oauth_client import (
    GoogleCalendarOAuthClient, GoogleOAuthError, GoogleOAuthProtocolError,
    GoogleOAuthTransientError, GoogleOAuthAuthorizationError, GoogleOAuthInsufficientGrants,
    GoogleOAuthRevokedCredentials, GoogleOAuthSyncTokenExpired, REQUIRED_SCOPES, MAX_RESPONSE_BYTES,
    AUTHORIZATION_ENDPOINT, TOKEN_ENDPOINT, USERINFO_ENDPOINT, REVOCATION_ENDPOINT,
)


def run(value):
    return asyncio.run(value)


def config(enabled=True):
    if not enabled:
        return GoogleCalendarSettings()
    return GoogleCalendarSettings(True, 'staging', 'synthetic-client', 'synthetic-secret',
        'https://staging.example.invalid/callback', 'v1', (('v1', secrets.token_bytes(32)),))


def token(**changes):
    value = dict(access_token='synthetic-access', refresh_token='synthetic-refresh',
                 expires_in=3600, token_type='Bearer', scope=' '.join(sorted(REQUIRED_SCOPES)))
    value.update(changes)
    return value


class Response:
    def __init__(self, payload=None, *, status=200, raw=None, length=None, content_type='application/json'):
        self.status = status
        self.body = raw if raw is not None else json.dumps(payload).encode()
        self.content_length = len(self.body) if length is None else length
        self.headers = {'Content-Type': content_type}
        self.content = self
        self.released = False
        self.offset = 0

    async def read(self, size):
        part = self.body[self.offset:self.offset + size]
        self.offset += len(part)
        return part

    def release(self):
        self.released = True


class Transport:
    def __init__(self, *results):
        self.results = list(results)
        self.calls = []
        self.closed = 0

    async def request(self, method, url, **kwargs):
        self.calls.append((method, url, kwargs))
        result = self.results.pop(0)
        if isinstance(result, Exception):
            raise result
        return result

    async def close(self):
        self.closed += 1


@pytest.fixture(autouse=True)
def no_network(monkeypatch):
    def blocked(*a, **kw):
        raise AssertionError('No network requests permitted')
    monkeypatch.setattr(socket, 'getaddrinfo', blocked)
    import aiohttp
    monkeypatch.setattr(aiohttp.ClientSession, 'request', blocked)


def client(transport, cfg=None):
    return GoogleCalendarOAuthClient(cfg or config(), transport=transport, clock=lambda: 1800000000)


def test_authorization_fixed_parameters_and_secret_safe_repr():
    cfg = config()
    issued = IssuedOAuthAttempt('s' * 43, 'c' * 43, 1800000600)
    provider = client(Transport(), cfg)
    url = provider.authorization_url(issued)
    parsed = urlsplit(url)
    assert parsed.scheme + '://' + parsed.netloc + parsed.path == AUTHORIZATION_ENDPOINT
    params = parse_qs(parsed.query)
    assert set(params['scope'][0].split()) == REQUIRED_SCOPES
    assert params['client_id'] == [cfg.client_id] and params['redirect_uri'] == [cfg.redirect_uri]
    assert params['access_type'] == ['offline'] and params['prompt'] == ['consent']
    assert params['state'] == [issued.state] and params['code_challenge'] == [issued.code_challenge]
    assert params['code_challenge_method'] == ['S256']
    assert cfg.client_secret not in url and 'code_verifier' not in params and 'openid' not in params['scope'][0]
    assert url not in repr(provider)


def test_exchange_identity_fixed_endpoints_no_redirects():
    one, two = Response(token()), Response({'id': 'stable-user', 'email': 'ignored@example.invalid'})
    transport = Transport(one, two)
    provider = client(transport)
    async def scenario():
        grant = await provider.exchange('synthetic-code', 'v' * 43)
        identity = await provider.identity(grant.credentials.access_token)
        assert grant.credentials.expires_at == 1800003600 and identity.account_key == 'stable-user'
        assert 'synthetic-access' not in repr(grant) and 'stable-user' not in repr(identity)
    run(scenario())
    assert one.released and two.released
    assert transport.calls[0][1] == TOKEN_ENDPOINT and transport.calls[1][1] == USERINFO_ENDPOINT
    data = transport.calls[0][2]['data']
    assert data['grant_type'] == 'authorization_code' and data['code_verifier'] == 'v' * 43
    assert all(call[2]['allow_redirects'] is False and call[2]['timeout'].total == 15 for call in transport.calls)
    assert transport.calls[1][2]['headers']['Authorization'] == 'Bearer synthetic-access'
    assert transport.calls[1][2]['params'] == {'fields': 'id'}


@pytest.mark.parametrize('payload', [[], None, {}, {'id': ''}, {'id': True}, {'email': 'not-identity@example.invalid'},
                                    {'id': 'email@example.invalid'}, {'id': 'calendar/id'}])
def test_invalid_identity(payload):
    with pytest.raises(GoogleOAuthProtocolError):
        run(client(Transport(Response(payload))).identity('synthetic-access'))


@pytest.mark.parametrize('change', [dict(expires_in=0), dict(expires_in=True), dict(expires_in=1.5),
    dict(expires_in=604801), dict(token_type='Other'), dict(access_token=''), dict(access_token=True),
    dict(refresh_token=None), dict(access_token='with whitespace')])
def test_invalid_token_response(change):
    with pytest.raises(GoogleOAuthProtocolError):
        run(client(Transport(Response(token(**change)))).exchange('synthetic-code', 'v' * 43))


@pytest.mark.parametrize('scope', ['', None, 'read-only', 1, ' '.join(sorted(REQUIRED_SCOPES - {'https://www.googleapis.com/auth/userinfo.profile'}))])
def test_insufficient_grants(scope):
    with pytest.raises(GoogleOAuthInsufficientGrants):
        run(client(Transport(Response(token(scope=scope)))).exchange('synthetic-code', 'v' * 43))


@pytest.mark.parametrize('response,expected', [
    (Response({'error': 'invalid_grant'}, status=400), GoogleOAuthAuthorizationError),
    (Response({'error': 'access_denied'}, status=403), GoogleOAuthAuthorizationError),
    (Response({}, status=302), GoogleOAuthProtocolError),
    (Response({}, status=429), GoogleOAuthTransientError),
    (Response({}, status=503), GoogleOAuthTransientError),
    (Response(raw=b'not json'), GoogleOAuthProtocolError),
    (Response(raw=b'{"large":' + b'9' * 5000 + b'}'), GoogleOAuthProtocolError),
    (Response(raw=b'{"access_token":"a","access_token":"b"}'), GoogleOAuthProtocolError),
    (Response([], status=200), GoogleOAuthProtocolError),
    (Response(token(), length=MAX_RESPONSE_BYTES + 1), GoogleOAuthProtocolError),
    (Response(raw=b'x' * (MAX_RESPONSE_BYTES + 1), length=0), GoogleOAuthProtocolError),
    (Response(token(), content_type='text/html'), GoogleOAuthProtocolError),
])
def test_transport_responses_and_release(response, expected):
    transport = Transport(response)
    with pytest.raises(expected):
        run(client(transport).exchange('synthetic-code', 'v' * 43))
    assert len(transport.calls) == 1 and response.released


@pytest.mark.parametrize('error', [TimeoutError('synthetic-sensitive-timeout'), OSError('synthetic-sensitive-failure')])
def test_transport_failure_no_retry_or_raw_error(error):
    transport = Transport(error)
    with pytest.raises(GoogleOAuthTransientError) as caught:
        run(client(transport).exchange('synthetic-code', 'v' * 43))
    assert len(transport.calls) == 1 and 'synthetic-sensitive' not in str(caught.value)
    assert caught.value.__suppress_context__


def test_refresh_revoked_and_scope_missing():
    with pytest.raises(GoogleOAuthRevokedCredentials):
        run(client(Transport(Response({'error': 'invalid_grant'}, status=400))).refresh('synthetic-refresh'))
    missing = token()
    missing.pop('scope')
    with pytest.raises(GoogleOAuthInsufficientGrants):
        run(client(Transport(Response(missing))).refresh('synthetic-refresh'))


def test_refresh_and_low_level_revocation():
    transport = Transport(Response(token()), Response(raw=b''))
    provider = client(transport)
    async def scenario():
        assert (await provider.refresh('synthetic-refresh')).credentials.refresh_token == 'synthetic-refresh'
        await provider.revoke('synthetic-refresh')
    run(scenario())
    assert transport.calls[1][1] == REVOCATION_ENDPOINT
    assert transport.calls[1][2]['data'] == {'token': 'synthetic-refresh'}
    assert 'synthetic-refresh' not in transport.calls[1][1]


def test_session_ownership_and_lazy_close(monkeypatch):
    cfg = config()
    borrowed = Transport()
    run(client(borrowed).close())
    assert borrowed.closed == 0
    owned = Transport(Response(token()))
    import aiohttp
    monkeypatch.setattr(aiohttp, 'ClientSession', lambda **kwargs: owned)
    provider = GoogleCalendarOAuthClient(cfg, clock=lambda: 1800000000)
    async def scenario():
        async with provider:
            await provider.exchange('synthetic-code', 'v' * 43)
        await provider.close()
    run(scenario())
    assert owned.closed == 1
    with pytest.raises(GoogleOAuthAuthorizationError):
        run(provider.refresh('synthetic-refresh'))


def test_disabled_no_provider_calls_and_no_secret_logs(caplog):
    transport = Transport()
    provider = client(transport, config(False))
    for action in [lambda: provider.exchange('synthetic-code', 'v' * 43),
                   lambda: provider.refresh('synthetic-refresh'), lambda: provider.identity('synthetic-access'),
                   lambda: provider.revoke('synthetic-refresh')]:
        with pytest.raises(GoogleOAuthError):
            run(action())
    assert not transport.calls and caplog.text == ''


def test_error_context_closes_owned_session_and_redacts(caplog):
    response = Response({'error': 'invalid_grant', 'error_description': 'synthetic-sensitive-provider-detail'}, status=400)
    transport = Transport(response)
    provider = GoogleCalendarOAuthClient(config(), transport=transport, owns_transport=True)
    async def scenario():
        with pytest.raises(GoogleOAuthAuthorizationError) as caught:
            async with provider:
                await provider.exchange('synthetic-code', 'v' * 43)
        assert 'synthetic-sensitive' not in str(caught.value)
    run(scenario())
    assert transport.closed == 1 and response.released and caplog.text == ''


def event_window():
    return {
        'window_start': datetime.fromisoformat('2027-01-15T00:00:00+05:00'),
        'window_end': datetime.fromisoformat('2028-01-15T00:00:00+05:00'),
    }


def test_initial_and_incremental_event_pages_share_query_and_preserve_tombstones():
    active = {'id': 'occurrence', 'summary': 'synthetic event content'}
    cancelled = {'id': 'occurrence', 'status': 'cancelled'}
    transport = Transport(
        Response({'items': [active], 'nextPageToken': 'bootstrap/+'}),
        Response({'items': [], 'nextSyncToken': 'checkpoint/+'}),
        Response({'items': [cancelled], 'nextPageToken': 'incremental/+'}),
        Response({'items': [], 'nextSyncToken': 'replacement/+'}),
    )
    provider = client(transport)

    async def load():
        first = await provider.event_sync_page('synthetic-access', 'calendar/slash', **event_window())
        last = await provider.event_sync_page(
            'synthetic-access', 'calendar/slash', **event_window(), page_token=first.next_page_token)
        delta = await provider.event_sync_page('synthetic-access', 'calendar/slash', sync_token=last.next_sync_token)
        complete = await provider.event_sync_page(
            'synthetic-access', 'calendar/slash', sync_token=last.next_sync_token, page_token=delta.next_page_token)
        return first, last, delta, complete

    first, last, delta, complete = run(load())
    assert (first.items, first.next_page_token, first.next_sync_token) == ((active,), 'bootstrap/+', None)
    assert (last.items, last.next_page_token, last.next_sync_token) == ((), None, 'checkpoint/+')
    assert (delta.items, delta.next_page_token, delta.next_sync_token) == ((cancelled,), 'incremental/+', None)
    assert (complete.items, complete.next_page_token, complete.next_sync_token) == ((), None, 'replacement/+')
    assert {repr(page) for page in (first, last, delta, complete)} == {'GoogleEventSyncPage(<redacted>)'}

    for method, url, request in transport.calls:
        assert method == 'GET'
        assert url == 'https://www.googleapis.com/calendar/v3/calendars/calendar%2Fslash/events'
        assert request['headers']['Authorization'] == 'Bearer synthetic-access'
        assert request['allow_redirects'] is False
    first_params, last_params, delta_params, complete_params = [call[2]['params'] for call in transport.calls]
    assert first_params['timeMin'] == '2027-01-13T00:00:00+05:00'
    assert first_params['timeMax'] == '2028-01-17T00:00:00+05:00'
    assert first_params['timeZone'] == 'Asia/Tashkent'
    assert first_params['singleEvents'] == first_params['showDeleted'] == 'true'
    assert first_params['maxResults'] == '250'
    assert {'nextPageToken', 'nextSyncToken'} <= set(first_params['fields'].split(','))
    assert last_params == dict(first_params, pageToken='bootstrap/+')
    assert delta_params == {
        **{key: value for key, value in first_params.items() if key not in ('timeMin', 'timeMax')},
        'syncToken': 'checkpoint/+',
    }
    assert complete_params == dict(delta_params, pageToken='incremental/+')


def test_legacy_manual_event_pages_still_do_not_request_or_require_a_sync_checkpoint():
    event = {'id': 'synthetic-event'}
    transport = Transport(
        Response({'items': [event], 'nextPageToken': 'manual/+'}),
        Response({'items': []}),
    )
    result = run(client(transport).events('synthetic-access', 'synthetic-calendar', **event_window()))
    assert result == [event]
    first, last = [call[2]['params'] for call in transport.calls]
    assert 'nextSyncToken' not in first['fields'] and 'syncToken' not in first
    assert last == dict(first, pageToken='manual/+')


def test_empty_sync_page_with_continuation_is_not_complete():
    transport = Transport(Response({'nextPageToken': 'continue'}))
    result = run(client(transport).event_sync_page(
        'synthetic-access', 'synthetic-calendar', sync_token='checkpoint'))
    assert (result.items, result.next_page_token, result.next_sync_token) == ((), 'continue', None)
    assert len(transport.calls) == 1


@pytest.mark.parametrize('options', [
    {},
    {'window_start': datetime.fromisoformat('2027-01-15T00:00:00+05:00')},
    {'window_start': datetime(2027, 1, 15), 'window_end': datetime(2028, 1, 15)},
    {'window_start': datetime.fromisoformat('2027-01-15T00:00:00+05:00'),
     'window_end': datetime.fromisoformat('2027-01-15T00:00:00+05:00')},
    {'sync_token': ''},
    {'sync_token': 'x' * 4097},
    {'sync_token': 'checkpoint', 'page_token': 'bad token'},
    {'sync_token': 'checkpoint', 'window_start': datetime.fromisoformat('2027-01-15T00:00:00+05:00')},
])
def test_invalid_sync_query_never_calls_provider(options):
    transport = Transport()
    with pytest.raises(GoogleOAuthProtocolError):
        run(client(transport).event_sync_page('synthetic-access', 'synthetic-calendar', **options))
    assert transport.calls == []


@pytest.mark.parametrize('payload', [
    {},
    {'nextPageToken': 'next', 'nextSyncToken': 'checkpoint'},
    {'nextPageToken': None},
    {'nextSyncToken': 7},
    {'nextSyncToken': ''},
    {'nextSyncToken': 'x' * 4097},
    {'nextPageToken': 'sent-page'},
    {'items': [{'id': 'over-limit'}] * 251, 'nextSyncToken': 'checkpoint'},
    {'items': ['not an event object'], 'nextSyncToken': 'checkpoint'},
])
def test_malformed_sync_pages_fail_closed(payload):
    transport = Transport(Response(payload))
    with pytest.raises(GoogleOAuthProtocolError):
        run(client(transport).event_sync_page(
            'synthetic-access', 'synthetic-calendar', sync_token='checkpoint', page_token='sent-page'))
    assert len(transport.calls) == 1


@pytest.mark.parametrize('status,error', [
    (410, GoogleOAuthSyncTokenExpired),
    (401, GoogleOAuthRevokedCredentials),
    (429, GoogleOAuthTransientError),
    (503, GoogleOAuthTransientError),
])
def test_sync_error_classes_are_safe_and_response_is_released(status, error):
    response = Response({'error': {'message': 'private provider detail'}}, status=status)
    transport = Transport(response)
    with pytest.raises(error) as caught:
        run(client(transport).event_sync_page('synthetic-access', 'synthetic-calendar', sync_token='private-token'))
    assert 'private' not in str(caught.value)
    assert response.released and len(transport.calls) == 1


def test_bootstrap_410_is_not_a_signal_to_reset_an_incremental_checkpoint():
    response = Response({'error': {}}, status=410)
    with pytest.raises(GoogleOAuthProtocolError):
        run(client(Transport(response)).event_sync_page('synthetic-access', 'synthetic-calendar', **event_window()))
    assert response.released


def test_sync_page_respects_disabled_integration_and_response_budget():
    transport = Transport()
    with pytest.raises(GoogleOAuthAuthorizationError):
        run(client(transport, config(False)).event_sync_page('synthetic-access', 'synthetic-calendar', **event_window()))
    assert transport.calls == []
    with pytest.raises(GoogleOAuthProtocolError):
        run(client(Transport(Response(raw=b'x' * (MAX_RESPONSE_BYTES + 1)))).event_sync_page(
            'synthetic-access', 'synthetic-calendar', **event_window()))
