"""Stage 5B: agreed Guide Operator remuneration in calendar entries and income reports."""

from uuid import uuid4

import pytest

from database.db import get_db_connection
from database.queries import register_user
from services.daily_tips_service import set_daily_tip
from services.guide_operator_effective_remuneration import list_effective_remuneration
from services.reports_service import get_reports_summary
from services.tour_service import (
    TourEntryDraft,
    create_tour_entry,
    get_entry,
    list_entries,
)
from tests.test_guide_operator_assignment_v2_contract import published
from tests.test_guide_operator_assignment_v2_intake import seed
from tests.test_guide_operator_money_intake import decide, ledger, priced, receive
from tests.test_miniapp_guide_operator_assignments import (
    _auth_headers,
    api_request,
    response_json,
)
from utils.constants import PAYMENT_PAID, SOURCE_MINI_APP, STATUS_CONFIRMED
from web_api.dto import entry_to_api, reports_summary_to_api

USER = 501
FROM, TO = "2026-11-01", "2026-11-30"


def accepted(amounts=(100, 50), *, event=None, default=None):
    event = priced(event, amounts=amounts, default=default)
    receive(event)
    decide(event)
    return event


def operator_entries(user=USER):
    return [e for e in list_entries(user, FROM, TO) if e.get("guide_operator_assignment_id")]


def report(user=USER, **filters):
    return get_reports_summary(user, FROM, TO, filters or None)


def personal(income=40, payment=PAYMENT_PAID, day="2026-11-20", user=USER):
    register_user(user)
    return create_tour_entry(
        user,
        TourEntryDraft(
            title="Personal", company="Co", location="Samarkand",
            start_date=day, end_date=day, start_time=None, end_time=None,
            status=STATUS_CONFIRMED, payment=payment, income=income,
            source=SOURCE_MINI_APP,
        ),
    )


def test_one_assignment_nonconsecutive_days_with_different_amounts():
    accepted((100, 50))
    entries = sorted(operator_entries(), key=lambda e: e["start_date"])
    assert [e["start_date"] for e in entries] == ["2026-11-10", "2026-11-12"]
    assert [e["guide_operator_remuneration"]["amount_usd"] for e in entries] == [100, 50]
    summary = report()
    assert summary["operator_agreed_income"] == 150
    assert summary["income"] == 150 and summary["income_complete"] is True
    assert summary["work_days"] == 2
    # Never marked as paid or unpaid.
    assert (summary["paid_tours"], summary["unpaid_tours"]) == (0, 0)


def test_zero_is_agreed_and_null_is_unspecified_and_incomplete():
    accepted((None, 0))
    by_date = {e["start_date"]: e for e in operator_entries()}
    assert by_date["2026-11-10"]["guide_operator_remuneration"]["amount_usd"] is None
    assert by_date["2026-11-12"]["guide_operator_remuneration"]["amount_usd"] == 0
    api = {d: entry_to_api(e) for d, e in by_date.items()}
    assert api["2026-11-10"]["guideOperatorAgreedRemuneration"]["amountUsd"] is None
    assert api["2026-11-12"]["guideOperatorAgreedRemuneration"]["amountUsd"] == 0
    summary = report()
    assert summary["operator_agreed_income"] == 0
    assert summary["operator_unspecified_days"] == 1
    assert summary["income_complete"] is False


def test_pending_offer_and_proposed_money_are_not_income():
    event = priced(amounts=(100, 50))
    receive(event)  # offered, not accepted
    assert operator_entries() == []
    assert list_effective_remuneration(USER) == []
    assert report()["operator_agreed_income"] == 0


def test_replay_does_not_duplicate_income():
    event = priced(amounts=(100, 50))
    receive(event)
    decision_id = str(uuid4())
    decide(event, event_id=decision_id)
    first = report()
    receive(event)  # duplicate offer event
    assert decide(event, event_id=decision_id)["replayed"]
    assert report() == first
    assert len(list_effective_remuneration(USER)) == 2


def test_multiple_assignments_same_guide_are_counted_independently_and_cancel_is_scoped():
    a = accepted((100, 50))
    # Overlap is allowed only for the same guide, company and operator tour (two roles).
    first = a["payload"]
    b_event = seed(
        connection={
            "company_id": first["company_id"],
            "connection_id": first["guide_connection_id"],
        },
        tour=first["working_package"]["tour"]["id"],
        role="accompanying_guide",
    )
    for day, shared in zip(
        b_event["payload"]["working_package"]["days"], first["working_package"]["days"]
    ):
        day["tour_day_id"] = shared["tour_day_id"]
    b_offer = priced(b_event, amounts=(70, 20))
    receive(b_offer)
    decide(b_offer)
    assert report()["operator_agreed_income"] == 240
    ids = {r["assignment_id"] for r in list_effective_remuneration(USER)}
    assert ids == {a["payload"]["assignment_id"], b_offer["payload"]["assignment_id"]}
    same_day = [e for e in operator_entries() if e["start_date"] == "2026-11-10"]
    assert sorted(e["guide_operator_remuneration"]["amount_usd"] for e in same_day) == [70, 100]
    decide(a, "cancel", 1)
    assert report()["operator_agreed_income"] == 90
    assert {e["guide_operator_assignment_id"] for e in operator_entries()} == {
        b_offer["payload"]["assignment_id"]
    }
    # History of the cancelled agreement stays auditable.
    with get_db_connection() as conn:
        states = {
            r["assignment_id"]: r["state"]
            for r in conn.execute(
                "SELECT assignment_id,state FROM guide_operator_remuneration_effective"
            )
        }
    assert states[a["payload"]["assignment_id"]] == "cancelled"
    assert states[b_offer["payload"]["assignment_id"]] == "active"


def test_personal_income_tips_and_payment_are_independent():
    personal(income=40, payment=PAYMENT_PAID)
    register_user(USER)
    set_daily_tip(USER, "2026-11-10", 15)
    accepted((100, 50))
    summary = report()
    assert summary["personal_income"] == 40
    assert summary["operator_agreed_income"] == 150
    assert summary["income"] == 190
    assert summary["tips"] == 15
    assert summary["total_earnings"] == 205
    assert (summary["paid_tours"], summary["unpaid_tours"]) == (1, 0)
    # Payment filter has no operator payment state: operator money is excluded.
    paid = report(payment="paid")
    assert paid["income"] == 40 and paid["operator_agreed_income"] == 0
    assert report(payment="unpaid")["operator_agreed_income"] == 0


def test_cancellation_keeps_personal_tips_and_payment_untouched():
    personal(income=40, payment=PAYMENT_PAID)
    register_user(USER)
    set_daily_tip(USER, "2026-11-10", 15)
    event = accepted((100, 50))
    decide(event, "cancel", 1)
    summary = report()
    assert summary["operator_agreed_income"] == 0
    assert summary["personal_income"] == 40 and summary["tips"] == 15
    assert (summary["paid_tours"], summary["unpaid_tours"]) == (1, 0)


def test_pending_critical_keeps_old_amount_confirm_applies_reject_keeps():
    event = accepted((100, 50))
    proposal = priced(published(event, severity="critical"), amounts=(120, 60))
    receive(proposal)
    assert report()["operator_agreed_income"] == 150  # pending proposal is not income
    decide(event, "reject_critical", 2)
    assert report()["operator_agreed_income"] == 150
    proposal3 = priced(published(event, number=3, severity="critical"), amounts=(120, 60))
    receive(proposal3)
    assert report()["operator_agreed_income"] == 150
    decide(event, "confirm_critical", 3)
    summary = report()
    assert summary["operator_agreed_income"] == 180
    assert {r["effective_version_number"] for r in list_effective_remuneration(USER)} == {3}


def test_ordinary_version_ack_cannot_change_agreed_amount():
    event = accepted((100, 50))
    receive(priced(published(event, severity="ordinary"), amounts=(100, 50)))
    assert report()["operator_agreed_income"] == 150


def test_legacy_and_unpriced_assignments_keep_legacy_behavior():
    event = seed()
    receive(event)  # no remuneration object
    decide(event)
    summary = report()
    assert summary["operator_agreed_income"] == 0
    assert summary["operator_unspecified_days"] == 0 and summary["income_complete"] is True
    assert summary["work_days"] == 2
    assert all("guide_operator_remuneration" not in e for e in operator_entries())


def test_duplicate_calendar_projection_cannot_double_count(monkeypatch):
    accepted((100, 50))
    rows_ = operator_entries()
    dup = [rows_[0], dict(rows_[0])]
    from services import reports_service

    monkeypatch.setattr(reports_service, "list_entries", lambda *a, **k: dup)
    assert report()["operator_agreed_income"] == 100


def test_security_other_guide_cannot_see_amounts_and_has_isolated_totals():
    accepted((100, 50))
    register_user(502)
    assert list_effective_remuneration(502) == []
    other = report(502)
    assert other["operator_agreed_income"] == 0 and other["income"] == 0
    assert operator_entries(502) == []
    # A guest guide asking for the other's entry id gets nothing.
    own = operator_entries()[0]
    assert get_entry(502, own["id"]) is None


def test_http_serialization_for_summary_and_entries():
    accepted((100, 50))
    summary = reports_summary_to_api(report())
    assert summary["operatorAgreedIncome"] == 150
    assert summary["incomeComplete"] is True
    assert {"personalIncome", "operatorUnspecifiedDays", "income", "tips"} <= summary.keys()
    response = api_request(
        "GET", f"/app/v1/reports/summary?from={FROM}&to={TO}", headers=_auth_headers(USER)
    )
    assert response.status == 200
    assert response_json(response)["data"]["operatorAgreedIncome"] == 150
    listed = api_request(
        "GET", f"/app/v1/entries?from={FROM}&to={TO}", headers=_auth_headers(USER)
    )
    entries = response_json(listed)["data"]["entries"]
    money = sorted(
        e["guideOperatorAgreedRemuneration"]["amountUsd"]
        for e in entries
        if e.get("guideOperatorAgreedRemuneration")
    )
    assert money == [50, 100]
    assert all(e["income"] is None and e["payment"] is None for e in entries if e.get("guideOperatorAssignmentId"))


def test_remuneration_ledger_is_unchanged_by_reading():
    accepted((100, 50))
    before = ledger()
    report()
    operator_entries()
    assert ledger() == before


def test_two_guides_each_see_only_their_own_agreed_amounts():
    accepted((100, 50))
    register_user(502)
    from database.queries import get_guide_os_id
    from services.guide_operator_connection_service import (
        ensure_confirmed_connection_for_tests,
    )
    from tests.test_guide_operator_assignment_v2_contract import offered

    other_guide = get_guide_os_id(502)
    conn = ensure_confirmed_connection_for_tests(other_guide)
    theirs = priced(
        offered(guide=other_guide, company=conn["company_id"], connection=conn["connection_id"]),
        amounts=(10, 20),
    )
    receive(theirs)
    decide(theirs)
    assert report(502)["operator_agreed_income"] == 30
    assert report(USER)["operator_agreed_income"] == 150
    mine = {r["assignment_id"] for r in list_effective_remuneration(USER)}
    assert theirs["payload"]["assignment_id"] not in mine
    status = api_request(
        "GET",
        f"/app/v1/guide-operator/assignments/{theirs['payload']['assignment_id']}",
        headers=_auth_headers(USER),
    ).status
    assert status in (403, 404)


# ---- Integration regression tests (periods, filters, versions, entry route) ----


def dated_offer(dates, *, tour=("2026-10-01", "2026-12-31")):
    """Offer whose explicit selected days are exactly ``dates`` (sorted ISO strings)."""
    event = seed()
    package = event["payload"]["working_package"]
    template = package["days"][0]
    package["days"] = [
        {**template, "tour_day_id": str(uuid4()), "date": value} for value in dates
    ]
    package["tour"]["start_date"], package["tour"]["end_date"] = tour
    for holder in (package["assignment"], event["payload"]):
        holder["start_date"], holder["end_date"] = dates[0], dates[-1]
    return event


def accept_dated(dates, amounts):
    event = priced(dated_offer(dates), amounts=amounts)
    receive(event)
    decide(event)
    return event


def period(from_date, to_date, **filters):
    return get_reports_summary(USER, from_date, to_date, filters or None)


def test_period_boundaries_count_only_days_inside_and_never_twice():
    accept_dated(["2026-10-31", "2026-11-30", "2026-12-01"], (5, 20, 30))
    assert period("2026-11-01", "2026-11-30")["operator_agreed_income"] == 20
    assert period("2026-12-01", "2026-12-31")["operator_agreed_income"] == 30
    assert period("2026-10-01", "2026-10-31")["operator_agreed_income"] == 5
    # Adjacent periods add up to the wider period exactly once.
    assert period("2026-11-30", "2026-12-01")["operator_agreed_income"] == 50
    assert period("2026-10-01", "2026-12-31")["operator_agreed_income"] == 55
    assert period("2026-11-01", "2026-11-29")["operator_agreed_income"] == 0
    # Assignment starting before and ending after the period contributes only inside days.
    assert period("2026-11-02", "2026-11-29")["work_days"] == 0


def test_filters_use_the_calendar_row_so_operator_money_follows_visible_rows():
    accept_dated(["2026-11-10", "2026-11-12"], (100, 50))
    entry = operator_entries()[0]
    assert entry["status"] == "confirmed"
    company = entry["company"]
    assert period(FROM, TO, status="confirmed")["operator_agreed_income"] == 150
    assert period(FROM, TO, status="reserved")["operator_agreed_income"] == 0
    assert period(FROM, TO, company=company)["operator_agreed_income"] == 150
    assert period(FROM, TO, company="no-such-company")["operator_agreed_income"] == 0
    loc = entry["location"] or ""
    if loc:
        assert period(FROM, TO, location=loc)["operator_agreed_income"] == 150
    assert period(FROM, TO, location="no-such-place")["operator_agreed_income"] == 0
    # Documented scope: paid/unpaid filters never include operator days.
    assert period(FROM, TO, payment="paid")["operator_agreed_income"] == 0
    assert period(FROM, TO, payment="unpaid")["operator_agreed_income"] == 0


def three_day_event():
    return accept_dated(["2026-11-10", "2026-11-11", "2026-11-12"], (100, 80, 60))


def critical_without_last_day(event, number):
    proposal = published(event, number=number, severity="critical")
    package = proposal["payload"]["working_package"]
    package["days"] = package["days"][:2]
    package["assignment"]["end_date"] = package["days"][-1]["date"]
    proposal["payload"]["working_package"] = package
    return priced(proposal, amounts=(100, 80))


def test_critical_version_removing_a_day_keeps_old_days_until_confirmed():
    event = three_day_event()
    assert period("2026-11-01", "2026-11-30")["operator_agreed_income"] == 240
    receive(critical_without_last_day(event, 2))
    pending = period("2026-11-01", "2026-11-30")
    assert pending["operator_agreed_income"] == 240 and pending["work_days"] == 3
    assert {r["calendar_date"] for r in list_effective_remuneration(USER)} == {
        "2026-11-10", "2026-11-11", "2026-11-12",
    }
    decide(event, "confirm_critical", 2)
    confirmed = period("2026-11-01", "2026-11-30")
    assert confirmed["operator_agreed_income"] == 180 and confirmed["work_days"] == 2
    assert {r["calendar_date"] for r in list_effective_remuneration(USER)} == {
        "2026-11-10", "2026-11-11",
    }
    assert sorted(e["start_date"] for e in operator_entries()) == ["2026-11-10", "2026-11-11"]


def test_rejected_critical_version_that_removes_a_day_preserves_agreement():
    event = three_day_event()
    receive(critical_without_last_day(event, 2))
    decide(event, "reject_critical", 2)
    summary = period("2026-11-01", "2026-11-30")
    assert summary["operator_agreed_income"] == 240 and summary["work_days"] == 3
    assert {r["effective_version_number"] for r in list_effective_remuneration(USER)} == {1}


def entry_http(user, entry_id):
    response = api_request("GET", f"/app/v1/entries/{entry_id}", headers=_auth_headers(user))
    return response.status, response_json(response)


def test_get_entry_route_returns_agreed_remuneration_and_isolates_guides():
    accept_dated(["2026-11-10", "2026-11-12"], (None, 0))
    personal_id = personal(income=40)["id"]
    by_date = {e["start_date"]: e for e in operator_entries()}
    status, body = entry_http(USER, by_date["2026-11-10"]["id"])
    assert status == 200
    data = body["data"]
    entry = data.get("entry", data)
    assert entry["guideOperatorAssignmentId"] == by_date["2026-11-10"]["guide_operator_assignment_id"]
    assert entry["guideOperatorAgreedRemuneration"]["amountUsd"] is None
    status, body = entry_http(USER, by_date["2026-11-12"]["id"])
    data = body["data"]
    assert data.get("entry", data)["guideOperatorAgreedRemuneration"]["amountUsd"] == 0
    # Legacy/personal entry keeps its previous shape.
    status, body = entry_http(USER, personal_id)
    data = body["data"]
    legacy = data.get("entry", data)
    assert status == 200 and "guideOperatorAgreedRemuneration" not in legacy
    assert legacy["income"] == 40
    # Another guide cannot read the private remuneration.
    register_user(502)
    status, body = entry_http(502, by_date["2026-11-10"]["id"])
    assert status in (403, 404) and "guideOperatorAgreedRemuneration" not in str(body)
