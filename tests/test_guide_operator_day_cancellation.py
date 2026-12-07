import json
from pathlib import Path
from uuid import uuid4

import pytest

from database.db import get_db_connection
from database.queries import is_guide_operator_guide_notification_current
from services import guide_operator_assignment_service as domain
from services import guide_operator_cancellation_service as cancellation
from services.guide_operator_notification_delivery import assignment_notification_content
from services.guide_operator_outbound_delivery import (
    delivery_path,
    validate_deliverable_payload,
)
from tests import test_guide_operator_remuneration as money_fixtures
from tests.test_guide_operator_daily_projections import NOW, apply, pending, rows, seed, state

EXAMPLE = Path(__file__).parent / "contracts" / "assignment_days_cancelled_v1.json"
EVENT = "assignment.days_cancelled.v1"


def accepted(**kwargs):
    fixture = seed(**kwargs)
    apply(fixture)
    return fixture


def ids(fixture):
    return [day["tour_day_id"] for day in fixture[2]["days"]]


def guide_cancels(fixture, *, days=(), whole=False, reason="Заболел", event_id=None):
    return cancellation.cancel_by_guide(
        fixture[0],
        fixture[1],
        event_id=event_id or str(uuid4()),
        day_ids=list(days),
        whole=whole,
        reason=reason,
    )


def operator_event(fixture, *, days=(), whole=False):
    return {
        "event_id": str(uuid4()),
        "assignment_id": fixture[1],
        "payload": {
            "assignment_id": fixture[1],
            "guide_os_id": fixture[0],
            "base_version_number": 1,
            "cancelled_day_ids": sorted(days),
            "whole": whole,
            "reason": "Группа отменилась",
            "actor": "operator",
            "cancelled_at": NOW,
        },
    }


def table(name):
    with get_db_connection() as conn:
        return [dict(r) for r in conn.execute(f"SELECT * FROM {name} ORDER BY rowid")]


def test_shared_contract_example_is_accepted_and_deliverable():
    envelope = json.loads(EXAMPLE.read_text())
    payload = envelope["payload"]
    assert envelope["event_type"] == cancellation.EVENT_ASSIGNMENT_DAYS_CANCELLED == EVENT
    assert set(payload) == cancellation.PAYLOAD_KEYS
    validate_deliverable_payload(
        EVENT, payload, guide_os_id=payload["guide_os_id"],
        aggregate_id=payload["assignment_id"],
    )
    assert delivery_path(EVENT, payload, aggregate_id=payload["assignment_id"]).endswith(
        "/days-cancelled"
    )
    cancellation.validate_operator_payload(
        {**payload, "actor": "operator"}, assignment_id=payload["assignment_id"]
    )


def test_guide_cancels_one_day_then_the_rest():
    fixture = accepted()
    first, second = ids(fixture)
    event_id = str(uuid4())
    result = guide_cancels(fixture, days=[first], event_id=event_id)
    assert (result["status"], result["whole"]) == ("accepted", False)
    assert [r["tour_day_id"] for r in rows(fixture[1])] == [second]
    assert state(fixture[1])["start_date"] == state(fixture[1])["end_date"] == "2026-11-12"
    assert guide_cancels(fixture, days=[first], event_id=event_id)["replayed"]

    detail = domain.build_assignment_detail_for_guide(fixture[0], fixture[1])
    assert [d["tour_day_id"] for d in detail["working_package"]["days"]] == [second]

    sent = [r for r in table("guide_operator_outbox") if r["event_type"] == EVENT]
    assert len(sent) == 1
    assert json.loads(sent[0]["payload_json"])["cancelled_day_ids"] == [first]

    assert guide_cancels(fixture, days=[second])["whole"] is True
    assert state(fixture[1])["status"] == "cancelled"
    assert rows(fixture[1]) == []


@pytest.mark.parametrize(
    "kwargs",
    [
        {"whole": True, "reason": "   "},
        {"whole": True, "reason": "123"},
        {"whole": False},
        {"days": [str(uuid4())]},
    ],
)
def test_refused_requests_change_nothing(kwargs):
    fixture = accepted()
    before = (rows(fixture[1]), state(fixture[1]), table("guide_operator_outbox"))
    with pytest.raises(domain.AssignmentValidationError):
        guide_cancels(fixture, **kwargs)
    assert (rows(fixture[1]), state(fixture[1]), table("guide_operator_outbox")) == before


def test_pending_change_blocks_single_days_but_not_whole():
    fixture = accepted()
    pending(fixture, fixture[2])
    with pytest.raises(domain.AssignmentValidationError):
        guide_cancels(fixture, days=ids(fixture)[:1])
    assert guide_cancels(fixture, whole=True)["status"] == "cancelled"
    assert state(fixture[1])["pending_critical_version_number"] is None


def test_confirming_an_older_pending_snapshot_never_revives_a_day():
    fixture = accepted()
    first, second = ids(fixture)
    event = operator_event(fixture, days=[first])
    pending(fixture, fixture[2])
    cancellation.apply_operator_cancellation(**event)
    apply(fixture, "confirm_critical", 2)
    assert [r["tour_day_id"] for r in rows(fixture[1])] == [second]


def test_money_stays_consistent_after_partial_cancellation():
    fixture = money_fixtures.prepared()
    money_fixtures.apply(fixture)
    first, second = ids(fixture)
    guide_cancels(fixture, days=[first])
    effective = {
        r["tour_day_id"]: r["state"] for r in table("guide_operator_remuneration_effective")
    }
    assert effective == {first: "cancelled", second: "active"}
    # A later decision validates the remaining agreement, then closes it.
    money_fixtures.apply(fixture, "cancel")
    assert state(fixture[1])["status"] == "cancelled"
    assert rows(fixture[1]) == []


def test_new_money_terms_after_partial_cancellation_can_be_confirmed_twice():
    fixture = money_fixtures.prepared()
    money_fixtures.apply(fixture)
    first, second = ids(fixture)
    guide_cancels(fixture, days=[first])
    package = money_fixtures.money(fixture[2], (70, 90), default=80)
    pending(fixture, package)
    money_fixtures.apply(fixture, "confirm_critical", 2)
    assert [r["tour_day_id"] for r in rows(fixture[1])] == [second]
    pending(fixture, money_fixtures.money(fixture[2], (70, 95), default=80), 3)
    money_fixtures.apply(fixture, "confirm_critical", 3)
    assert [r["tour_day_id"] for r in rows(fixture[1])] == [second]


def test_operator_cancellation_notifies_once_and_is_idempotent():
    fixture = accepted()
    first = ids(fixture)[0]
    event = operator_event(fixture, days=[first])
    assert cancellation.apply_operator_cancellation(**event)["replayed"] is False
    assert cancellation.apply_operator_cancellation(**event)["replayed"] is True
    notices = [
        r
        for r in table("guide_operator_guide_notifications")
        if r["notification_type"] == "assignment_cancellation"
    ]
    assert len(notices) == 1
    text, _, _ = assignment_notification_content(notices[0], "https://example.test/app")
    assert "часть дней" in text
    assert is_guide_operator_guide_notification_current(notification_id=notices[0]["id"], now_iso=NOW) is True
    # Same day again under a new event: accepted, nothing to apply, no second notice.
    again = cancellation.apply_operator_cancellation(**operator_event(fixture, days=[first]))
    assert again["days"] == []
    kinds = [r["notification_type"] for r in table("guide_operator_guide_notifications")]
    assert kinds.count("assignment_cancellation") == 1
    assert not [r for r in table("guide_operator_outbox") if r["event_type"] == EVENT]


def test_operator_whole_cancellation_and_changed_payload_conflict():
    fixture = accepted()
    event = operator_event(fixture, whole=True)
    assert cancellation.apply_operator_cancellation(**event)["status"] == "cancelled"
    event["payload"]["reason"] = "Другая причина"
    with pytest.raises(domain.AssignmentConflictError):
        cancellation.apply_operator_cancellation(**event)


def test_flag_is_off_by_default(monkeypatch):
    monkeypatch.delenv(cancellation.FLAG, raising=False)
    assert cancellation.cancellation_enabled() is False
    monkeypatch.setenv(cancellation.FLAG, "true")
    assert cancellation.cancellation_enabled() is True
