"""GC-2A: guide-controlled calendar grants and busy-day mask (service level)."""

from __future__ import annotations

import json
from datetime import date
from uuid import uuid4

import pytest

from database.db import get_connection, init_db
from database.queries import get_guide_os_id, register_user
from services import guide_operator_calendar_access_service as access
from services.guide_operator_assignment_service import (
    AssignmentOfferIntake,
    accept_assignment,
    receive_assignment_offer,
)
from services.guide_operator_calendar_access_service import (
    calendar_mask_for_operator,
    set_calendar_grants,
)
from services.guide_operator_connection_service import (
    ConnectionConflictError,
    ConnectionDisconnectIntake,
    ConnectionInvitationIntake,
    confirm_connection,
    decline_connection,
    ensure_confirmed_connection_for_tests,
    receive_connection_disconnect,
    receive_connection_invitation,
)
from services.guide_operator_discovery_service import (
    GuideOperatorDiscoveryNotFoundError,
    GuideOperatorDiscoveryValidationError,
)
from services.tour_service import (
    TourEntryDraft,
    create_tour_entry,
    save_day_off,
    save_tour,
)
from utils.constants import SOURCE_MINI_APP, STATUS_CONFIRMED

API_USER = 818201
OTHER_USER = 818202


@pytest.fixture(autouse=True)
def _db_and_clock(monkeypatch):
    init_db()
    monkeypatch.setattr(access, "_today", lambda: date(2026, 9, 15))
    yield


def _guide(user_id: int = API_USER) -> str:
    register_user(user_id)
    guide_os_id = get_guide_os_id(user_id)
    assert guide_os_id is not None
    return guide_os_id


def _connect(guide_os_id: str, *, invited_at: str = "2026-01-01T00:00:00+00:00", **kw):
    return ensure_confirmed_connection_for_tests(
        guide_os_id, invited_at=invited_at, **kw
    )


def _user_id(guide_os_id: str) -> int:
    from database.queries import get_user_id_by_guide_os_id

    user_id = get_user_id_by_guide_os_id(guide_os_id)
    assert user_id is not None
    return user_id


def _mask(guide_os_id, company_id, start, end):
    return calendar_mask_for_operator(guide_os_id, company_id, start, end)


def _by_month(result):
    return {item["month"]: item for item in result["months"]}


# --- consent defaults and grant lifecycle ---


def test_new_connection_has_no_granted_months():
    guide = _guide()
    conn = _connect(guide)
    save_tour(
        _user_id(guide),
        company="Hidden",
        city="Samarkand",
        date_text="2026-10-05",
        status=STATUS_CONFIRMED,
        income=10,
    )
    result = _mask(guide, conn["company_id"], "2026-09", "2026-11")
    assert [m["access"] for m in result["months"]] == ["not_granted"] * 3
    assert all(set(m) == {"month", "access"} for m in result["months"])


def test_granted_months_cover_tour_dayoff_timed_and_multi_day_boundary():
    guide = _guide()
    user_id = _user_id(guide)
    conn = _connect(guide)
    save_tour(
        user_id,
        company="Hidden Co",
        city="Samarkand",
        date_text="2026-10-05",
        status=STATUS_CONFIRMED,
        income=100,
    )
    save_day_off(user_id, "2026-10-06")
    create_tour_entry(
        user_id,
        TourEntryDraft(
            title="Morning only",
            company="Hidden Co",
            location="Bukhara",
            start_date="2026-10-08",
            end_date="2026-10-08",
            start_time="09:00",
            end_time="12:00",
            income=90,
            source=SOURCE_MINI_APP,
        ),
    )
    create_tour_entry(
        user_id,
        TourEntryDraft(
            title="Cross month",
            company="Hidden Co",
            location="Khiva",
            start_date="2026-10-30",
            end_date="2026-11-02",
            income=50,
            source=SOURCE_MINI_APP,
        ),
    )
    set_calendar_grants(guide, conn["company_id"], ["2026-10", "2026-11"])
    months = _by_month(_mask(guide, conn["company_id"], "2026-10", "2026-11"))
    assert months["2026-10"] == {
        "month": "2026-10",
        "access": "granted",
        "busyDays": [5, 6, 8, 30, 31],
    }
    assert months["2026-11"] == {
        "month": "2026-11",
        "access": "granted",
        "busyDays": [1, 2],
    }


def test_guide_operator_projection_counts_as_busy():
    guide = _guide()
    conn = _connect(guide)
    assignment_id = str(uuid4())
    receive_assignment_offer(
        AssignmentOfferIntake(
            event_id=str(uuid4()),
            assignment_id=assignment_id,
            guide_connection_id=conn["connection_id"],
            company_id=conn["company_id"],
            company_name="Operator Co",
            guide_os_id=guide,
            role="main_guide",
            start_date="2026-09-14",
            end_date="2026-09-16",
            response_deadline=None,
            operator_message="hidden operator note",
            offered_at="2026-09-05T10:00:00+00:00",
            working_package={
                "tour": {"title": "Hidden", "city_or_route": "Samarkand"},
                "assignment": {
                    "id": assignment_id,
                    "role": "main_guide",
                    "start_date": "2026-09-14",
                    "end_date": "2026-09-16",
                },
                "days": [
                    {
                        "date": "2026-09-14",
                        "title": "Day 1",
                        "city_or_route": "Samarkand",
                    }
                ],
            },
        )
    )
    accept_assignment(
        guide,
        assignment_id,
        decision_event_id=str(uuid4()),
        decided_at="2026-09-05T11:00:00+00:00",
    )
    set_calendar_grants(guide, conn["company_id"], ["2026-09"])
    month = _by_month(_mask(guide, conn["company_id"], "2026-09", "2026-09"))["2026-09"]
    assert month["busyDays"] == [14, 15, 16]


def test_granted_empty_month_returns_empty_list_and_ungranted_has_no_days():
    guide = _guide()
    conn = _connect(guide)
    set_calendar_grants(guide, conn["company_id"], ["2026-10"])
    months = _by_month(_mask(guide, conn["company_id"], "2026-10", "2026-11"))
    assert months["2026-10"] == {"month": "2026-10", "access": "granted", "busyDays": []}
    assert months["2026-11"] == {"month": "2026-11", "access": "not_granted"}


def test_revoke_takes_effect_on_next_read_and_is_idempotent():
    guide = _guide()
    conn = _connect(guide)
    company = conn["company_id"]
    save_day_off(_user_id(guide), "2026-10-06")
    set_calendar_grants(guide, company, ["2026-10"])
    set_calendar_grants(guide, company, ["2026-10"])  # idempotent
    assert _by_month(_mask(guide, company, "2026-10", "2026-10"))["2026-10"][
        "busyDays"
    ] == [6]
    set_calendar_grants(guide, company, [], ["2026-10", "2026-12"])  # 12: no-op
    assert _by_month(_mask(guide, company, "2026-10", "2026-10"))["2026-10"] == {
        "month": "2026-10",
        "access": "not_granted",
    }
    # Grant again after a revoke works.
    result = set_calendar_grants(guide, company, ["2026-10"])
    assert result["granted_months"] == ["2026-10"]


def test_past_month_cannot_be_granted_but_current_month_can():
    guide = _guide()
    conn = _connect(guide)
    with pytest.raises(GuideOperatorDiscoveryValidationError):
        set_calendar_grants(guide, conn["company_id"], ["2026-08"])
    result = set_calendar_grants(guide, conn["company_id"], ["2026-09"])
    assert result["granted_months"] == ["2026-09"]
    # Revoking a past month is allowed and harmless.
    set_calendar_grants(guide, conn["company_id"], [], ["2026-08"])


@pytest.mark.parametrize(
    "grants",
    [
        ["2026-9"],
        ["2026-13"],
        ["2026-00"],
        ["26-10"],
        ["2026-10-01"],
        [202610],
        "2026-10",
        ["2026-10 "],
    ],
)
def test_invalid_grant_months_rejected(grants):
    guide = _guide()
    conn = _connect(guide)
    with pytest.raises(GuideOperatorDiscoveryValidationError):
        set_calendar_grants(guide, conn["company_id"], grants)


def test_grant_call_limits_and_overlap_rejected():
    guide = _guide()
    conn = _connect(guide)
    months = [f"{2026 + (8 + i) // 12}-{(8 + i) % 12 + 1:02d}" for i in range(25)]
    with pytest.raises(GuideOperatorDiscoveryValidationError):
        set_calendar_grants(guide, conn["company_id"], months)
    result = set_calendar_grants(guide, conn["company_id"], months[:24])
    assert len(result["granted_months"]) == 24
    with pytest.raises(GuideOperatorDiscoveryValidationError):
        set_calendar_grants(guide, conn["company_id"], ["2026-10"], ["2026-10"])


def test_set_grants_requires_confirmed_connection():
    guide = _guide()
    with pytest.raises(GuideOperatorDiscoveryNotFoundError):
        set_calendar_grants(guide, "company-without-connection", ["2026-10"])
    receive_connection_invitation(
        ConnectionInvitationIntake(
            event_id=str(uuid4()),
            connection_id=str(uuid4()),
            company_id="invited-only",
            company_name="Invited",
            guide_os_id=guide,
            invitation_expires_at="2099-12-31T23:59:59+00:00",
            invited_at="2026-01-01T00:00:00+00:00",
        )
    )
    with pytest.raises(GuideOperatorDiscoveryNotFoundError):
        set_calendar_grants(guide, "invited-only", ["2026-10"])


# --- company isolation ---


def test_grant_for_company_a_never_exposes_data_to_company_b():
    guide = _guide()
    user_id = _user_id(guide)
    conn_a = _connect(guide, company_id="company-a")
    conn_b = _connect(guide, company_id="company-b")
    save_day_off(user_id, "2026-10-06")
    set_calendar_grants(guide, conn_a["company_id"], ["2026-10"])
    a = _by_month(_mask(guide, "company-a", "2026-10", "2026-10"))["2026-10"]
    b = _by_month(_mask(guide, conn_b["company_id"], "2026-10", "2026-10"))["2026-10"]
    assert a["access"] == "granted" and a["busyDays"] == [6]
    assert b == {"month": "2026-10", "access": "not_granted"}
    set_calendar_grants(guide, "company-b", [], ["2026-10"])  # no-op for B
    assert _by_month(_mask(guide, "company-a", "2026-10", "2026-10"))["2026-10"][
        "access"
    ] == "granted"


def test_other_guides_data_never_leaks():
    guide_a = _guide(API_USER)
    guide_b = _guide(OTHER_USER)
    conn_a = _connect(guide_a, company_id="shared-company")
    _connect(guide_b, company_id="shared-company")
    save_day_off(_user_id(guide_b), "2026-10-20")
    set_calendar_grants(guide_a, "shared-company", ["2026-10"])
    month = _by_month(_mask(guide_a, conn_a["company_id"], "2026-10", "2026-10"))["2026-10"]
    assert month["busyDays"] == []


# --- invariant 3: grants never survive disconnect -> decline -> reconnect ---


def test_grants_do_not_survive_disconnect_decline_and_reinvite():
    guide = _guide()
    save_day_off(_user_id(guide), "2026-10-06")
    company = "company-reconnect"
    first = _connect(guide, company_id=company, connection_id="conn-first-0001")
    set_calendar_grants(guide, company, ["2026-10"])
    assert _by_month(_mask(guide, company, "2026-10", "2026-10"))["2026-10"][
        "busyDays"
    ] == [6]

    receive_connection_disconnect(
        ConnectionDisconnectIntake(
            event_id=str(uuid4()),
            connection_id=first["connection_id"],
            company_id=company,
            company_name="Operator Co",
            guide_os_id=guide,
            disconnected_at="2026-02-01T00:00:00+00:00",
        )
    )
    with pytest.raises(GuideOperatorDiscoveryNotFoundError):
        _mask(guide, company, "2026-10", "2026-10")

    # A re-invitation is a NEW connection row; reusing the id conflicts.
    with pytest.raises(ConnectionConflictError):
        receive_connection_invitation(
            ConnectionInvitationIntake(
                event_id=str(uuid4()),
                connection_id=first["connection_id"],
                company_id=company,
                company_name="Operator Co",
                guide_os_id=guide,
                invitation_expires_at="2099-12-31T23:59:59+00:00",
                invited_at="2026-03-01T00:00:00+00:00",
            )
        )

    declined_id = "conn-second-0002"
    receive_connection_invitation(
        ConnectionInvitationIntake(
            event_id=str(uuid4()),
            connection_id=declined_id,
            company_id=company,
            company_name="Operator Co",
            guide_os_id=guide,
            invitation_expires_at="2099-12-31T23:59:59+00:00",
            invited_at="2026-03-01T00:00:00+00:00",
        )
    )
    decline_connection(
        guide,
        declined_id,
        decision_event_id=str(uuid4()),
        decided_at="2026-03-02T00:00:00+00:00",
    )
    with pytest.raises(GuideOperatorDiscoveryNotFoundError):
        _mask(guide, company, "2026-10", "2026-10")

    third_id = "conn-third-0003"
    receive_connection_invitation(
        ConnectionInvitationIntake(
            event_id=str(uuid4()),
            connection_id=third_id,
            company_id=company,
            company_name="Operator Co",
            guide_os_id=guide,
            invitation_expires_at="2099-12-31T23:59:59+00:00",
            invited_at="2026-04-01T00:00:00+00:00",
        )
    )
    confirm_connection(
        guide,
        third_id,
        decision_event_id=str(uuid4()),
        decided_at="2026-04-02T00:00:00+00:00",
    )
    assert third_id != first["connection_id"]
    month = _by_month(_mask(guide, company, "2026-10", "2026-10"))["2026-10"]
    assert month == {"month": "2026-10", "access": "not_granted"}

    # The stale row is rebound, not resurrected, by an explicit new grant.
    set_calendar_grants(guide, company, ["2026-10"])
    conn = get_connection()
    try:
        row = conn.execute(
            "SELECT connection_id, revoked_at FROM guide_operator_calendar_grants "
            "WHERE guide_os_id = ? AND company_id = ? AND month = '2026-10'",
            (guide, company),
        ).fetchone()
    finally:
        conn.close()
    assert row["connection_id"] == third_id and row["revoked_at"] is None


# --- non-disclosing not_found ---


def test_not_found_is_identical_for_unknown_guide_no_connection_unconfirmed_wrong_company():
    guide = _guide()
    conn = _connect(guide, company_id="real-company")
    set_calendar_grants(guide, "real-company", ["2026-10"])
    receive_connection_invitation(
        ConnectionInvitationIntake(
            event_id=str(uuid4()),
            connection_id=str(uuid4()),
            company_id="invited-only",
            company_name="Invited",
            guide_os_id=guide,
            invitation_expires_at="2099-12-31T23:59:59+00:00",
            invited_at="2026-01-01T00:00:00+00:00",
        )
    )
    cases = [
        (str(uuid4()), "real-company"),  # unknown guide
        (guide, "no-connection"),  # no connection
        (guide, "invited-only"),  # unconfirmed
        (guide, "wrong-company"),  # wrong company
    ]
    messages = set()
    for guide_id, company in cases:
        with pytest.raises(GuideOperatorDiscoveryNotFoundError) as info:
            _mask(guide_id, company, "2026-10", "2026-10")
        messages.add(info.value.message)
    assert messages == {"Connection was not found."}
    assert conn["company_id"] == "real-company"


# --- validation ---


@pytest.mark.parametrize(
    ("start", "end"),
    [
        ("2026-11", "2026-10"),
        ("2026-9", "2026-10"),
        ("2026-10", "2026-13"),
        ("2026-10-01", "2026-10"),
        (None, "2026-10"),
        ("2026-10", 202610),
        ("2026-01", "2027-01"),  # 13 months
    ],
)
def test_mask_rejects_invalid_ranges(start, end):
    guide = _guide()
    conn = _connect(guide)
    with pytest.raises(GuideOperatorDiscoveryValidationError):
        _mask(guide, conn["company_id"], start, end)


def test_mask_accepts_twelve_months_across_a_year_boundary():
    guide = _guide()
    conn = _connect(guide)
    result = _mask(guide, conn["company_id"], "2026-11", "2027-10")
    assert [m["month"] for m in result["months"]][:4] == [
        "2026-11",
        "2026-12",
        "2027-01",
        "2027-02",
    ]
    assert len(result["months"]) == 12


# --- privacy ---


def test_result_contains_no_private_entry_data():
    guide = _guide()
    user_id = _user_id(guide)
    conn = _connect(guide)
    create_tour_entry(
        user_id,
        TourEntryDraft(
            title="PRIVATE-TITLE-XYZ",
            company="PRIVATE-COMPANY-XYZ",
            location="PRIVATE-PLACE-XYZ",
            start_date="2026-10-10",
            end_date="2026-10-11",
            start_time="09:00",
            end_time="11:00",
            income=987654,
            note="PRIVATE-NOTE-XYZ",
            source=SOURCE_MINI_APP,
        ),
    )
    set_calendar_grants(guide, conn["company_id"], ["2026-10"])
    result = _mask(guide, conn["company_id"], "2026-10", "2026-10")
    text = json.dumps(result)
    for secret in (
        "PRIVATE-TITLE-XYZ",
        "PRIVATE-COMPANY-XYZ",
        "PRIVATE-PLACE-XYZ",
        "PRIVATE-NOTE-XYZ",
        "987654",
        "09:00",
        str(user_id),
    ):
        assert secret not in text
    assert set(result) == {"guide_os_id", "company_id", "months"}
    assert set(result["months"][0]) == {"month", "access", "busyDays"}
    assert result["months"][0]["busyDays"] == [10, 11]


def test_group_with_separated_intervals_leaves_gap_days_free():
    """GC-2B step 0: one tour_group_id with a gap must not mark the gap busy."""
    from services.tour_service import list_entries

    guide = _guide()
    user_id = _user_id(guide)
    conn = _connect(guide)
    save_tour(
        user_id,
        company="Gap Co",
        city="Samarkand",
        date_text="2026-10-05, 2026-10-07, 2026-10-12",
        status=STATUS_CONFIRMED,
        income=10,
    )
    # Documents why the collapsed calendar read cannot be used: it spans the gap.
    collapsed = list_entries(user_id, "2026-10-01", "2026-10-31")
    assert [(e["start_date"], e["end_date"]) for e in collapsed] == [
        ("2026-10-05", "2026-10-12")
    ]
    set_calendar_grants(guide, conn["company_id"], ["2026-10"])
    month = _by_month(_mask(guide, conn["company_id"], "2026-10", "2026-10"))["2026-10"]
    assert month["busyDays"] == [5, 7, 12]
