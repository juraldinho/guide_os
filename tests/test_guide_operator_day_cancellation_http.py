"""Both HTTP entry points of day cancellation, over real v2 intake."""

from uuid import uuid4

from services.guide_operator_cancellation_service import FLAG
from services.guide_operator_service_jwt import SCOPE_CANCELLATIONS_WRITE, SCOPE_OFFERS_WRITE
from tests.test_guide_operator_assignment_v2_contract import NOW, published
from tests.test_guide_operator_assignment_v2_http import post
from tests.test_guide_operator_assignment_v2_intake import receive, seed
from tests.test_guide_operator_daily_projections import rows, state
from tests.test_guide_operator_integration_http import (
    _reset_db_and_auth,
    auth_settings,
    clock,
    keys,
    mint_token,
    outbound_private,
)
from tests.test_miniapp_guide_operator_explicit_lifecycle import call, decision

__all__ = ["_reset_db_and_auth", "auth_settings", "clock", "keys", "outbound_private"]


def accepted():
    event = seed()
    receive(event)
    assert decision(event, "accept")[0] == 200
    return event


def day_ids(event):
    return [d["tour_day_id"] for d in event["payload"]["working_package"]["days"]]


def cancel(event, **body):
    return call(
        event,
        "cancel-days",
        body={"decisionEventId": str(uuid4()), "reason": "Заболел", **body},
    )


def test_guide_route_is_gated_validates_and_applies(monkeypatch):
    monkeypatch.delenv(FLAG, raising=False)
    event = accepted()
    identity = event["payload"]["assignment_id"]
    first = day_ids(event)[0]
    assert cancel(event, dayIds=[first])[0] == 503
    assert "cancellationEnabled" not in call(event)[1]["data"]

    monkeypatch.setenv(FLAG, "true")
    assert call(event)[1]["data"]["cancellationEnabled"] is True
    status, body = cancel(event, dayIds=[first], reason=" ")
    assert status == 400 and "причину" in body["error"]["message"]
    status, body = cancel(event, dayIds=[first])
    assert status == 200, body
    assert body["data"]["status"] == "accepted"
    assert len(rows(identity)) == 1
    detail = call(event)[1]["data"]
    assert [d["tour_day_id"] for d in detail["workingPackage"]["days"]] == day_ids(event)[1:]
    assert detail["cancellations"][0]["actor"] == "guide"

    # The operator's next change no longer contains the cancelled day and still applies.
    change = published(event, number=2, previous=1, severity="critical")
    package = change["payload"]["working_package"]
    package["days"] = [d for d in package["days"] if d["tour_day_id"] != first]
    package["days"][0]["date"] = "2026-11-13"
    package["assignment"].update(start_date="2026-11-13", end_date="2026-11-13")
    receive(change)
    assert decision(event, "confirm-critical", version=2)[0] == 200
    assert [r["calendar_date"] for r in rows(identity)] == ["2026-11-13"]


def test_operator_route_is_gated_scoped_and_idempotent(
    monkeypatch, auth_settings, clock, keys
):
    event = accepted()
    identity = event["payload"]["assignment_id"]
    message = {
        "event_id": str(uuid4()),
        "event_type": "assignment.days_cancelled.v1",
        "occurred_at": NOW,
        "payload": {
            "assignment_id": identity,
            "guide_os_id": event["payload"]["guide_os_id"],
            "base_version_number": 1,
            "cancelled_day_ids": sorted(day_ids(event)[:1]),
            "whole": False,
            "reason": "Группа отменилась",
            "actor": "operator",
            "cancelled_at": NOW,
        },
    }
    target = f"/integration/v1/assignments/{identity}/days-cancelled"

    def send(scope=SCOPE_CANCELLATIONS_WRITE):
        return post(
            auth_settings, clock, message, target=target, token=mint_token(keys[0], scope=scope)
        )

    monkeypatch.delenv(FLAG, raising=False)
    assert send()[0] == 503
    monkeypatch.setenv(FLAG, "true")
    assert send(SCOPE_OFFERS_WRITE)[0] in {401, 403}
    assert len(rows(identity)) == 2
    for _ in range(2):
        status, body = send()
        assert status == 200, body
    assert len(rows(identity)) == 1
    assert state(identity)["status"] == "accepted"
