"""Cancelled assignment days must leave the busy-day mask shared with an operator."""

from __future__ import annotations

from datetime import date

import pytest

from services import guide_operator_calendar_access_service as access
from services import guide_operator_cancellation_service as cancellation
from tests.test_guide_operator_day_cancellation import (
    accepted,
    guide_cancels,
    ids,
    operator_event,
)

MONTH = "2026-11"


@pytest.fixture(autouse=True)
def _fixed_today(monkeypatch):
    monkeypatch.setattr(access, "_today", lambda: date(2026, 11, 1))


def _shared_assignment():
    """Accepted two-day assignment (10 and 12 November) in a month the guide opened."""
    fixture = accepted()
    guide, company = fixture[0], fixture[2]["company_id"]
    access.set_calendar_grants(guide, company, grant_months=[MONTH])
    return fixture


def _busy_days(fixture):
    result = access.calendar_mask_for_operator(fixture[0], fixture[2]["company_id"], MONTH, MONTH)
    [month] = result["months"]
    assert month["access"] == "granted"
    return month["busyDays"]


def _cancel(fixture, actor, *, days=(), whole=False):
    if actor == "guide":
        guide_cancels(fixture, days=days, whole=whole)
    else:
        cancellation.apply_operator_cancellation(
            **operator_event(fixture, days=days, whole=whole)
        )


@pytest.mark.parametrize("actor", ["guide", "operator"])
def test_partially_cancelled_day_leaves_the_mask(actor):
    fixture = _shared_assignment()
    assert _busy_days(fixture) == [10, 12]
    _cancel(fixture, actor, days=[ids(fixture)[0]])
    assert _busy_days(fixture) == [12]


@pytest.mark.parametrize("actor", ["guide", "operator"])
def test_wholly_cancelled_assignment_leaves_the_mask(actor):
    fixture = _shared_assignment()
    _cancel(fixture, actor, whole=True)
    assert _busy_days(fixture) == []


@pytest.mark.parametrize("actor", ["guide", "operator"])
def test_cancelling_the_remaining_day_empties_the_mask(actor):
    fixture = _shared_assignment()
    first, second = ids(fixture)
    _cancel(fixture, actor, days=[first])
    _cancel(fixture, actor, days=[second])
    assert _busy_days(fixture) == []
