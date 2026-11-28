"""5A.2 validated money contract, HTTP reception and retained lifecycle fixtures."""

import copy
import importlib.util
import json
import sys
from pathlib import Path
from uuid import uuid4

import pytest

from database.db import get_db_connection, run_write_with_retry
from database.queries import get_guide_os_id, register_user
from services import guide_operator_assignment_service as domain
from services.guide_operator_assignment_v2_contract import (
    validate_event,
    validate_package,
)
from services.guide_operator_assignment_v2_service import (
    AssignmentV2ReceiveDisabled,
    receive_assignment_event_v2,
)
from services.guide_operator_integration_settings import (
    GuideOperatorIntegrationConfigurationError,
    GuideOperatorIntegrationSettings,
)
from services.guide_operator_service_jwt import (
    SCOPE_CANCELLATIONS_WRITE,
    SCOPE_OFFERS_WRITE,
    SCOPE_VERSIONS_WRITE,
)
from tests.test_guide_operator_assignment_v2_contract import NOW, published
from tests.test_guide_operator_assignment_v2_http import path as intake_path
from tests.test_guide_operator_assignment_v2_http import post
from tests.test_guide_operator_assignment_v2_intake import fingerprint, seed
from tests.test_guide_operator_daily_projections import rows, state
from tests.test_guide_operator_explicit_terminal_http import (
    send as send_terminal,
)
from tests.test_guide_operator_explicit_terminal_http import (
    terminal,
)
from tests.test_guide_operator_integration_http import (
    _reset_db_and_auth,
    auth_settings,
    clock,
    keys,
    mint_token,
    outbound_private,
)
from tests.test_guide_operator_remuneration import records
from tests.test_miniapp_guide_operator_explicit_lifecycle import (
    call as session_read,
)
from tests.test_miniapp_guide_operator_explicit_lifecycle import (
    decision as session_decision,
)

__all__ = ["_reset_db_and_auth", "auth_settings", "clock", "keys", "outbound_private"]

MONEY_TABLES = (
    "guide_operator_remuneration_versions",
    "guide_operator_remuneration_days",
    "guide_operator_remuneration_effective",
)


def priced(event=None, *, amounts=(None, 0), default=None):
    event = copy.deepcopy(event) if event else seed()
    package = event["payload"]["working_package"]
    package["remuneration"] = {
        "schema_version": "assignment.remuneration.v1",
        "currency": "USD",
        "scale": 0,
        "default_daily_usd": default,
        "days": [
            {
                "tour_day_id": day["tour_day_id"],
                "amount_usd": amount,
                "source": "manual",
            }
            for day, amount in zip(package["days"], amounts, strict=True)
        ],
    }
    return event


def receive(event, **flags):
    return receive_assignment_event_v2(
        event,
        assignment_id=event["payload"]["assignment_id"],
        receive_enabled=True,
        money_receive_enabled=True,
        **flags,
    )


def decide(event, action="accept", version=1, event_id=None, guide=None):
    return domain._apply_explicit_projection_decision_local(
        guide or event["payload"]["guide_os_id"],
        event["payload"]["assignment_id"],
        action=action,
        version_number=version,
        event_id=event_id or str(uuid4()),
        occurred_at=NOW,
        local_money_enabled=True,
    )


def ledger():
    return {table: records(table) for table in MONEY_TABLES}


def all_state():
    return {**fingerprint(), **ledger()}


def test_offer_is_proposed_until_accept_and_disabled_replay_never_strips():
    event = priced()
    before = all_state()
    for flag in (False, None, 1, "true"):
        with pytest.raises(domain.GuideOperatorAssignmentError):
            receive_assignment_event_v2(
                event,
                assignment_id=event["payload"]["assignment_id"],
                receive_enabled=True,
                money_receive_enabled=flag,
            )
        assert all_state() == before
    for flag in (False, None, 1, "true"):
        with pytest.raises(AssignmentV2ReceiveDisabled):
            receive_assignment_event_v2(
                event,
                assignment_id=event["payload"]["assignment_id"],
                receive_enabled=flag,
                money_receive_enabled=True,
            )
    assert receive(event)["status"] == "offered"
    assert all(not value for value in ledger().values())
    assert not rows(event["payload"]["assignment_id"])
    with get_db_connection() as conn:
        retained = json.loads(
            conn.execute(
                "SELECT working_package_json FROM guide_operator_assignment_versions"
            ).fetchone()[0]
        )
    assert retained == event["payload"]["working_package"]
    before = all_state()
    assert receive(event)["replayed"]
    assert all_state() == before
    with pytest.raises(domain.AssignmentValidationError):
        receive_assignment_event_v2(
            event, assignment_id=event["payload"]["assignment_id"], receive_enabled=True
        )
    assert all_state() == before
    decide(event)
    assert records(MONEY_TABLES[0])[0]["unknown_day_count"] == 1
    assert [r["amount_usd"] for r in records(MONEY_TABLES[1])] == [None, 0]
    assert len(rows(event["payload"]["assignment_id"])) == 2


@pytest.mark.parametrize("field", ["amount", "default"])
@pytest.mark.parametrize("value", [True, False, 1.0, 1.25, "7", -1, 9007199254740992])
def test_strict_wire_money_before_any_write(field, value):
    event = priced()
    money = event["payload"]["working_package"]["remuneration"]
    if field == "amount":
        money["days"][0]["amount_usd"] = value
    else:
        money["default_daily_usd"] = value
    before = all_state()
    with pytest.raises(domain.AssignmentValidationError):
        receive(event)
    assert all_state() == before


@pytest.mark.parametrize(
    "change",
    [
        "currency",
        "scale",
        "bool_scale",
        "schema",
        "extra",
        "day_extra",
        "duplicate",
        "foreign",
        "missing",
        "null_days",
        "default_mismatch",
        "source",
        "overflow",
    ],
)
def test_exact_money_shape_and_selected_day_coverage(change):
    event = priced()
    money = event["payload"]["working_package"]["remuneration"]
    if change == "currency":
        money["currency"] = "EUR"
    if change == "scale":
        money["scale"] = 2
    if change == "bool_scale":
        money["scale"] = False
    if change == "schema":
        money["schema_version"] = "other"
    if change == "extra":
        money["paid"] = True
    if change == "day_extra":
        money["days"][0]["date"] = "2026-11-10"
    if change == "duplicate":
        money["days"][1] = money["days"][0]
    if change == "foreign":
        money["days"][0]["tour_day_id"] = str(uuid4())
    if change == "missing":
        money["days"].pop()
    if change == "null_days":
        money["days"] = None
    if change == "default_mismatch":
        money["days"][1]["source"] = "default"
    if change == "source":
        money["days"][0]["source"] = "inferred"
    if change == "overflow":
        money["days"][0]["amount_usd"] = 9007199254740991
        money["days"][1]["amount_usd"] = 1
    before = all_state()
    with pytest.raises(domain.AssignmentValidationError):
        receive(event)
    assert all_state() == before


def test_valid_boundary_and_explicit_unknown_default():
    for amounts, default in (
        ((9007199254740991, 0), 9007199254740991),
        ((None, None), None),
    ):
        event = priced(amounts=amounts, default=default)
        event["payload"]["working_package"]["remuneration"]["days"][0]["source"] = (
            "default"
        )
        assert (
            validate_event(
                event,
                assignment_id=event["payload"]["assignment_id"],
                remuneration_enabled=True,
            )
            == event
        )
        with pytest.raises(domain.AssignmentValidationError):
            validate_package(event["payload"]["working_package"])
        before = copy.deepcopy(event)
        receive(event)
        assert event == before


def test_ordinary_identical_money_advances_package_without_duplicate_accruals():
    event = priced()
    receive(event)
    decide(event)
    agreed = ledger()
    second = published(event)
    receive(second)
    assert ledger() == agreed
    third = published(second, number=3, previous=2)
    # Money rows are keyed by day ID, so a harmless wire order difference is identical.
    third["payload"]["working_package"]["remuneration"]["days"].reverse()
    receive(third)
    assert ledger() == agreed
    assert state(event["payload"]["assignment_id"])["active_version_number"] == 3
    assert all(
        row["active_version_number"] == 3
        for row in rows(event["payload"]["assignment_id"])
    )
    assert receive(third)["replayed"]
    assert ledger() == agreed
    pending = priced(
        published(third, number=4, previous=3, severity="critical"),
        amounts=(50, 60),
        default=100,
    )
    receive(pending)
    assert ledger() == agreed
    decide(event, "confirm_critical", 4)
    assert [r["version_number"] for r in records(MONEY_TABLES[0])] == [1, 4]
    assert records(MONEY_TABLES[0])[-1]["known_total_usd"] == 110
    assert all(r["effective_version_number"] == 4 for r in records(MONEY_TABLES[2]))


@pytest.mark.parametrize(
    "change", ["amount", "default", "source", "introduce", "strip"]
)
def test_every_money_change_requires_critical_and_no_stripping(change):
    event = seed() if change == "introduce" else priced()
    receive(event)
    decide(event)
    update = published(event)
    if change == "introduce":
        update = priced(update)
    else:
        money = update["payload"]["working_package"]["remuneration"]
        if change == "amount":
            money["days"][0]["amount_usd"] = 40
        if change == "default":
            money["default_daily_usd"] = 10
        if change == "source":
            money["days"][0]["source"] = "default"
        if change == "strip":
            update["payload"]["working_package"]["remuneration"] = None
    before = all_state()
    with pytest.raises(domain.AssignmentValidationError):
        receive(update)
    assert all_state() == before
    update["payload"]["severity"] = "critical"
    update["payload"]["change_summary"][0]["severity"] = "critical"
    if change == "strip":
        with pytest.raises(domain.AssignmentValidationError):
            receive(update)
    else:
        receive(update)
        assert ledger() == {key: before[key] for key in MONEY_TABLES}
        decide(event, "confirm_critical", 2)


def test_critical_reject_next_confirm_cancel_and_terminal_replay():
    event = priced()
    receive(event)
    decide(event)
    first = ledger()
    rejected = priced(published(event, severity="critical"), amounts=(20, 30))
    receive(rejected)
    assert ledger() == first
    reject_id = str(uuid4())
    decide(event, "reject_critical", 2, reject_id)
    assert ledger() == first
    assert decide(event, "reject_critical", 2, reject_id)["replayed"]
    confirmed = priced(
        published(event, number=3, severity="critical"), amounts=(40, 50)
    )
    receive(confirmed)
    confirm_id = str(uuid4())
    decide(event, "confirm_critical", 3, confirm_id)
    assert [r["version_number"] for r in records(MONEY_TABLES[0])] == [1, 3]
    before = all_state()
    assert decide(event, "confirm_critical", 3, confirm_id)["replayed"]
    assert all_state() == before
    decide(event, "cancel", 3)
    assert all(
        r["state"] == "cancelled" and r["effective_version_number"] is None
        for r in records(MONEY_TABLES[2])
    )
    before = all_state()
    assert receive(event)["status"] == "cancelled"
    assert all_state() == before
    with pytest.raises(domain.AssignmentNotActionableError):
        receive(published(confirmed, number=4, previous=3))
    assert all_state() == before


@pytest.mark.parametrize(
    "kind,hook",
    [
        ("offer", "_OFFER_INTAKE_FAILURE_HOOK"),
        ("ordinary", "_ORDINARY_VERSION_FAILURE_HOOK"),
        ("critical", "_CRITICAL_VERSION_INTAKE_FAILURE_HOOK"),
    ],
)
def test_intake_rollback_including_agreed_state(monkeypatch, kind, hook):
    event = priced()
    if kind != "offer":
        receive(event)
        decide(event)
    update = event if kind == "offer" else published(event, severity=kind)
    if kind == "critical":
        update = priced(update, amounts=(50, 60))
    before = all_state()

    def fail():
        raise RuntimeError("isolated rollback")

    monkeypatch.setattr(domain, hook, fail)
    with pytest.raises(RuntimeError, match="isolated rollback"):
        receive(update)
    assert all_state() == before


def test_identity_version_order_and_conflicting_replay():
    event = priced()
    receive(event)
    decide(event)
    before = all_state()
    altered = priced(event, amounts=(3, 4))
    with pytest.raises(domain.AssignmentConflictError):
        receive(altered)
    for field in ("company_id", "guide_os_id", "id"):
        update = published(event, severity="critical")
        package = update["payload"]["working_package"]
        if field == "company_id":
            package[field] = str(uuid4())
        else:
            package["assignment"][field] = str(uuid4())
        with pytest.raises(domain.GuideOperatorAssignmentError):
            receive(update)
        assert all_state() == before
    for number, previous in ((3, 1), (2, 2)):
        with pytest.raises(domain.AssignmentValidationError):
            receive(published(event, number=number, previous=previous))
    register_user(502)
    with pytest.raises(domain.AssignmentNotFoundError):
        decide(event, guide=get_guide_os_id(502))
    assert domain.accept_assignment(
        event["payload"]["guide_os_id"],
        event["payload"]["assignment_id"],
        decision_event_id=str(uuid4()),
    ).replayed
    assert all_state() == before


@pytest.mark.parametrize(
    "value", [None, 0, 9007199254740991, True, 1.0, "1", -1, 9007199254740992]
)
def test_operator_scalar_schema_compatibility_without_importing_operator_runtime(value):
    path = (
        Path(__file__).resolve().parents[2]
        / "guide operator"
        / "api"
        / "remuneration_schemas.py"
    )
    if not path.exists():
        pytest.skip("Sibling Operator scalar schemas unavailable")
    spec = importlib.util.spec_from_file_location("operator_money_fixture_schema", path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    try:
        spec.loader.exec_module(module)
        event = priced(amounts=(value, 0), default=value)
        expected = (
            value is None or type(value) is int and 0 <= value <= 9007199254740991
        )
        if expected:
            module.DefaultRemuneration.model_validate(
                {"expected_revision": 1, "default_daily_usd": value}
            )
            for day in event["payload"]["working_package"]["remuneration"]["days"]:
                assert module.DailyRemuneration.model_validate(day).model_dump() == day
            validate_package(
                event["payload"]["working_package"], remuneration_enabled=True
            )
        else:
            with pytest.raises(ValueError):
                module.DefaultRemuneration.model_validate(
                    {"expected_revision": 1, "default_daily_usd": value}
                )
            with pytest.raises(domain.AssignmentValidationError):
                validate_package(
                    event["payload"]["working_package"], remuneration_enabled=True
                )
    finally:
        sys.modules.pop(spec.name, None)


def test_financially_nonempty_projection_not_relaxed_by_money_intake():
    event = priced()
    receive(event)
    decide(event)

    def inject(conn):
        conn.execute("DROP TRIGGER trg_tours_operator_managed_no_update")
        conn.execute("UPDATE tours SET income=0 WHERE source='guide_operator'")

    run_write_with_retry(inject)
    before = all_state()
    for severity in ("ordinary", "critical"):
        with pytest.raises(domain.AssignmentValidationError):
            receive(published(event, severity=severity))
        assert all_state() == before


@pytest.mark.parametrize(
    "authentication", ["missing", "invalid", "wrong_scope", "valid"]
)
def test_current_authenticated_http_money_gate_stays_closed(
    auth_settings, clock, keys, authentication
):
    event = priced()
    before = all_state()
    token = mint_token(keys[0], scope=SCOPE_OFFERS_WRITE)
    if authentication == "missing":
        token = None
    if authentication == "invalid":
        token = "invalid-token"
    if authentication == "wrong_scope":
        token = mint_token(keys[0], scope="guide-operator:availability:read")
    status, body = post(auth_settings, clock, event, token=token)
    assert (
        status
        == {"missing": 401, "invalid": 401, "wrong_scope": 401, "valid": 400}[
            authentication
        ]
    )
    assert "error" in body
    assert all_state() == before


def test_cancel_after_ordinary_versions_closes_original_agreement_without_duplication():
    event = priced()
    receive(event)
    decide(event)
    update = published(event)
    receive(update)
    historical = records(MONEY_TABLES[1])
    decide(event, "cancel", 2)
    assert records(MONEY_TABLES[1]) == historical
    assert len(records(MONEY_TABLES[0])) == 1
    assert all(
        r["state"] == "cancelled" and r["effective_version_number"] is None
        for r in records(MONEY_TABLES[2])
    )


@pytest.mark.parametrize("corruption", ["severity", "money", "date", "gap"])
def test_intervening_versions_cannot_bypass_agreed_history(corruption):
    event = priced()
    receive(event)
    decide(event)
    second = published(event)
    receive(second)
    third = published(second, number=3, previous=2)
    receive(third)

    def corrupt(conn):
        assignment = event["payload"]["assignment_id"]
        if corruption == "gap":
            conn.execute(
                "DELETE FROM guide_operator_assignment_versions WHERE assignment_id=? AND version_number=2",
                (assignment,),
            )
            return
        if corruption == "severity":
            conn.execute(
                "UPDATE guide_operator_assignment_versions SET severity='critical' WHERE assignment_id=? AND version_number=2",
                (assignment,),
            )
            return
        package = copy.deepcopy(second["payload"]["working_package"])
        if corruption == "money":
            package["remuneration"]["days"][0]["amount_usd"] = 25
        if corruption == "date":
            package["days"][0]["date"] = "2026-11-11"
        conn.execute(
            "UPDATE guide_operator_assignment_versions SET working_package_json=? WHERE assignment_id=? AND version_number=2",
            (json.dumps(package), assignment),
        )

    run_write_with_retry(corrupt)
    before = all_state()
    with pytest.raises(domain.AssignmentValidationError):
        receive(published(third, number=4, previous=3, severity="critical"))
    assert all_state() == before


def test_ordinary_after_rejected_critical_keeps_last_agreement_for_later_confirm():
    event = priced()
    receive(event)
    decide(event)
    ordinary = published(event)
    receive(ordinary)
    agreed = ledger()
    rejected = priced(
        published(ordinary, number=3, previous=2, severity="critical"), amounts=(70, 90)
    )
    receive(rejected)
    decide(event, "reject_critical", 3)
    fourth = published(ordinary, number=4, previous=2)
    receive(fourth)
    assert ledger() == agreed
    fifth = priced(
        published(fourth, number=5, previous=4, severity="critical"), amounts=(50, 60)
    )
    receive(fifth)
    assert ledger() == agreed
    decide(event, "confirm_critical", 5)
    assert [r["version_number"] for r in records(MONEY_TABLES[0])] == [1, 5]
    assert records(MONEY_TABLES[0])[-1]["known_total_usd"] == 110


def test_rejected_version_proof_is_bound_to_the_same_guide():
    event = priced()
    receive(event)
    decide(event)
    rejected = priced(published(event, severity="critical"), amounts=(70, 90))
    receive(rejected)
    decide(event, "reject_critical", 2)
    third = published(event, number=3, previous=1)
    receive(third)
    run_write_with_retry(
        lambda conn: conn.execute(
            "UPDATE guide_operator_critical_version_decisions SET guide_os_id=? WHERE assignment_id=? AND version_number=2",
            (str(uuid4()), event["payload"]["assignment_id"]),
        )
    )
    before = all_state()
    with pytest.raises(domain.AssignmentValidationError):
        receive(published(third, number=4, previous=3, severity="critical"))
    assert all_state() == before


# 5A.2B: actual authenticated HTTP intake and session-bound continuation.
MONEY_FLAG = "GUIDE_OS_GUIDE_OPERATOR_ASSIGNMENT_REMUNERATION_V1_RECEIVE_ENABLED"
V2_FLAG = "GUIDE_OS_GUIDE_OPERATOR_ASSIGNMENT_EXPLICIT_DAYS_V2_RECEIVE_ENABLED"
INTEGRATION_FLAG = "GUIDE_OS_GUIDE_OPERATOR_INTEGRATION_ENABLED"
MONEY_ON = GuideOperatorIntegrationSettings(
    enabled=True,
    assignment_explicit_days_v2_receive_enabled=True,
    assignment_remuneration_v1_receive_enabled=True,
)
V2_ON = GuideOperatorIntegrationSettings(
    enabled=True, assignment_explicit_days_v2_receive_enabled=True
)


def money_http(auth, clock, keys, event, *, config=MONEY_ON, **kwargs):
    version = event["event_type"] == "assignment.version.published.v2"
    token = kwargs.pop(
        "token",
        mint_token(
            keys[0], scope=SCOPE_VERSIONS_WRITE if version else SCOPE_OFFERS_WRITE
        ),
    )
    return post(
        auth,
        clock,
        event,
        config=config,
        token=token,
        target=kwargs.pop("target", intake_path(event, version=version)),
        **kwargs,
    )


def test_receive_settings_are_separate_default_off_and_dependent():
    assert (
        GuideOperatorIntegrationSettings().assignment_remuneration_v1_receive_enabled
        is False
    )
    base = {INTEGRATION_FLAG: "true", V2_FLAG: "true"}
    assert not GuideOperatorIntegrationSettings.from_env(
        base
    ).assignment_remuneration_v1_receive_enabled
    assert (
        GuideOperatorIntegrationSettings.from_env({**base, MONEY_FLAG: "true"})
        == MONEY_ON
    )
    assert (
        GuideOperatorIntegrationSettings.from_env({MONEY_FLAG: "true"}).enabled is False
    )
    for flag in ("yes-please", "2", None, 1):
        with pytest.raises(GuideOperatorIntegrationConfigurationError):
            GuideOperatorIntegrationSettings.from_env({**base, MONEY_FLAG: flag})
    with pytest.raises(GuideOperatorIntegrationConfigurationError):
        GuideOperatorIntegrationSettings.from_env(
            {INTEGRATION_FLAG: "true", MONEY_FLAG: "true"}
        )
    for explicit, enabled in ((False, True), (True, False), (1, True)):
        with pytest.raises(GuideOperatorIntegrationConfigurationError):
            GuideOperatorIntegrationSettings(
                enabled=enabled,
                assignment_explicit_days_v2_receive_enabled=explicit,
                assignment_remuneration_v1_receive_enabled=True,
            )


@pytest.mark.parametrize(
    "config,status",
    [
        (V2_ON, 400),
        (GuideOperatorIntegrationSettings(enabled=True), 503),
        (GuideOperatorIntegrationSettings(), 503),
    ],
)
def test_money_capability_off_has_no_domain_writes(
    auth_settings, clock, keys, config, status
):
    event = priced()
    before = all_state()
    assert money_http(auth_settings, clock, keys, event, config=config)[0] == status
    assert all_state() == before


def test_money_off_preserves_unpriced_v2(auth_settings, clock, keys):
    event = seed()
    assert money_http(auth_settings, clock, keys, event, config=V2_ON)[0] == 200
    assert session_decision(event, "accept")[0] == 200
    assert not records(MONEY_TABLES[0])


def test_authenticated_money_lifecycle_and_intake_disabled_continuity(
    auth_settings, clock, keys, monkeypatch
):
    event = priced()
    identity = event["payload"]["assignment_id"]
    assert money_http(auth_settings, clock, keys, event)[0] == 200
    assert all(not rows for rows in ledger().values())
    assert not rows(identity)
    # Receive flags govern new work, not consent and release for retained obligations.
    for flag in (INTEGRATION_FLAG, V2_FLAG, MONEY_FLAG):
        monkeypatch.setenv(flag, "false")
    assert session_read(event)[0] == 200
    register_user(777)
    assert (
        session_decision(
            event, "accept", user=777, guideOsId=event["payload"]["guide_os_id"]
        )[0]
        == 404
    )
    accept_id = str(uuid4())
    assert (
        session_decision(event, "accept", event_id=accept_id, guideOsId=str(uuid4()))[0]
        == 200
    )
    accepted = ledger()
    assert session_decision(event, "accept", event_id=accept_id)[1]["data"]["replayed"]
    assert ledger() == accepted
    ordinary = published(event)
    assert money_http(auth_settings, clock, keys, ordinary)[0] == 200
    stored = all_state()
    assert money_http(auth_settings, clock, keys, ordinary)[0] == 200
    assert all_state() == stored
    assert ledger() == accepted
    assert session_decision(event, "acknowledge-version", version=2)[0] == 200
    critical = priced(
        published(ordinary, number=3, previous=2, severity="critical"), amounts=(20, 30)
    )
    assert money_http(auth_settings, clock, keys, critical)[0] == 200
    stored = all_state()
    assert money_http(auth_settings, clock, keys, critical)[0] == 200
    assert all_state() == stored
    assert session_read(event)[0] == 200
    assert ledger() == accepted
    assert session_decision(event, "reject-critical", version=3)[0] == 200
    assert ledger() == accepted
    confirmed = priced(
        published(ordinary, number=4, previous=2, severity="critical"), amounts=(50, 60)
    )
    assert money_http(auth_settings, clock, keys, confirmed)[0] == 200
    assert session_decision(event, "confirm-critical", version=4)[0] == 200
    assert [r["version_number"] for r in records(MONEY_TABLES[0])] == [1, 4]
    assert records(MONEY_TABLES[0])[-1]["known_total_usd"] == 110
    assert all(
        r["income"] is None and r["payment_status"] == "unpaid" for r in rows(identity)
    )
    history = records(MONEY_TABLES[1])
    cancelled = terminal(event, version=4)
    assert (
        post(
            auth_settings,
            clock,
            cancelled,
            config=GuideOperatorIntegrationSettings.disabled(),
            target=f"/integration/v1/assignments/{identity}/cancelled",
            token=mint_token(keys[0], scope=SCOPE_CANCELLATIONS_WRITE),
        )[0]
        == 200
    )
    assert send_terminal(auth_settings, clock, keys, cancelled)[0] == 200
    assert records(MONEY_TABLES[1]) == history and not rows(identity)
    assert all(r["state"] == "cancelled" for r in records(MONEY_TABLES[2]))
    before = all_state()
    assert (
        money_http(
            auth_settings, clock, keys, published(confirmed, number=5, previous=4)
        )[0]
        == 409
    )
    assert all_state() == before
    # Replay of the old offer cannot reopen cancelled work.
    assert money_http(auth_settings, clock, keys, event)[0] == 200
    assert state(identity)["status"] == "cancelled" and all_state() == before
    _check_operator_returns(identity)


def _check_operator_returns(identity):
    import subprocess

    root = Path(__file__).resolve().parents[2] / "guide operator"
    runtime = root / ".venv/bin/python"
    if not runtime.exists():
        pytest.skip("Operator runtime absent: return contracts UNVERIFIED")
    with get_db_connection() as conn:
        events = [
            {
                "event_id": r["event_id"],
                "event_type": r["event_type"],
                "occurred_at": r["created_at"],
                "payload": json.loads(r["payload_json"]),
            }
            for r in conn.execute(
                "SELECT * FROM guide_operator_outbox WHERE aggregate_id=? AND aggregate_type='guide_assignment'",
                (identity,),
            )
        ]
    script = """import json, os, sys
os.environ['DATABASE_URL']='sqlite+aiosqlite:///:memory:'
from services.inbound_events import FrozenEventEnvelope, AssignmentDecisionPayload, CriticalVersionDecidedPayload, VersionAcknowledgedPayload, VersionAppliedAckPayload, VersionReceivedAckPayload, CancellationAckPayload
models={'assignment.decision.v1':AssignmentDecisionPayload,'assignment.critical_version.decided.v1':CriticalVersionDecidedPayload,'assignment.version.acknowledged.v1':VersionAcknowledgedPayload,'assignment.version.applied.ack.v1':VersionAppliedAckPayload,'assignment.version.received.ack.v1':VersionReceivedAckPayload,'assignment.cancellation.ack.v1':CancellationAckPayload}
items=json.load(sys.stdin)
for item in items:
    envelope=FrozenEventEnvelope.model_validate(item)
    models[envelope.event_type].model_validate(envelope.payload)
print(len(items))
"""
    result = subprocess.run(
        [str(runtime), "-c", script],
        input=json.dumps(events),
        cwd=root,
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert result.returncode == 0, result.stderr[-1000:]
    assert int(result.stdout) == len(events) == 8


@pytest.mark.parametrize(
    "change",
    [
        "fraction",
        "bool",
        "string",
        "negative",
        "overflow",
        "foreign",
        "missing",
        "duplicate",
        "source",
        "currency",
        "scale",
    ],
)
def test_http_rejects_malformed_money_atomically(auth_settings, clock, keys, change):
    event = priced()
    money = event["payload"]["working_package"]["remuneration"]
    bad = {
        "fraction": 1.5,
        "bool": True,
        "string": "7",
        "negative": -1,
        "overflow": 9007199254740992,
    }
    if change in bad:
        money["days"][0]["amount_usd"] = bad[change]
    if change == "foreign":
        money["days"][0]["tour_day_id"] = str(uuid4())
    if change == "missing":
        money["days"].pop()
    if change == "duplicate":
        money["days"][1] = money["days"][0]
    if change == "source":
        money["days"][1]["source"] = "default"
    if change == "currency":
        money["currency"] = "EUR"
    if change == "scale":
        money["scale"] = 2
    before = all_state()
    assert money_http(auth_settings, clock, keys, event)[0] == 400
    assert all_state() == before


@pytest.mark.parametrize(
    "failure", ["missing", "bad", "scope", "path", "company", "guide", "body_limit"]
)
def test_enabled_money_http_auth_identity_and_limits(
    auth_settings, clock, keys, failure
):
    from web_api.guide_operator_integration import MAX_REQUEST_BODY_BYTES

    event = priced()
    options = {}
    expected = 400
    if failure == "missing":
        options["token"] = None
        expected = 401
    if failure == "bad":
        options["token"] = "invalid"
        expected = 401
    if failure == "scope":
        options["token"] = mint_token(keys[0], scope=SCOPE_VERSIONS_WRITE)
        expected = 401
    if failure == "path":
        options["target"] = f"/integration/v2/assignments/{uuid4()}/offered"
    if failure == "company":
        event["payload"]["company_id"] = str(uuid4())
        event["payload"]["working_package"]["company_id"] = event["payload"][
            "company_id"
        ]
        expected = 403
    if failure == "guide":
        register_user(777)
        event["payload"]["guide_os_id"] = get_guide_os_id(777)
        event["payload"]["working_package"]["assignment"]["guide_os_id"] = event[
            "payload"
        ]["guide_os_id"]
        expected = 403
    if failure == "body_limit":
        options["raw"] = " " * (MAX_REQUEST_BODY_BYTES + 1)
        expected = 400
    before = all_state()
    assert money_http(auth_settings, clock, keys, event, **options)[0] == expected
    assert all_state() == before


@pytest.mark.parametrize(
    "kind,hook",
    [
        ("offer", "_OFFER_INTAKE_FAILURE_HOOK"),
        ("ordinary", "_ORDINARY_VERSION_FAILURE_HOOK"),
        ("critical", "_CRITICAL_VERSION_INTAKE_FAILURE_HOOK"),
    ],
)
def test_money_http_rollback(auth_settings, clock, keys, monkeypatch, kind, hook):
    event = priced()
    if kind != "offer":
        assert money_http(auth_settings, clock, keys, event)[0] == 200
        assert session_decision(event, "accept")[0] == 200
    update = event if kind == "offer" else published(event, severity=kind)
    if kind == "critical":
        update = priced(update, amounts=(50, 60))
    before = all_state()

    def fail():
        raise domain.AssignmentValidationError("isolated injected rollback")

    monkeypatch.setattr(domain, hook, fail)
    assert money_http(auth_settings, clock, keys, update)[0] == 400
    assert all_state() == before


@pytest.mark.parametrize("kind", ["withdrawn", "expired"])
def test_priced_offer_terminal_actions_when_receive_disabled(
    auth_settings, clock, keys, kind
):
    event = priced()
    assert money_http(auth_settings, clock, keys, event)[0] == 200
    assert send_terminal(auth_settings, clock, keys, terminal(event, kind))[0] == 200
    assert not rows(event["payload"]["assignment_id"]) and not records(MONEY_TABLES[0])


@pytest.mark.parametrize(
    "fault", ["source_event", "receipt_guide", "receipt_assignment", "receipt_version"]
)
def test_lifecycle_cannot_borrow_unrelated_admission(auth_settings, clock, keys, fault):
    event = priced()
    assert money_http(auth_settings, clock, keys, event)[0] == 200
    if fault == "receipt_version":
        assert session_decision(event, "accept")[0] == 200
        update = priced(published(event, severity="critical"), amounts=(30, 40))
        assert money_http(auth_settings, clock, keys, update)[0] == 200

    def corrupt(conn):
        identity = event["payload"]["assignment_id"]
        if fault == "source_event":
            conn.execute(
                "UPDATE guide_operator_assignment_versions SET source_event_id=? WHERE assignment_id=?",
                (str(uuid4()), identity),
            )
        if fault == "receipt_guide":
            conn.execute(
                "UPDATE guide_operator_offer_inbox SET guide_os_id=? WHERE assignment_id=?",
                (str(uuid4()), identity),
            )
        if fault == "receipt_assignment":
            conn.execute(
                "UPDATE guide_operator_offer_inbox SET assignment_id=? WHERE assignment_id=?",
                (str(uuid4()), identity),
            )
        if fault == "receipt_version":
            conn.execute(
                "UPDATE guide_operator_version_inbox SET version_number=99 WHERE assignment_id=?",
                (identity,),
            )

    run_write_with_retry(corrupt)
    before = all_state()
    action = "confirm-critical" if fault == "receipt_version" else "accept"
    assert (
        session_decision(
            event, action, **({"version": 2} if fault == "receipt_version" else {})
        )[0]
        == 400
    )
    assert all_state() == before


@pytest.mark.parametrize("change", ["amount", "default", "source", "strip"])
def test_money_http_ordinary_never_applies_changed_conditions(
    auth_settings, clock, keys, change
):
    event = priced()
    assert money_http(auth_settings, clock, keys, event)[0] == 200
    assert session_decision(event, "accept")[0] == 200
    update = published(event)
    money = update["payload"]["working_package"]["remuneration"]
    if change == "amount":
        money["days"][0]["amount_usd"] = 10
    if change == "default":
        money["default_daily_usd"] = 10
    if change == "source":
        money["days"][0]["source"] = "default"
    if change == "strip":
        update["payload"]["working_package"]["remuneration"] = None
    before = all_state()
    assert money_http(auth_settings, clock, keys, update)[0] == 400
    assert all_state() == before


@pytest.mark.parametrize(
    "action,hook",
    [
        ("accept", "_ACCEPT_FAILURE_HOOK"),
        ("confirm-critical", "_CRITICAL_VERSION_DECISION_FAILURE_HOOK"),
    ],
)
def test_money_session_atomic_rollback(
    auth_settings, clock, keys, monkeypatch, action, hook
):
    event = priced()
    assert money_http(auth_settings, clock, keys, event)[0] == 200
    options = {}
    if action == "confirm-critical":
        assert session_decision(event, "accept")[0] == 200
        update = priced(published(event, severity="critical"), amounts=(30, 40))
        assert money_http(auth_settings, clock, keys, update)[0] == 200
        options["version"] = 2
    before = all_state()

    def fail():
        raise domain.AssignmentValidationError("injected money decision rollback")

    monkeypatch.setattr(domain, hook, fail)
    assert session_decision(event, action, **options)[0] == 400
    assert all_state() == before


@pytest.mark.parametrize("financial", ["zero", "paid"])
def test_money_http_lifecycle_protects_financial_projections(
    auth_settings, clock, keys, financial
):
    from database.db import init_db

    event = priced()
    assert money_http(auth_settings, clock, keys, event)[0] == 200
    assert session_decision(event, "accept")[0] == 200
    update = priced(published(event, severity="critical"), amounts=(40, 50))
    assert money_http(auth_settings, clock, keys, update)[0] == 200

    def inject(conn):
        conn.execute("DROP TRIGGER trg_tours_operator_managed_no_update")
        if financial == "zero":
            conn.execute("UPDATE tours SET income=0 WHERE source='guide_operator'")
        else:
            conn.execute(
                "UPDATE tours SET payment_status='paid' WHERE source='guide_operator'"
            )

    run_write_with_retry(inject)
    init_db()
    before = all_state()
    assert session_decision(event, "confirm-critical", version=2)[0] == 400
    assert send_terminal(auth_settings, clock, keys, terminal(event))[0] == 400
    assert all_state() == before


def test_cancellation_prevents_pending_money_confirmation(auth_settings, clock, keys):
    event = priced()
    assert money_http(auth_settings, clock, keys, event)[0] == 200
    assert session_decision(event, "accept")[0] == 200
    critical = priced(published(event, severity="critical"), amounts=(50, 60))
    assert money_http(auth_settings, clock, keys, critical)[0] == 200
    assert send_terminal(auth_settings, clock, keys, terminal(event))[0] == 200
    before = all_state()
    assert session_decision(event, "confirm-critical", version=2)[0] == 409
    assert all_state() == before


@pytest.mark.parametrize(
    "default,amounts,sources,total,unknown",
    [
        (0, (0, None), ("default", "manual"), 0, 1),
        (100, (100, 0), ("default", "manual"), 100, 0),
        (None, (None, None), ("default", "default"), 0, 2),
    ],
)
def test_http_materialized_defaults_preserve_manual_null_and_zero(
    auth_settings, clock, keys, default, amounts, sources, total, unknown
):
    event = priced(amounts=amounts, default=default)
    money = event["payload"]["working_package"]["remuneration"]
    for day, source in zip(money["days"], sources, strict=True):
        day["source"] = source
    assert money_http(auth_settings, clock, keys, event)[0] == 200
    assert not records(MONEY_TABLES[0])
    assert session_decision(event, "accept")[0] == 200
    header = records(MONEY_TABLES[0])[0]
    assert (header["known_total_usd"], header["unknown_day_count"]) == (total, unknown)
    assert [r["amount_usd"] for r in records(MONEY_TABLES[1])] == list(amounts)
    assert [r["source"] for r in records(MONEY_TABLES[1])] == list(sources)


def test_money_offer_can_be_declined_without_agreed_accruals(
    auth_settings, clock, keys, monkeypatch
):
    event = priced()
    assert money_http(auth_settings, clock, keys, event)[0] == 200
    monkeypatch.setenv(MONEY_FLAG, "false")
    assert session_decision(event, "decline")[0] == 200
    assert state(event["payload"]["assignment_id"])["status"] == "declined"
    assert not records(MONEY_TABLES[0]) and not rows(event["payload"]["assignment_id"])
