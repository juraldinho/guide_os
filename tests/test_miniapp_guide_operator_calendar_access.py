"""GC-2B: Mini App API for guide-controlled calendar access."""

from __future__ import annotations

import asyncio
import json
from datetime import date
from uuid import uuid4

import pytest
from aiohttp.test_utils import TestClient, TestServer

from database.db import init_db
from database.queries import get_guide_os_id, register_user
from services import guide_operator_calendar_access_service as access
from services.guide_operator_calendar_access_service import calendar_mask_for_operator
from services.guide_operator_connection_service import (
    ConnectionDisconnectIntake,
    ConnectionInvitationIntake,
    confirm_connection,
    decline_connection,
    receive_connection_disconnect,
    receive_connection_invitation,
)
from services.guide_operator_discovery_service import GuideOperatorDiscoveryNotFoundError
from services.miniapp_api_settings import MiniAppApiSettings
from services.tour_service import TourEntryDraft, create_tour_entry
from utils.constants import SOURCE_MINI_APP
from web_api.app import create_miniapp_api_app
from web_api.auth import dev_session_token

API_USER = 828301
OTHER_USER = 828302
TEST_BOT_TOKEN = "7000000000:TEST_miniapp_calendar_access_token"
LIST_PATH = "/app/v1/guide-operator/calendar-access"


def run(awaitable):
    return asyncio.run(awaitable)


def _settings():
    return MiniAppApiSettings(
        enabled=True,
        dev_auth=True,
        bot_token=TEST_BOT_TOKEN,
        session_ttl_seconds=3600,
        initdata_max_age_seconds=86400,
        allowlist=frozenset(),
    )


def _headers(user_id=API_USER):
    return {
        "Authorization": f"Bearer {dev_session_token(user_id)}",
        "Content-Type": "application/json",
    }


def api(method, path, **kwargs):
    async def _call(client):
        response = await client.request(method, path, **kwargs)
        response._body_text = await response.text()
        return response

    async def _outer():
        async with TestClient(TestServer(create_miniapp_api_app(_settings()))) as client:
            return await _call(client)

    return run(_outer())


def put_access(connection_id, body, user_id=API_USER):
    return api(
        "PUT",
        f"/app/v1/guide-operator/connections/{connection_id}/calendar-access",
        json=body,
        headers=_headers(user_id),
    )


def get_list(user_id=API_USER):
    return api("GET", LIST_PATH, headers=_headers(user_id))


def data(response):
    return json.loads(response._body_text)["data"]


def error(response):
    return json.loads(response._body_text)["error"]


@pytest.fixture(autouse=True)
def _env(monkeypatch):
    init_db()
    monkeypatch.setattr(access, "_today", lambda: date(2026, 9, 15))


@pytest.fixture
def guides():
    register_user(API_USER)
    register_user(OTHER_USER)
    owner, stranger = get_guide_os_id(API_USER), get_guide_os_id(OTHER_USER)
    assert owner and stranger
    return owner, stranger


def _invite(guide, *, company_id=None, name="Operator Co", connection_id=None,
            invited_at="2026-09-01T10:00:00+00:00"):
    cid = connection_id or str(uuid4())
    receive_connection_invitation(
        ConnectionInvitationIntake(
            event_id=str(uuid4()),
            connection_id=cid,
            company_id=company_id or str(uuid4()),
            company_name=name,
            guide_os_id=guide,
            invitation_expires_at="2099-12-31T23:59:59+00:00",
            invited_at=invited_at,
        )
    )
    return cid


def _confirmed(guide, **kw):
    cid = _invite(guide, **kw)
    confirm_connection(guide, cid, decision_event_id=str(uuid4()),
                       decided_at=kw.get("invited_at", "2026-09-01T10:00:00+00:00"))
    return cid


def _company_of(guide, connection_id):
    from database.queries import get_guide_operator_connection_for_guide

    return get_guide_operator_connection_for_guide(guide, connection_id)["company_id"]


# --- list ---


def test_list_requires_session():
    assert api("GET", LIST_PATH).status == 401


def test_list_shows_only_session_guides_confirmed_connections(guides):
    owner, stranger = guides
    mine = _confirmed(owner, name="Mine Co")
    _invite(owner, name="Invited Co")
    declined = _invite(owner, name="Declined Co")
    decline_connection(owner, declined, decision_event_id=str(uuid4()))
    gone = _confirmed(owner, name="Gone Co")
    receive_connection_disconnect(
        ConnectionDisconnectIntake(
            event_id=str(uuid4()),
            connection_id=gone,
            company_id=_company_of(owner, gone),
            company_name="Gone Co",
            guide_os_id=owner,
            disconnected_at="2026-09-02T00:00:00+00:00",
        )
    )
    _confirmed(stranger, name="Stranger Co")

    response = get_list()
    assert response.status == 200
    assert response.headers["Cache-Control"] == "no-store"
    body = data(response)
    assert set(body) == {"connections", "currentMonth", "maxMonths"}
    assert body["currentMonth"] == "2026-09" and body["maxMonths"] == 12
    assert body["connections"] == [
        {
            "connectionId": mine,
            "companyName": "Mine Co",
            "grantedMonths": [],
            "fullAccess": False,
        }
    ]
    text = response._body_text
    assert "Stranger Co" not in text and "company_id" not in text.lower()


# --- grant / revoke ---


def test_put_grant_and_revoke_drive_the_company_mask(guides):
    owner, _ = guides
    conn = _confirmed(owner)
    company = _company_of(owner, conn)
    user_id = API_USER
    create_tour_entry(
        user_id,
        TourEntryDraft(
            title="PRIVATE-TITLE", company="PRIVATE-CO", location="PRIVATE-PLACE",
            start_date="2026-10-10", end_date="2026-10-11", income=777, source=SOURCE_MINI_APP,
        ),
    )
    granted = put_access(conn, {"grantMonths": ["2026-10", "2026-09"], "revokeMonths": []})
    assert granted.status == 200
    assert granted.headers["Cache-Control"] == "no-store"
    assert data(granted) == {
        "connectionId": conn,
        "grantedMonths": ["2026-09", "2026-10"],
        "fullAccess": False,
    }
    for secret in ("PRIVATE", "777", company):
        assert secret not in granted._body_text
    month = {
        m["month"]: m
        for m in calendar_mask_for_operator(owner, company, "2026-10", "2026-10")["months"]
    }["2026-10"]
    assert month["access"] == "granted" and month["busyDays"] == [10, 11]
    assert data(get_list())["connections"][0]["grantedMonths"] == ["2026-09", "2026-10"]

    # Idempotent repeat, then revoke (immediate on next read).
    assert put_access(conn, {"grantMonths": ["2026-10"]}).status == 200
    revoked = put_access(conn, {"revokeMonths": ["2026-10"]})
    assert data(revoked)["grantedMonths"] == ["2026-09"]
    after = calendar_mask_for_operator(owner, company, "2026-10", "2026-10")["months"][0]
    assert after == {"month": "2026-10", "access": "not_granted"}


def test_not_found_is_identical_for_foreign_unconfirmed_and_unknown(guides):
    owner, stranger = guides
    foreign = _confirmed(stranger)
    invited = _invite(owner)
    declined = _invite(owner)
    decline_connection(owner, declined, decision_event_id=str(uuid4()))
    disconnected = _confirmed(owner)
    receive_connection_disconnect(
        ConnectionDisconnectIntake(
            event_id=str(uuid4()),
            connection_id=disconnected,
            company_id=_company_of(owner, disconnected),
            company_name="Operator Co",
            guide_os_id=owner,
            disconnected_at="2026-09-02T00:00:00+00:00",
        )
    )
    bodies = set()
    for cid in (foreign, invited, declined, disconnected, "unknown-connection-id"):
        response = put_access(cid, {"grantMonths": ["2026-10"]})
        assert response.status == 404
        bodies.add(json.dumps(error(response), sort_keys=True))
    assert len(bodies) == 1
    # The stranger's connection stayed untouched.
    assert data(get_list(OTHER_USER))["connections"][0]["grantedMonths"] == []


@pytest.mark.parametrize(
    ("body", "fragment"),
    [
        ({"grantMonths": ["2026-08"]}, "прошедший"),
        ({"grantMonths": ["2026-9"]}, "ГГГГ-ММ"),
        ({"grantMonths": ["2026-13"]}, "ГГГГ-ММ"),
        ({"grantMonths": ["2026-10"], "revokeMonths": ["2026-10"]}, "ГГГГ-ММ"),
        ({"grantMonths": [f"{2026 + (8 + i) // 12}-{(8 + i) % 12 + 1:02d}" for i in range(25)]}, "Слишком много"),
        ({"grantMonths": "2026-10"}, "Некорректные"),
        ({}, "Некорректные"),
        ({"grantMonths": ["2026-10"], "extra": 1}, "Некорректные"),
        ({"grantMonths": ["2026-10"], "guide_os_id": "x"}, "Некорректные"),
        ({"grantMonths": ["2026-10"], "companyId": "x"}, "Некорректные"),
        ({"grantMonths": [5]}, "ГГГГ-ММ"),
        ({"fullAccess": "yes"}, "Некорректные"),
        ({"fullAccess": None}, "Некорректные"),
        ({"fullAccess": True, "grantMonths": ["2026-10"]}, "Некорректные"),
    ],
)
def test_invalid_bodies_are_russian_validation_errors(guides, body, fragment):
    owner, _ = guides
    conn = _confirmed(owner)
    response = put_access(conn, body)
    assert response.status == 400
    assert error(response)["code"] == "validation_error"
    assert fragment in error(response)["message"]
    assert data(get_list())["connections"][0]["grantedMonths"] == []


def test_put_requires_session_and_json(guides):
    owner, _ = guides
    conn = _confirmed(owner)
    path = f"/app/v1/guide-operator/connections/{conn}/calendar-access"
    assert api("PUT", path, json={"grantMonths": ["2026-10"]}).status == 401
    bad = api("PUT", path, data="not json", headers=_headers())
    assert bad.status == 400


def _mask(guide, company, from_month, to_month):
    result = calendar_mask_for_operator(guide, company, from_month, to_month)
    return {m["month"]: m for m in result["months"]}


def test_full_access_covers_current_and_future_months_and_new_tours(guides):
    owner, _ = guides
    conn = _confirmed(owner)
    other = _confirmed(owner, name="Other Co")
    company = _company_of(owner, conn)

    opened = put_access(conn, {"fullAccess": True})
    assert opened.status == 200
    assert data(opened) == {"connectionId": conn, "grantedMonths": [], "fullAccess": True}
    # A tour added after the consent is visible too, as busy days only.
    create_tour_entry(
        API_USER,
        TourEntryDraft(
            title="PRIVATE-TITLE", company="PRIVATE-CO", location="PRIVATE-PLACE",
            start_date="2028-03-05", end_date="2028-03-06", income=777, source=SOURCE_MINI_APP,
        ),
    )
    assert _mask(owner, company, "2028-03", "2028-03")["2028-03"] == {
        "month": "2028-03", "access": "granted", "busyDays": [5, 6],
    }
    near = _mask(owner, company, "2026-08", "2026-09")
    assert near["2026-08"]["access"] == "not_granted"
    assert near["2026-09"]["access"] == "granted"
    # Only the chosen company.
    flags = {c["connectionId"]: c["fullAccess"] for c in data(get_list())["connections"]}
    assert flags == {conn: True, other: False}
    assert _mask(owner, _company_of(owner, other), "2026-10", "2026-10")["2026-10"] == {
        "month": "2026-10", "access": "not_granted",
    }


def test_full_access_keeps_its_start_when_the_month_changes(guides, monkeypatch):
    owner, _ = guides
    conn = _confirmed(owner)
    company = _company_of(owner, conn)
    assert put_access(conn, {"fullAccess": True}).status == 200
    monkeypatch.setattr(access, "_today", lambda: date(2026, 11, 2))
    assert put_access(conn, {"fullAccess": True}).status == 200
    assert _mask(owner, company, "2026-09", "2026-09")["2026-09"]["access"] == "granted"


def test_closing_full_access_closes_every_month(guides):
    owner, _ = guides
    conn = _confirmed(owner)
    company = _company_of(owner, conn)
    assert put_access(conn, {"grantMonths": ["2026-10"]}).status == 200
    assert put_access(conn, {"fullAccess": True}).status == 200

    # A single month cannot look closed while everything is open.
    refused = put_access(conn, {"revokeMonths": ["2026-10"]})
    assert refused.status == 400
    assert "весь календарь" in error(refused)["message"]

    closed = put_access(conn, {"fullAccess": False})
    assert closed.status == 200
    assert data(closed) == {"connectionId": conn, "grantedMonths": [], "fullAccess": False}
    assert {m["access"] for m in _mask(owner, company, "2026-09", "2027-02").values()} == {
        "not_granted"
    }
    # Months can be opened one by one again.
    again = put_access(conn, {"grantMonths": ["2026-11"]})
    assert data(again)["grantedMonths"] == ["2026-11"]


def test_new_invitation_after_disconnect_starts_closed(guides):
    owner, _ = guides
    company = str(uuid4())
    first = _confirmed(owner, company_id=company, name="Re Co")
    assert put_access(first, {"grantMonths": ["2026-10"]}).status == 200
    assert put_access(first, {"fullAccess": True}).status == 200
    receive_connection_disconnect(
        ConnectionDisconnectIntake(
            event_id=str(uuid4()),
            connection_id=first,
            company_id=company,
            company_name="Re Co",
            guide_os_id=owner,
            disconnected_at="2026-09-02T00:00:00+00:00",
        )
    )
    assert data(get_list())["connections"] == []
    assert put_access(first, {"grantMonths": ["2026-10"]}).status == 404
    with pytest.raises(GuideOperatorDiscoveryNotFoundError):
        calendar_mask_for_operator(owner, company, "2026-10", "2026-10")

    second = _confirmed(owner, company_id=company, name="Re Co",
                        invited_at="2026-09-03T10:00:00+00:00")
    assert second != first
    listed = data(get_list())["connections"]
    assert listed == [
        {
            "connectionId": second,
            "companyName": "Re Co",
            "grantedMonths": [],
            "fullAccess": False,
        }
    ]
    assert put_access(first, {"grantMonths": ["2026-10"]}).status == 404
    mask = calendar_mask_for_operator(owner, company, "2026-10", "2026-10")["months"][0]
    assert mask == {"month": "2026-10", "access": "not_granted"}


def test_old_confirmed_connection_of_same_company_is_not_addressable(guides):
    owner, _ = guides
    company = str(uuid4())
    older = _confirmed(owner, company_id=company, invited_at="2026-09-01T10:00:00+00:00")
    newer = _confirmed(owner, company_id=company, invited_at="2026-09-04T10:00:00+00:00")
    listed = data(get_list())["connections"]
    assert [row["connectionId"] for row in listed] == [newer]
    assert put_access(older, {"grantMonths": ["2026-10"]}).status == 404
    assert put_access(newer, {"grantMonths": ["2026-10"]}).status == 200


def test_grant_logs_contain_only_counts_and_months(guides, caplog):
    owner, _ = guides
    conn = _confirmed(owner, name="Secret Name Co")
    with caplog.at_level("DEBUG"):
        assert put_access(conn, {"grantMonths": ["2026-10"]}).status == 200
    ours = [
        r.getMessage()
        for r in caplog.records
        if r.name == "guide_os.guide_operator_calendar_access"
    ]
    assert ours == ["calendar access updated grants=1 revokes=0 months=2026-10"]
    assert "Secret Name Co" not in caplog.text
