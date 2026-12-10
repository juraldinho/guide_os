"""GC-2A: calendar-mask endpoint and availability company_id hardening (HTTP)."""

from __future__ import annotations

import asyncio
import json
from collections.abc import Iterator
from datetime import date, datetime, timezone
from uuid import uuid4

import jwt
import pytest
from aiohttp.test_utils import TestClient, TestServer
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from database.db import init_db
from database.queries import get_guide_os_id, get_user_id_by_guide_os_id, register_user
from services import guide_operator_calendar_access_service as access
from services.guide_operator_calendar_access_service import set_calendar_grants
from services.guide_operator_connection_service import (
    ConnectionInvitationIntake,
    ensure_confirmed_connection_for_tests,
    receive_connection_invitation,
)
from services.guide_operator_service_auth_settings import (
    GuideOperatorServiceAuthSettings,
    reset_guide_operator_service_auth_for_tests,
)
from services.guide_operator_service_jwt import (
    ALGORITHM,
    INBOUND_AUDIENCE,
    INBOUND_ISSUER,
    INBOUND_SUBJECT,
    INBOUND_TOKEN_TYPE,
    MAX_TTL_SECONDS,
    SCOPE_AVAILABILITY_READ,
    SCOPE_CALENDAR_READ,
    SCOPE_CONNECTIONS_WRITE,
)
from services.tour_service import (
    TourEntryDraft,
    create_tour_entry,
    save_day_off,
)
from utils.constants import SOURCE_MINI_APP
from web_api.guide_operator_integration import create_guide_operator_integration_app

FIXED_NOW = datetime(2026, 9, 5, 12, 0, 0, tzinfo=timezone.utc)
NOW_TS = int(FIXED_NOW.timestamp())
INBOUND_KID = "guide-operator-test-key"
OUTBOUND_KID = "guide-os-test-key-01"
API_USER = 818301
COMPANY = "22222222-2222-4222-8222-222222222222"
OTHER_COMPANY = "44444444-4444-4444-8444-444444444444"


class FrozenClock:
    def __init__(self, now: datetime = FIXED_NOW) -> None:
        self.now = now

    def __call__(self) -> datetime:
        return self.now


def _pem_pair() -> tuple[str, str]:
    key = Ed25519PrivateKey.generate()
    private_pem = key.private_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PrivateFormat.PKCS8,
        encryption_algorithm=serialization.NoEncryption(),
    ).decode("ascii")
    public_pem = (
        key.public_key()
        .public_bytes(
            encoding=serialization.Encoding.PEM,
            format=serialization.PublicFormat.SubjectPublicKeyInfo,
        )
        .decode("ascii")
    )
    return private_pem, public_pem


def mint_token(
    private_pem: str,
    *,
    scope: str,
    jti: str | None = None,
    issued_at: int = NOW_TS,
) -> str:
    claims = {
        "iss": INBOUND_ISSUER,
        "aud": INBOUND_AUDIENCE,
        "sub": INBOUND_SUBJECT,
        "scope": scope,
        "iat": issued_at,
        "nbf": issued_at,
        "exp": issued_at + MAX_TTL_SECONDS,
        "jti": jti or f"jti-{uuid4().hex}",
    }
    key = serialization.load_pem_private_key(
        private_pem.encode("ascii"), password=None
    )
    return jwt.encode(
        claims,
        key,
        algorithm=ALGORITHM,
        headers={"alg": ALGORITHM, "typ": INBOUND_TOKEN_TYPE, "kid": INBOUND_KID},
    )


@pytest.fixture
def keys() -> tuple[str, str]:
    return _pem_pair()


@pytest.fixture
def auth_settings(keys: tuple[str, str]) -> GuideOperatorServiceAuthSettings:
    return GuideOperatorServiceAuthSettings.enabled_with(
        app_env="test",
        public_keys={INBOUND_KID: keys[1]},
        signing_kid=OUTBOUND_KID,
        signing_private_key_pem=_pem_pair()[0],
    )


@pytest.fixture
def clock() -> FrozenClock:
    return FrozenClock()


@pytest.fixture(autouse=True)
def _reset_db_and_auth(monkeypatch) -> Iterator[None]:
    reset_guide_operator_service_auth_for_tests()
    init_db()
    monkeypatch.setattr(access, "_today", lambda: date(2026, 9, 15))
    yield
    reset_guide_operator_service_auth_for_tests()


def run(awaitable):
    return asyncio.run(awaitable)


def _seed_guide(user_id: int = API_USER) -> str:
    register_user(user_id)
    guide_os_id = get_guide_os_id(user_id)
    assert guide_os_id is not None
    return guide_os_id


async def _with_client(auth_settings, clock, coro):
    app = create_guide_operator_integration_app(
        auth_settings=auth_settings,
        clock=clock,
    )
    client = TestClient(TestServer(app))
    async with client:
        return await coro(client)


def api_post(auth_settings, clock, path: str, *, token: str | None, body):
    async def _call(client):
        headers = {"Content-Type": "application/json"}
        if token is not None:
            headers["Authorization"] = f"Bearer {token}"
        response = await client.post(path, json=body, headers=headers)
        response._body_text = await response.text()
        return response

    return run(_with_client(auth_settings, clock, _call))


def response_json(response):
    return json.loads(response._body_text)


def _mask_call(auth_settings, clock, keys, guide_os_id, body, *, scope=SCOPE_CALENDAR_READ):
    return api_post(
        auth_settings,
        clock,
        f"/integration/v1/guides/{guide_os_id}/calendar-mask",
        token=mint_token(keys[0], scope=scope),
        body=body,
    )


def _mask_body(company=COMPANY, start="2026-10", end="2026-11"):
    return {"company_id": company, "from_month": start, "to_month": end}


def _connected_guide(company: str = COMPANY) -> tuple[str, int]:
    guide = _seed_guide()
    ensure_confirmed_connection_for_tests(
        guide, company_id=company, connection_id=str(uuid4())
    )
    user_id = get_user_id_by_guide_os_id(guide)
    assert user_id is not None
    return guide, user_id


# --- happy path and privacy ---


def test_granted_month_exposes_only_busy_days(auth_settings, clock, keys):
    guide, user_id = _connected_guide()
    create_tour_entry(
        user_id,
        TourEntryDraft(
            title="PRIVATE-TITLE-XYZ",
            company="PRIVATE-COMPANY-XYZ",
            location="PRIVATE-PLACE-XYZ",
            start_date="2026-10-30",
            end_date="2026-11-01",
            start_time="09:00",
            end_time="11:00",
            income=987654,
            note="PRIVATE-NOTE-XYZ",
            source=SOURCE_MINI_APP,
        ),
    )
    save_day_off(user_id, "2026-10-05")
    set_calendar_grants(guide, COMPANY, ["2026-10"])

    response = _mask_call(auth_settings, clock, keys, guide, _mask_body())
    assert response.status == 200
    assert response.headers["Cache-Control"] == "no-store"
    payload = response_json(response)
    data = payload["data"]
    assert set(data) == {"guideOsId", "companyId", "months"}
    assert data["guideOsId"] == guide and data["companyId"] == COMPANY
    assert data["months"] == [
        {"month": "2026-10", "access": "granted", "busyDays": [5, 30, 31]},
        {"month": "2026-11", "access": "not_granted"},
    ]
    assert set(payload) == {"data", "meta"}
    text = response._body_text
    for secret in (
        "PRIVATE-TITLE-XYZ",
        "PRIVATE-COMPANY-XYZ",
        "PRIVATE-PLACE-XYZ",
        "PRIVATE-NOTE-XYZ",
        "987654",
        "09:00",
        str(user_id),
        "telegram",
        "partial",
    ):
        assert secret not in text


def test_granted_empty_month_returns_empty_busy_days(auth_settings, clock, keys):
    guide, _ = _connected_guide()
    set_calendar_grants(guide, COMPANY, ["2026-10"])
    response = _mask_call(
        auth_settings, clock, keys, guide, _mask_body(start="2026-10", end="2026-10")
    )
    assert response_json(response)["data"]["months"] == [
        {"month": "2026-10", "access": "granted", "busyDays": []}
    ]


def test_new_connection_and_revocation_return_not_granted(auth_settings, clock, keys):
    guide, user_id = _connected_guide()
    save_day_off(user_id, "2026-10-05")
    body = _mask_body(start="2026-10", end="2026-10")
    first = _mask_call(auth_settings, clock, keys, guide, body)
    assert response_json(first)["data"]["months"] == [
        {"month": "2026-10", "access": "not_granted"}
    ]
    set_calendar_grants(guide, COMPANY, ["2026-10"])
    granted = _mask_call(auth_settings, clock, keys, guide, body)
    assert response_json(granted)["data"]["months"][0]["busyDays"] == [5]
    set_calendar_grants(guide, COMPANY, [], ["2026-10"])
    revoked = _mask_call(auth_settings, clock, keys, guide, body)
    assert response_json(revoked)["data"]["months"] == [
        {"month": "2026-10", "access": "not_granted"}
    ]


def test_company_b_gets_nothing_from_company_a_grant(auth_settings, clock, keys):
    guide, user_id = _connected_guide()
    ensure_confirmed_connection_for_tests(
        guide, company_id=OTHER_COMPANY, connection_id=str(uuid4())
    )
    save_day_off(user_id, "2026-10-05")
    set_calendar_grants(guide, COMPANY, ["2026-10"])
    response = _mask_call(
        auth_settings,
        clock,
        keys,
        guide,
        _mask_body(company=OTHER_COMPANY, start="2026-10", end="2026-10"),
    )
    assert response.status == 200
    assert response_json(response)["data"]["months"] == [
        {"month": "2026-10", "access": "not_granted"}
    ]
    assert "busyDays" not in response._body_text


# --- non-disclosing not_found ---


def test_not_found_bodies_are_identical(auth_settings, clock, keys):
    guide, _ = _connected_guide()
    set_calendar_grants(guide, COMPANY, ["2026-10"])
    invited_guide = _seed_guide(API_USER + 1)
    receive_connection_invitation(
        ConnectionInvitationIntake(
            event_id=str(uuid4()),
            connection_id=str(uuid4()),
            company_id=COMPANY,
            company_name="Invited",
            guide_os_id=invited_guide,
            invitation_expires_at="2099-12-31T23:59:59+00:00",
            invited_at="2026-01-01T00:00:00+00:00",
        )
    )
    cases = [
        (str(uuid4()), COMPANY),  # unknown guide
        (_seed_guide(API_USER + 2), COMPANY),  # no connection
        (invited_guide, COMPANY),  # unconfirmed connection
        (guide, OTHER_COMPANY),  # wrong company
    ]
    bodies = set()
    for guide_id, company in cases:
        response = _mask_call(
            auth_settings,
            clock,
            keys,
            guide_id,
            _mask_body(company=company, start="2026-10", end="2026-10"),
        )
        assert response.status == 404
        error = response_json(response)["error"]
        assert error["code"] == "not_found"
        bodies.add(json.dumps(error, sort_keys=True))
    assert len(bodies) == 1


# --- fail closed ---


def test_missing_token_401(auth_settings, clock, keys):
    guide, _ = _connected_guide()
    response = api_post(
        auth_settings,
        clock,
        f"/integration/v1/guides/{guide}/calendar-mask",
        token=None,
        body=_mask_body(),
    )
    assert response.status == 401


@pytest.mark.parametrize("scope", [SCOPE_AVAILABILITY_READ, SCOPE_CONNECTIONS_WRITE])
def test_wrong_scope_rejected_like_neighbours(auth_settings, clock, keys, scope):
    guide, _ = _connected_guide()
    response = _mask_call(auth_settings, clock, keys, guide, _mask_body(), scope=scope)
    assert response.status == 401  # same status the availability/discovery routes use


def test_calendar_scope_cannot_call_availability(auth_settings, clock, keys):
    guide, _ = _connected_guide()
    response = api_post(
        auth_settings,
        clock,
        f"/integration/v1/guides/{guide}/availability",
        token=mint_token(keys[0], scope=SCOPE_CALENDAR_READ),
        body={"start_date": "2026-10-01", "end_date": "2026-10-02"},
    )
    assert response.status == 401


def test_replayed_jti_rejected(auth_settings, clock, keys):
    guide, _ = _connected_guide()
    token = mint_token(keys[0], scope=SCOPE_CALENDAR_READ, jti="replay-jti-calendar-1")
    path = f"/integration/v1/guides/{guide}/calendar-mask"
    first = api_post(auth_settings, clock, path, token=token, body=_mask_body())
    second = api_post(auth_settings, clock, path, token=token, body=_mask_body())
    assert first.status == 200
    assert second.status == 401


def test_disabled_auth_503(clock, keys):
    guide, _ = _connected_guide()
    response = api_post(
        GuideOperatorServiceAuthSettings.disabled(),
        clock,
        f"/integration/v1/guides/{guide}/calendar-mask",
        token=mint_token(keys[0], scope=SCOPE_CALENDAR_READ),
        body=_mask_body(),
    )
    assert response.status == 503


@pytest.mark.parametrize(
    "body",
    [
        {},
        {"company_id": COMPANY, "from_month": "2026-10"},
        {"company_id": COMPANY, "from_month": "2026-10", "to_month": "2026-10", "x": 1},
        {"company_id": COMPANY, "from_month": "2026-10", "to_month": "2026-10", "guide_os_id": "a"},
    ],
)
def test_wrong_body_keys_are_invalid_request(auth_settings, clock, keys, body):
    guide, _ = _connected_guide()
    response = _mask_call(auth_settings, clock, keys, guide, body)
    assert response.status == 400
    assert response_json(response)["error"]["code"] == "invalid_request"


@pytest.mark.parametrize(
    ("start", "end"),
    [
        ("2026-9", "2026-10"),
        ("2026-13", "2026-13"),
        ("2026-10-01", "2026-10"),
        ("2026-11", "2026-10"),
        ("2026-01", "2027-01"),  # 13 months
        (None, "2026-10"),
        ("2026-10", 5),
    ],
)
def test_invalid_months_are_validation_errors(auth_settings, clock, keys, start, end):
    guide, _ = _connected_guide()
    response = _mask_call(
        auth_settings,
        clock,
        keys,
        guide,
        {"company_id": COMPANY, "from_month": start, "to_month": end},
    )
    assert response.status == 400
    assert response_json(response)["error"]["code"] == "validation_error"


@pytest.mark.parametrize("company", [None, 5, "", "bad company!", "x" * 129])
def test_invalid_company_id_is_validation_error(auth_settings, clock, keys, company):
    guide, _ = _connected_guide()
    response = _mask_call(
        auth_settings,
        clock,
        keys,
        guide,
        {"company_id": company, "from_month": "2026-10", "to_month": "2026-10"},
    )
    assert response.status == 400


def test_non_canonical_guide_id_is_validation_error(auth_settings, clock, keys):
    guide, _ = _connected_guide()
    response = _mask_call(
        auth_settings, clock, keys, guide.upper(), _mask_body()
    )
    assert response.status == 400


def test_exactly_twelve_months_accepted(auth_settings, clock, keys):
    guide, _ = _connected_guide()
    response = _mask_call(
        auth_settings, clock, keys, guide, _mask_body(start="2026-11", end="2027-10")
    )
    assert response.status == 200
    assert len(response_json(response)["data"]["months"]) == 12


def test_logs_contain_no_busy_days(auth_settings, clock, keys, caplog):
    guide, user_id = _connected_guide()
    save_day_off(user_id, "2026-10-17")
    set_calendar_grants(guide, COMPANY, ["2026-10"])
    with caplog.at_level("DEBUG"):
        response = _mask_call(
            auth_settings, clock, keys, guide, _mask_body(start="2026-10", end="2026-10")
        )
    assert response.status == 200
    assert "busyDays" not in caplog.text
    assert str(user_id) not in caplog.text


# --- availability hardening (D8) ---


def _availability(auth_settings, clock, keys, guide, body):
    return api_post(
        auth_settings,
        clock,
        f"/integration/v1/guides/{guide}/availability",
        token=mint_token(keys[0], scope=SCOPE_AVAILABILITY_READ),
        body=body,
    )


def test_availability_with_company_requires_confirmed_connection(
    auth_settings, clock, keys
):
    guide, user_id = _connected_guide()
    save_day_off(user_id, "2026-10-05")
    dates = {"start_date": "2026-10-05", "end_date": "2026-10-05"}

    confirmed = _availability(auth_settings, clock, keys, guide, {**dates, "company_id": COMPANY})
    assert confirmed.status == 200
    assert response_json(confirmed)["data"] == {
        "guideOsId": guide,
        "startDate": "2026-10-05",
        "endDate": "2026-10-05",
        "status": "busy",
    }

    not_connected = _availability(
        auth_settings, clock, keys, guide, {**dates, "company_id": OTHER_COMPANY}
    )
    assert not_connected.status == 404
    assert response_json(not_connected)["error"]["code"] == "not_found"

    unknown_guide = _availability(
        auth_settings, clock, keys, str(uuid4()), {**dates, "company_id": COMPANY}
    )
    assert unknown_guide.status == 404
    assert (
        response_json(unknown_guide)["error"] == response_json(not_connected)["error"]
    )

    bad_company = _availability(
        auth_settings, clock, keys, guide, {**dates, "company_id": "bad company!"}
    )
    assert bad_company.status == 400


def test_availability_without_company_is_invalid_request(auth_settings, clock, keys):
    guide, user_id = _connected_guide()
    save_day_off(user_id, "2026-10-05")
    dates = {"start_date": "2026-10-05", "end_date": "2026-10-05"}
    for guide_id in (guide, _seed_guide(API_USER + 9), str(uuid4())):
        response = _availability(auth_settings, clock, keys, guide_id, dates)
        assert response.status == 400
        assert response_json(response)["error"]["code"] == "invalid_request"
        assert "busy" not in response._body_text


def test_availability_unconfirmed_connection_is_not_found(auth_settings, clock, keys):
    invited_guide = _seed_guide(API_USER + 1)
    receive_connection_invitation(
        ConnectionInvitationIntake(
            event_id=str(uuid4()),
            connection_id=str(uuid4()),
            company_id=COMPANY,
            company_name="Invited",
            guide_os_id=invited_guide,
            invitation_expires_at="2099-12-31T23:59:59+00:00",
            invited_at="2026-01-01T00:00:00+00:00",
        )
    )
    response = _availability(
        auth_settings,
        clock,
        keys,
        invited_guide,
        {"start_date": "2026-10-05", "end_date": "2026-10-05", "company_id": COMPANY},
    )
    assert response.status == 404
    assert response_json(response)["error"]["code"] == "not_found"


def test_availability_still_rejects_other_extra_keys(auth_settings, clock, keys):
    guide, _ = _connected_guide()
    response = _availability(
        auth_settings,
        clock,
        keys,
        guide,
        {"start_date": "2026-10-05", "end_date": "2026-10-05", "company": COMPANY},
    )
    assert response.status == 400
    assert response_json(response)["error"]["code"] == "invalid_request"
