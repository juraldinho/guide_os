"""EX-2: Guide Exchange on Guide OS - intake, free rule, visibility, responses, lapse.

Shared fixtures ``tests/contracts/guide_request_*.json`` are byte-for-byte copies of the
Guide Operator fixtures and are used unchanged as the wire format.
"""

from __future__ import annotations

import asyncio
import copy
import json
from datetime import datetime, timedelta, timezone
from pathlib import Path
from uuid import uuid4

import jwt
import pytest
from aiohttp.test_utils import TestClient, TestServer

from database.db import get_connection, init_db, run_write_with_retry
from database.queries import (
    get_guide_os_id,
    is_guide_operator_guide_notification_current,
    register_user,
)
from services import guide_exchange_service as exchange
from services.guide_operator_assignment_service import (
    AssignmentOfferIntake,
    accept_assignment,
    receive_assignment_offer,
)
from services.guide_operator_connection_service import (
    ConnectionDisconnectIntake,
    ensure_confirmed_connection_for_tests,
    receive_connection_disconnect,
)
from services.guide_operator_notification_delivery import guide_request_notification_content
from services.guide_operator_outbound_delivery import deliver_one
from services.guide_operator_outbound_settings import GuideOperatorOutboundSettings
from services.guide_operator_outbound_worker import (
    GuideOperatorOutboundDeliveryWorker,
    GuideOperatorOutboundWorkerSettings,
)
from services.guide_operator_service_auth_settings import (
    GuideOperatorServiceAuthSettings,
    reset_guide_operator_service_auth_for_tests,
)
from services.guide_operator_service_jwt import (
    OUTBOUND_AUDIENCE,
    SCOPE_GUIDE_REQUESTS_RESPOND,
    SCOPE_GUIDE_REQUESTS_WRITE,
    SCOPE_OFFERS_WRITE,
)
from services.miniapp_api_settings import MiniAppApiSettings
from services.tour_service import TourEntryDraft, create_tour_entry
from tests.test_guide_operator_integration_http import (
    INBOUND_KID,
    FrozenClock,
    _pem_pair,
    mint_token,
)
from tests.test_guide_operator_outbound_delivery import FakeHttp, _ack
from utils.constants import ENTRY_TYPE_DAY_OFF, STATUS_CONFIRMED
from web_api.app import create_miniapp_api_app
from web_api.auth import dev_session_token
from web_api.guide_operator_integration import create_guide_operator_integration_app

CONTRACTS = Path(__file__).resolve().parent / "contracts"
NOW = datetime(2027, 1, 5, 10, 0, 0, tzinfo=timezone.utc)
GUIDE_A = "33333333-3333-4333-8333-333333333333"
COMPANY = "44444444-4444-4444-8444-444444444444"
CONNECTION = "55555555-5555-4555-8555-555555555555"
RECIPIENT = "11111111-1111-4111-8111-111111111111"
USER_A, USER_B, USER_C = 846001, 846002, 846003
OUTBOUND_KID = "guide-os-test-key-01"


def fixture(name: str) -> dict:
    return json.loads((CONTRACTS / f"guide_request_{name}_v1.json").read_text("utf-8"))


def run(awaitable):
    return asyncio.run(awaitable)


class Clock:
    def __init__(self) -> None:
        self.now = NOW

    def __call__(self) -> datetime:
        return self.now


@pytest.fixture
def clock(monkeypatch) -> Clock:
    current = Clock()
    monkeypatch.setattr(exchange, "_now", current)
    return current


@pytest.fixture
def keys():
    return _pem_pair()


@pytest.fixture
def auth(keys):
    return GuideOperatorServiceAuthSettings.enabled_with(
        app_env="test",
        public_keys={INBOUND_KID: keys[1]},
        signing_kid=OUTBOUND_KID,
        signing_private_key_pem=_pem_pair()[0],
    )


@pytest.fixture(autouse=True)
def _env(monkeypatch, clock):
    reset_guide_operator_service_auth_for_tests()
    monkeypatch.setenv(exchange.FLAG, "true")
    init_db()
    yield
    reset_guide_operator_service_auth_for_tests()


def _user(user_id: int, guide_os_id: str | None = None) -> str:
    if guide_os_id is None:
        register_user(user_id)
        identity = get_guide_os_id(user_id)
        assert identity
        return identity

    def insert(conn):
        conn.execute(
            "INSERT INTO users(user_id, guide_os_id) VALUES (?, ?)", (user_id, guide_os_id)
        )

    run_write_with_retry(insert)
    return guide_os_id


@pytest.fixture
def guide_a() -> str:
    identity = _user(USER_A, GUIDE_A)
    ensure_confirmed_connection_for_tests(
        identity, connection_id=CONNECTION, company_id=COMPANY, company_name="Silk Road Tours"
    )
    return identity


def _connected_guide(user_id: int) -> tuple[str, str]:
    identity = _user(user_id)
    connection_id = str(uuid4())
    ensure_confirmed_connection_for_tests(
        identity, connection_id=connection_id, company_id=COMPANY, company_name="Silk Road Tours"
    )
    return identity, connection_id


def _published_for(guide_os_id: str, connection_id: str, *, recipient_id: str | None = None,
                   name: str = "published") -> dict:
    envelope = fixture(name)
    envelope["event_id"] = str(uuid4())
    envelope["payload"].update(
        guide_os_id=guide_os_id,
        guide_connection_id=connection_id,
        recipient_id=recipient_id or str(uuid4()),
    )
    return envelope


def _busy(user_id: int, day: str, **overrides) -> None:
    draft = TourEntryDraft(
        title="Personal tour", company="Own", location="Tashkent",
        start_date=day, end_date=day, status=STATUS_CONFIRMED, **overrides,
    )
    create_tour_entry(user_id, draft)


def _rows(sql: str, params=()) -> list[dict]:
    conn = get_connection()
    try:
        return [dict(row) for row in conn.execute(sql, params).fetchall()]
    finally:
        conn.close()


def _notifications(guide_os_id: str) -> list[dict]:
    return _rows(
        "SELECT * FROM guide_operator_guide_notifications WHERE guide_os_id=? "
        "AND notification_type LIKE 'guide_request_%' ORDER BY id",
        (guide_os_id,),
    )


def _outbox(recipient_id: str) -> list[dict]:
    rows = _rows(
        "SELECT * FROM guide_operator_outbox WHERE aggregate_id=? ORDER BY id", (recipient_id,)
    )
    return [{**row, "payload": json.loads(row["payload_json"])} for row in rows]


# --- integration HTTP -------------------------------------------------------------------


def _post(auth, keys, calls: list[tuple[str, dict | str, str]]):
    """POST ``(path, body, scope)`` calls with real signed tokens against one app."""

    async def _run():
        app = create_guide_operator_integration_app(
            auth_settings=auth, clock=FrozenClock()
        )
        out = []
        async with TestClient(TestServer(app)) as client:
            for path, body, scope in calls:
                token = mint_token(keys[0], scope=scope)
                response = await client.post(
                    path,
                    data=body if isinstance(body, str) else json.dumps(body),
                    headers={
                        "Authorization": f"Bearer {token}",
                        "Content-Type": "application/json",
                    },
                )
                out.append((response.status, json.loads(await response.text())))
        return out

    return run(_run())


def _published_path(envelope: dict) -> str:
    return f"/integration/v1/guide-request-recipients/{envelope['payload']['recipient_id']}/published"


def _state_path(envelope: dict) -> str:
    return f"/integration/v1/guide-request-recipients/{envelope['payload']['recipient_id']}/state"


def publish(auth, keys, envelope: dict) -> tuple[int, dict]:
    return _post(auth, keys, [(_published_path(envelope), envelope, SCOPE_GUIDE_REQUESTS_WRITE)])[0]


def change(auth, keys, envelope: dict) -> tuple[int, dict]:
    return _post(auth, keys, [(_state_path(envelope), envelope, SCOPE_GUIDE_REQUESTS_WRITE)])[0]


def _state(recipient_id: str, guide_os_id: str, state: str, seq: int, *,
           reason: str | None = None, assignment_id: str | None = None) -> dict:
    envelope = fixture("state_changed")
    envelope["event_id"] = str(uuid4())
    envelope["payload"].update(
        recipient_id=recipient_id, guide_os_id=guide_os_id, state=state, state_seq=seq,
        close_reason=reason, assignment_id=assignment_id,
    )
    return envelope


def test_shared_fixtures_match_the_contract_key_sets() -> None:
    for name in ("published", "published_other"):
        payload = fixture(name)["payload"]
        assert set(payload) == exchange.PUBLISHED_KEYS
        exchange.validate_published_payload(payload, recipient_id=payload["recipient_id"])
    for name in ("state_changed", "state_closed"):
        payload = fixture(name)["payload"]
        assert set(payload) == exchange.STATE_CHANGED_KEYS
        exchange.validate_state_changed_payload(payload, recipient_id=payload["recipient_id"])
    for name in ("response", "response_withdraw"):
        assert set(fixture(name)["payload"]) == exchange.RESPONSE_KEYS


def test_published_intake_answers_identically_for_free_and_busy_guides(auth, keys, guide_a):
    guide_b, connection_b = _connected_guide(USER_B)
    _busy(USER_B, "2027-01-11")
    free = fixture("published")
    busy = _published_for(guide_b, connection_b)

    (status_a, body_a), (status_b, body_b) = _post(auth, keys, [
        (_published_path(free), free, SCOPE_GUIDE_REQUESTS_WRITE),
        (_published_path(busy), busy, SCOPE_GUIDE_REQUESTS_WRITE),
    ])

    assert status_a == status_b == 200
    for body, envelope in ((body_a, free), (body_b, busy)):
        assert body["data"] == {
            "status": "applied",
            "eventId": envelope["event_id"],
            "eventType": "guide_request.published.v1",
            "replayed": False,
        }
    assert set(body_a) == set(body_b)
    received = _notifications(guide_a)
    assert [row["notification_type"] for row in received] == ["guide_request_received"]
    assert received[0]["guide_request_recipient_id"] == RECIPIENT
    assert received[0]["deep_link_target"] == f"guide_operator:guide_request:{RECIPIENT}"
    assert received[0]["connection_id"] is None and received[0]["assignment_id"] is None
    assert _notifications(guide_b) == []
    stored = _rows("SELECT recipient_id, state, day_count, average_usd_cents, notified_at "
                   "FROM guide_exchange_requests ORDER BY recipient_id")
    assert len(stored) == 2
    row_a = next(row for row in stored if row["recipient_id"] == RECIPIENT)
    assert row_a["state"] == "open" and row_a["day_count"] == 3
    assert row_a["average_usd_cents"] == 11667
    assert row_a["notified_at"] is not None
    assert next(row for row in stored if row["recipient_id"] != RECIPIENT)["notified_at"] is None


def test_published_after_deadline_is_stored_without_notification(auth, keys, guide_a, clock):
    clock.now = datetime(2027, 1, 9, tzinfo=timezone.utc)
    assert publish(auth, keys, fixture("published"))[0] == 200
    assert _notifications(guide_a) == []
    assert len(_rows("SELECT * FROM guide_exchange_requests")) == 1


def test_published_replay_conflict_and_stale(auth, keys, guide_a):
    envelope = fixture("published")
    first, replay = _post(auth, keys, [
        (_published_path(envelope), envelope, SCOPE_GUIDE_REQUESTS_WRITE),
        (_published_path(envelope), envelope, SCOPE_GUIDE_REQUESTS_WRITE),
    ])
    assert first[0] == replay[0] == 200
    assert replay[1]["data"]["replayed"] is True and replay[1]["data"]["status"] == "replayed"

    altered = copy.deepcopy(envelope)
    altered["payload"]["description"] = "Другой текст."
    assert publish(auth, keys, altered)[0] == 409

    fresh = copy.deepcopy(envelope)
    fresh["event_id"] = str(uuid4())
    status, body = publish(auth, keys, fresh)
    assert status == 200 and body["data"]["status"] == "applied"
    inbox = _rows("SELECT result FROM guide_exchange_inbox ORDER BY received_at, event_id")
    assert sorted(row["result"] for row in inbox) == ["applied", "stale"]
    assert len(_notifications(guide_a)) == 1


def test_unknown_foreign_and_unconfirmed_recipients_answer_the_same_404(auth, keys, guide_a):
    stranger = _user(USER_C)
    cases = []
    wrong_guide = fixture("published")
    wrong_guide["payload"]["guide_os_id"] = stranger
    cases.append(wrong_guide)
    wrong_company = fixture("published")
    wrong_company["payload"]["company_id"] = str(uuid4())
    cases.append(wrong_company)
    wrong_connection = fixture("published")
    wrong_connection["payload"]["guide_connection_id"] = str(uuid4())
    cases.append(wrong_connection)
    unknown_guide = fixture("published")
    unknown_guide["payload"]["guide_os_id"] = str(uuid4())
    cases.append(unknown_guide)
    results = _post(auth, keys, [
        (_published_path(case), case, SCOPE_GUIDE_REQUESTS_WRITE) for case in cases
    ])
    assert {status for status, _ in results} == {404}
    assert len({json.dumps(body["error"], sort_keys=True) for _, body in results}) == 1
    assert _rows("SELECT * FROM guide_exchange_requests") == []

    receive_connection_disconnect(
        ConnectionDisconnectIntake(
            event_id=str(uuid4()), connection_id=CONNECTION, company_id=COMPANY,
            company_name="Silk Road Tours", guide_os_id=guide_a,
            disconnected_at="2027-01-01T00:00:00+00:00",
        )
    )
    status, body = publish(auth, keys, fixture("published"))
    assert status == 404 and body["error"] == results[0][1]["error"]


def test_state_changed_before_published_is_retryable_then_applies(auth, keys, guide_a):
    selected = fixture("state_changed")
    assert change(auth, keys, selected)[0] == 503
    assert _rows("SELECT * FROM guide_exchange_inbox") == []
    assert publish(auth, keys, fixture("published"))[0] == 200
    status, body = change(auth, keys, selected)
    assert status == 200 and body["data"]["replayed"] is False
    row = _rows("SELECT * FROM guide_exchange_requests")[0]
    assert row["state"] == "you_selected" and row["state_seq"] == 2
    assert row["assignment_id"] == selected["payload"]["assignment_id"]

    closed = fixture("state_closed")
    assert change(auth, keys, closed)[0] == 200
    older = _state(RECIPIENT, guide_a, "open", 2)
    later = _state(RECIPIENT, guide_a, "open", 9)
    for envelope in (older, later):
        status, body = change(auth, keys, envelope)
        assert status == 200 and body["data"]["status"] == "applied"
    row = _rows("SELECT * FROM guide_exchange_requests")[0]
    assert (row["state"], row["close_reason"], row["state_seq"]) == ("closed", "offer_declined", 3)
    results = [row["result"] for row in _rows(
        "SELECT result FROM guide_exchange_inbox WHERE event_type=? ORDER BY rowid",
        ("guide_request.state_changed.v1",),
    )]
    assert results == ["applied", "applied", "stale", "stale"]
    assert change(auth, keys, closed)[1]["data"]["replayed"] is True


def test_state_changed_for_another_guide_is_404(auth, keys, guide_a):
    publish(auth, keys, fixture("published"))
    foreign = _state(RECIPIENT, str(uuid4()), "guide_selected", 2)
    assert change(auth, keys, foreign)[0] == 404


def test_flag_off_answers_503_and_stores_nothing(auth, keys, guide_a, monkeypatch):
    monkeypatch.delenv(exchange.FLAG)
    results = _post(auth, keys, [
        (_published_path(fixture("published")), fixture("published"), SCOPE_GUIDE_REQUESTS_WRITE),
        (_state_path(fixture("state_changed")), fixture("state_changed"),
         SCOPE_GUIDE_REQUESTS_WRITE),
    ])
    assert [status for status, _ in results] == [503, 503]
    assert _rows("SELECT * FROM guide_exchange_requests") == []
    assert _rows("SELECT * FROM guide_exchange_inbox") == []
    assert _notifications(guide_a) == []


def test_wrong_scope_and_bad_payload_are_rejected(auth, keys, guide_a):
    envelope = fixture("published")
    extra = copy.deepcopy(envelope)
    extra["payload"]["tour_title"] = "secret"
    mismatch = copy.deepcopy(envelope)
    mismatch["payload"]["total_usd"] = 351
    wrong_type = copy.deepcopy(envelope)
    wrong_type["event_type"] = "guide_request.state_changed.v1"
    results = _post(auth, keys, [
        (_published_path(envelope), envelope, SCOPE_OFFERS_WRITE),
        (_published_path(extra), extra, SCOPE_GUIDE_REQUESTS_WRITE),
        (_published_path(mismatch), mismatch, SCOPE_GUIDE_REQUESTS_WRITE),
        (_published_path(wrong_type), wrong_type, SCOPE_GUIDE_REQUESTS_WRITE),
        ("/integration/v1/guide-request-recipients/other/published", envelope,
         SCOPE_GUIDE_REQUESTS_WRITE),
    ])
    assert [status for status, _ in results] == [401, 400, 400, 400, 400]
    assert _rows("SELECT * FROM guide_exchange_requests") == []


@pytest.mark.parametrize("reason", ["filled", "cancelled", "offer_declined"])
def test_closing_the_chosen_row_keeps_its_assignment_id(auth, keys, published, reason):
    _respond(published)
    selected = fixture("state_changed")
    assignment_id = selected["payload"]["assignment_id"]
    assert change(auth, keys, selected)[0] == 200
    assert change(auth, keys, _state(published, GUIDE_A, "closed", 3, reason=reason))[0] == 200
    row = _rows("SELECT state, close_reason, assignment_id FROM guide_exchange_requests")[0]
    assert (row["state"], row["close_reason"]) == ("closed", reason)
    assert row["assignment_id"] == assignment_id
    view = app_call("GET", f"{BASE}/{published}")[1]["data"]
    assert (view["state"], view["assignmentId"]) == ("closed", assignment_id)


@pytest.mark.parametrize("before", ["open", "guide_selected"])
def test_closing_a_row_of_a_guide_who_was_not_chosen_has_no_assignment_id(
    auth, keys, published, before
):
    _respond(published)
    seq = 2
    if before == "guide_selected":
        change(auth, keys, _state(published, GUIDE_A, "guide_selected", seq))
        seq += 1
    assert change(auth, keys, _state(published, GUIDE_A, "closed", seq, reason="filled"))[0] == 200
    view = app_call("GET", f"{BASE}/{published}")[1]["data"]
    assert (view["state"], view["closeReason"], view["assignmentId"]) == ("closed", "filled", None)


def test_reopening_a_chosen_row_clears_its_assignment_id(auth, keys, published):
    change(auth, keys, fixture("state_changed"))
    assert change(auth, keys, _state(published, GUIDE_A, "open", 3))[0] == 200
    assert _rows("SELECT assignment_id FROM guide_exchange_requests")[0]["assignment_id"] is None


# --- free rule --------------------------------------------------------------------------


def test_free_rule_uses_the_acceptance_conflict_check(guide_a):
    days = ["2027-01-10", "2027-01-12"]
    assert exchange.guide_free_on_dates(USER_A, days) is True
    _busy(USER_A, "2027-01-11")  # gap between non-contiguous request days
    assert exchange.guide_free_on_dates(USER_A, days) is True
    _busy(USER_A, "2027-01-12", start_time="09:00", end_time="11:00")  # short tour with times
    assert exchange.guide_free_on_dates(USER_A, days) is False
    assert exchange.guide_free_on_dates(USER_A, ["2027-01-10"]) is True
    draft = TourEntryDraft(title="", company="", location="", start_date="2027-01-10",
                           end_date="2027-01-10", entry_type=ENTRY_TYPE_DAY_OFF)
    create_tour_entry(USER_A, draft)
    assert exchange.guide_free_on_dates(USER_A, ["2027-01-10"]) is False


def _offer(guide_os_id: str, start: str, end: str) -> str:
    assignment_id = str(uuid4())
    receive_assignment_offer(AssignmentOfferIntake(
        event_id=str(uuid4()), assignment_id=assignment_id, guide_os_id=guide_os_id,
        company_id=COMPANY, company_name="Silk Road Tours", guide_connection_id=CONNECTION,
        role="main_guide", start_date=start, end_date=end,
        working_package={
            "tour": {"title": "Offer tour", "city_or_route": "Samarkand"},
            "assignment": {"id": assignment_id, "guide_os_id": guide_os_id,
                           "role": "main_guide", "start_date": start, "end_date": end},
            "days": [{"date": start, "title": "Day", "city_or_route": "Samarkand"}],
            "group_summary": "5 pax",
        },
        offered_at="2027-01-02T10:00:00+00:00",
    ))
    return assignment_id


def test_pending_offer_is_free_and_accepted_projection_is_busy(guide_a):
    assignment_id = _offer(guide_a, "2027-01-10", "2027-01-10")
    assert exchange.guide_free_on_dates(USER_A, ["2027-01-10"]) is True
    accept_assignment(guide_a, assignment_id, decision_event_id=str(uuid4()))
    assert exchange.guide_free_on_dates(USER_A, ["2027-01-10"]) is False


# --- Mini App ---------------------------------------------------------------------------


def _miniapp_settings() -> MiniAppApiSettings:
    return MiniAppApiSettings(
        enabled=True, dev_auth=True, bot_token="7000000000:TEST_guide_exchange_token",
        session_ttl_seconds=3600, initdata_max_age_seconds=86400, allowlist=frozenset(),
    )


def app_calls(calls: list[tuple[str, str, int, dict | None]]):
    async def _run():
        out = []
        async with TestClient(TestServer(create_miniapp_api_app(_miniapp_settings()))) as client:
            for method, path, user_id, body in calls:
                response = await client.request(
                    method, path, json=body,
                    headers={"Authorization": f"Bearer {dev_session_token(user_id)}"},
                )
                out.append((response.status, json.loads(await response.text())))
        return out

    return run(_run())


def app_call(method: str, path: str, user_id: int = USER_A, body: dict | None = None):
    return app_calls([(method, path, user_id, body)])[0]


BASE = "/app/v1/guide-operator/requests"


def _respond(recipient_id: str, *, kind="counter", total=420, comment="Могу.",
             decision=None, user_id=USER_A, spoof=None):
    body = {"decisionEventId": decision or str(uuid4()), "kind": kind, "totalUsd": total,
            "comment": comment, **(spoof or {})}
    return app_call("POST", f"{BASE}/{recipient_id}/respond", user_id, body)


@pytest.fixture
def published(auth, keys, guide_a) -> str:
    assert publish(auth, keys, fixture("published"))[0] == 200
    return RECIPIENT


def test_list_and_detail_expose_only_the_contract_fields(published):
    status, body = app_call("GET", BASE)
    assert status == 200
    [item] = body["data"]["requests"]
    assert set(item) == {
        "recipientId", "companyName", "role", "roleOtherLabel", "days", "totalUsd",
        "averageUsd", "dayCount", "cityCodes", "customCities", "language", "groupSize",
        "description", "responseDeadline", "state", "closeReason", "assignmentId",
        "myResponse",
    }
    assert item["days"][2] == {"date": "2027-01-12", "amountUsd": 150}
    assert (item["totalUsd"], item["averageUsd"], item["dayCount"]) == (350, 116.67, 3)
    assert item["myResponse"]["state"] == "none"
    status, detail = app_call("GET", f"{BASE}/{published}")
    assert status == 200 and detail["data"] == item


def test_busy_expired_foreign_and_disconnected_rows_are_invisible(published, clock):
    unknown = app_call("GET", f"{BASE}/{uuid4()}")
    _connected_guide(USER_B)
    foreign = app_call("GET", f"{BASE}/{published}", USER_B)
    assert unknown[0] == foreign[0] == 404 and unknown[1]["error"] == foreign[1]["error"]
    assert app_call("GET", BASE, USER_B)[1]["data"]["requests"] == []

    clock.now = datetime(2027, 1, 9, tzinfo=timezone.utc)
    assert app_call("GET", BASE)[1]["data"]["requests"] == []
    expired = app_call("GET", f"{BASE}/{published}")
    assert expired[0] == 404 and expired[1]["error"] == unknown[1]["error"]
    clock.now = NOW

    _busy(USER_A, "2027-01-11")
    assert app_call("GET", BASE)[1]["data"]["requests"] == []
    assert app_call("GET", f"{BASE}/{published}")[0] == 404


def test_respond_writes_one_outbox_row_and_replays_by_decision_id(published):
    decision = str(uuid4())
    status, body = _respond(published, decision=decision, spoof={"guideOsId": str(uuid4())})
    assert status == 200 and body["data"]["replayed"] is False
    assert body["data"]["myResponse"]["state"] == "active"
    assert body["data"]["myResponse"]["totalUsd"] == 420
    assert body["data"]["myResponse"]["averageUsd"] == 140.0
    [row] = _outbox(published)
    assert row["event_type"] == "guide_request.response.v1"
    assert row["aggregate_type"] == "guide_request_recipient"
    assert set(row["payload"]) == set(fixture("response")["payload"])
    expected = {k: v for k, v in fixture("response")["payload"].items()
                if k not in {"response_id", "occurred_at"}}
    expected["comment"] = "Могу."
    assert {k: row["payload"][k] for k in expected} == expected

    replay = _respond(published, decision=decision)
    assert replay[0] == 200 and replay[1]["data"]["replayed"] is True
    assert len(_outbox(published)) == 1
    assert _respond(published, decision=decision, total=430)[0] == 409
    again = _respond(published)
    assert again[0] == 409 and again[1]["error"]["code"] == "response_exists"


def test_respond_validates_the_amount(published):
    assert _respond(published, kind="accept_rate", total=349)[0] == 400
    assert _respond(published, kind="counter", total=350)[0] == 400
    assert _respond(published, kind="counter", total=0)[0] == 400
    assert _respond(published, comment="x" * 501)[0] == 400
    assert _respond(published, kind="maybe")[0] == 400
    ok = _respond(published, kind="accept_rate", total=350, comment="  ")
    assert ok[0] == 200 and ok[1]["data"]["myResponse"]["comment"] is None
    assert _outbox(published)[0]["payload"]["kind"] == "accept_rate"


def test_respond_while_busy_is_refused_and_the_row_disappears(published):
    _busy(USER_A, "2027-01-10")
    status, body = _respond(published)
    assert status == 409 and body["error"]["code"] == "request_not_available"
    assert _outbox(published) == []
    assert app_call("GET", BASE)[1]["data"]["requests"] == []


def test_respond_needs_an_open_request_before_the_deadline(auth, keys, published, clock):
    clock.now = datetime(2027, 1, 8, 19, 0, 1, tzinfo=timezone.utc)
    assert _respond(published)[1]["error"]["code"] == "request_not_available"
    clock.now = NOW
    change(auth, keys, _state(published, GUIDE_A, "guide_selected", 2))
    assert _respond(published)[1]["error"]["code"] == "request_not_available"


def test_withdraw_emits_the_next_sequence_and_replays(published):
    _respond(published)
    decision = str(uuid4())
    first = app_call("POST", f"{BASE}/{published}/withdraw", body={"decisionEventId": decision})
    again = app_call("POST", f"{BASE}/{published}/withdraw", body={"decisionEventId": decision})
    assert first[0] == again[0] == 200
    assert first[1]["data"]["myResponse"]["state"] == "withdrawn"
    assert again[1]["data"]["replayed"] is True
    rows = _outbox(published)
    assert [(r["payload"]["action"], r["payload"]["response_seq"]) for r in rows] == [
        ("respond", 1), ("withdraw", 2)]
    assert set(rows[1]["payload"]) == set(fixture("response_withdraw")["payload"])
    assert {rows[1]["payload"][k] for k in ("kind", "total_usd", "comment")} == {None}
    nothing = app_call("POST", f"{BASE}/{published}/withdraw",
                       body={"decisionEventId": str(uuid4())})
    assert nothing[0] == 409
    # A withdrawn guide may respond again while the request is open.
    assert _respond(published)[0] == 200
    assert _outbox(published)[-1]["payload"]["response_seq"] == 3


def test_mini_app_routes_are_unavailable_with_the_flag_off(published, monkeypatch):
    monkeypatch.delenv(exchange.FLAG)
    results = app_calls([
        ("GET", BASE, USER_A, None),
        ("GET", f"{BASE}/{published}", USER_A, None),
        ("POST", f"{BASE}/{published}/respond", USER_A,
         {"decisionEventId": str(uuid4()), "kind": "counter", "totalUsd": 420}),
        ("POST", f"{BASE}/{published}/withdraw", USER_A, {"decisionEventId": str(uuid4())}),
    ])
    assert {status for status, _ in results} == {503}
    assert _outbox(published) == []


# --- lapse ------------------------------------------------------------------------------


def test_sweep_emits_exactly_one_lapse_and_keeps_the_row_visible(published):
    _respond(published)
    assert exchange.sweep_lapsed_responses() == 0
    _busy(USER_A, "2027-01-12")
    assert exchange.sweep_lapsed_responses() == 1
    assert exchange.sweep_lapsed_responses() == 0
    rows = _outbox(published)
    assert [r["payload"]["action"] for r in rows] == ["respond", "lapse"]
    assert rows[1]["payload"]["response_seq"] == 2
    [item] = app_call("GET", BASE)[1]["data"]["requests"]
    assert item["myResponse"]["state"] == "lapsed"
    assert len(_outbox(published)) == 2


def test_lazy_lapse_on_read_and_respond_again_when_free(published):
    _respond(published)
    _busy(USER_A, "2027-01-10")
    detail = app_call("GET", f"{BASE}/{published}")
    assert detail[0] == 200 and detail[1]["data"]["myResponse"]["state"] == "lapsed"
    app_call("GET", BASE)
    assert [r["payload"]["action"] for r in _outbox(published)] == ["respond", "lapse"]


def test_sweep_skips_selected_guides_and_is_off_with_the_flag(auth, keys, published, monkeypatch):
    _respond(published)
    change(auth, keys, fixture("state_changed"))  # you_selected
    _busy(USER_A, "2027-01-10")
    assert exchange.sweep_lapsed_responses() == 0
    monkeypatch.delenv(exchange.FLAG)
    assert exchange.sweep_lapsed_responses() == 0


def test_outbound_worker_runs_the_sweep_at_most_every_five_minutes(published, monkeypatch, auth):
    _respond(published)
    _busy(USER_A, "2027-01-11")
    calls = []
    monkeypatch.setattr(
        "services.guide_operator_outbound_worker.sweep_lapsed_responses",
        lambda: calls.append(1) or 0,
    )
    assert auth.outbound is not None
    outbound = GuideOperatorOutboundSettings.enabled_with(
        app_env="test", base_url="https://operator.test", outbound_jwt=auth.outbound
    )
    worker = GuideOperatorOutboundDeliveryWorker(
        settings=GuideOperatorOutboundWorkerSettings.enabled_with(
            once=True, poll_interval_seconds=5.0, batch_size=1, outbound=outbound
        ),
        outbound_settings=outbound,
        http_client=FakeHttp(),
    )
    worker.run_cycle()
    worker.run_cycle()
    assert calls == [1]


# --- notifications ----------------------------------------------------------------------


def test_closed_notification_goes_only_to_responders(auth, keys, published):
    guide_b, connection_b = _connected_guide(USER_B)
    other = _published_for(guide_b, connection_b)
    publish(auth, keys, other)
    _respond(published)
    change(auth, keys, _state(published, GUIDE_A, "guide_selected", 2))
    change(auth, keys, _state(other["payload"]["recipient_id"], guide_b, "guide_selected", 2))
    kinds_a = [row["notification_type"] for row in _notifications(GUIDE_A)]
    assert kinds_a == ["guide_request_received", "guide_request_closed"]
    assert [row["notification_type"] for row in _notifications(guide_b)] == [
        "guide_request_received"]
    closed = _notifications(GUIDE_A)[1]
    now = NOW.isoformat()
    assert is_guide_operator_guide_notification_current(
        notification_id=closed["id"], now_iso=now) is True
    text, _url, _button = guide_request_notification_content(closed, "https://app.test")
    assert text == "По запросу Silk Road Tours на 10.01, 11.01, 12.01 выбран другой гид."
    change(auth, keys, _state(published, GUIDE_A, "open", 3))
    assert is_guide_operator_guide_notification_current(
        notification_id=closed["id"], now_iso=now) is False
    change(auth, keys, _state(published, GUIDE_A, "closed", 4, reason="cancelled"))
    latest = _notifications(GUIDE_A)[-1]
    assert latest["notification_type"] == "guide_request_closed"
    assert guide_request_notification_content(latest, "https://app.test")[0] == (
        "Запрос Silk Road Tours на 10.01, 11.01, 12.01 отменён.")


def test_received_notification_text_and_relevance(published, auth, keys):
    [row] = _notifications(GUIDE_A)
    text, url, button = guide_request_notification_content(row, "https://app.test")
    assert text == (
        "Silk Road Tours ищет гида на 10.01, 11.01, 12.01, оплата 350 $ (≈ 117 $ в день). "
        "Откройте запрос в приложении."
    )
    assert url == "https://app.test" and button
    assert is_guide_operator_guide_notification_current(
        notification_id=row["id"], now_iso=NOW.isoformat()) is True
    assert is_guide_operator_guide_notification_current(
        notification_id=row["id"], now_iso="2027-01-09T00:00:00+00:00") is False


# --- outbound delivery with the shared fixture -----------------------------------------


def test_response_fixture_is_delivered_to_the_operator_route_with_a_real_token(guide_a, auth):
    envelope = fixture("response")
    payload = envelope["payload"]

    def insert(conn):
        conn.execute(
            "INSERT INTO guide_operator_outbox(event_id,event_type,aggregate_type,aggregate_id,"
            "guide_os_id,payload_json,created_at,attempt_count) VALUES (?,?,?,?,?,?,?,0)",
            (envelope["event_id"], envelope["event_type"], "guide_request_recipient",
             payload["recipient_id"], payload["guide_os_id"],
             json.dumps(payload, ensure_ascii=False, sort_keys=True), envelope["occurred_at"]),
        )

    run_write_with_retry(insert)
    assert auth.outbound is not None
    settings = GuideOperatorOutboundSettings.enabled_with(
        app_env="test", base_url="https://operator.test", outbound_jwt=auth.outbound
    )
    http = FakeHttp()
    http.queue(_ack(envelope["event_id"], envelope["event_type"]))
    result = deliver_one(
        settings=settings, clock=FrozenClock(), http_client=http,
        event_id=envelope["event_id"], random_bytes=lambda n: b"\x02" * n,
    )
    assert result is not None and result.outcome == "delivered"
    [call] = http.calls
    assert call["url"] == (
        f"https://operator.test/integration/v1/guide-request-recipients/{RECIPIENT}/response"
    )
    assert json.loads(call["body"]) == envelope
    claims = jwt.decode(call["authorization"][7:], options={"verify_signature": False})
    assert claims["scope"] == SCOPE_GUIDE_REQUESTS_RESPOND
    assert claims["sub"] == GUIDE_A and claims["aud"] == OUTBOUND_AUDIENCE


def test_respond_payload_round_trips_through_delivery(published, auth):
    _respond(published, kind="counter", total=420, comment="Могу все три дня.")
    [row] = _outbox(published)
    assert auth.outbound is not None
    settings = GuideOperatorOutboundSettings.enabled_with(
        app_env="test", base_url="https://operator.test", outbound_jwt=auth.outbound
    )
    http = FakeHttp()
    http.queue(_ack(row["event_id"], row["event_type"]))
    result = deliver_one(settings=settings, clock=FrozenClock(), http_client=http,
                         event_id=row["event_id"], random_bytes=lambda n: b"\x03" * n)
    assert result is not None and result.outcome == "delivered"
    sent = json.loads(http.calls[0]["body"])
    assert set(sent) == set(fixture("response"))
    assert set(sent["payload"]) == set(fixture("response")["payload"])
    assert sent["payload"]["occurred_at"] == (NOW).isoformat()
    assert datetime.fromisoformat(sent["occurred_at"]) == NOW - timedelta(0)
