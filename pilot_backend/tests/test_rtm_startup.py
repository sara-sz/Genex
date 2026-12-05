"""RTM startup Slice 1 — the ONE product action that starts RTM monitoring.

Over the SAME `Recal` world as the P0-B2a / exception / renewal / clinician-
work suites, and through the REAL WSGI routes. Plan activated Tue 2026-11-17
(America/New_York). A NEW fictional child per test.
"""

from __future__ import annotations

import dataclasses
import json

import pytest

from pilot_backend.domain.goals import GoalKind, GoalRef
from pilot_backend.domain.connections import ProviderChildConnection
from pilot_backend.domain.rtm import RTMEpisode
from pilot_backend.rtm.clinician_work import ClinicianWorkRefused, ClinicianWorkService
from pilot_backend.rtm.service import RTMService

from .test_p0b2a_developmental_recalibration import CHILD, W1, Recal

START = f"/pilot/children/{CHILD}/rtm-start"
VIEW = f"/pilot/children/{CHILD}/rtm"
CONFIRM = {"clinically_appropriate": True, "caregiver_consent_documented": True,
           "no_billing_guarantee_acknowledged": True}
ATTEST = dict(clinical_outcome="Fictional outcome.",
              included_in_other_billed_service=False, attested=True)
STARTUP_LEAKS = ("rsta_", "repi_", "rper_", "startup", "caregiver_consent",
                 "clinically_appropriate", "rtm_start", "payer", "technology")


def _rows(r, collection):
    return [d for _i, d in r.repos.store.list_all(collection)]


def _events(r, action):
    return [e for e in _rows(r, "pilot_audit_events")
            if e["action"] == action and e["result"] == "success"]


def _rtm_state(r):
    return {c: len(_rows(r, c)) for c in (
        "pilot_rtm_episodes", "pilot_rtm_periods", "pilot_rtm_startup_attestations",
        "pilot_time_entries", "pilot_clinician_work_suggestions",
        "pilot_identity_claims")}


def _startup(r, token="pr"):
    status, body = r.http("GET", VIEW, token=token)
    return status, (body.get("startup") if status == 200 else body)


def _connect_pr2(r):
    """Provider `pr2` becomes a CONNECTED but NON-managing provider."""
    other = r.world.other_provider
    link = r.repos.provider_child.connect(ProviderChildConnection.create(
        other.provider_id, CHILD, other.practice_id,
        actor_id=other.provider_id, now=r.clock()))
    r.repos.provider_child.activate(link.connection_id, now=r.clock())


# ===========================================================================
# Authorization — managing clinician only
# ===========================================================================


def test_not_started_state_is_shown_to_the_managing_clinician_only(monkeypatch):
    r = Recal(monkeypatch, start="step_3")
    status, s = _startup(r)
    assert status == 200 and s["state"] == "not_started" and s["blockers"] == []
    assert s["today"] == W1 and s["current_month"] == "2026-11"
    assert s["plan"]["timezone_of_record"] == "America/New_York"
    assert [g["goal_id"] for g in s["plan"]["goals"]] == [r.goal.ref.goal_id]
    assert s["attestation"] is None and s["episode_id"] is None
    assert (s["payer_coverage"], s["technology_status"]) == (
        "not_recorded_in_genex", "not_declared")
    _connect_pr2(r)
    for token in ("cg", "pr2"):
        assert r.http("GET", VIEW, token=token)[0] == 403, token


@pytest.mark.parametrize("token", ["cg", "pr2-unrelated", "pr2-connected"])
def test_only_the_managing_clinician_can_start(monkeypatch, token):
    r = Recal(monkeypatch, start="step_3")
    if token == "pr2-connected":
        _connect_pr2(r)
    before = _rtm_state(r)
    status, body = r.http("POST", START, token=token.split("-")[0], body=CONFIRM)
    assert (status, body) == (403, {"error": "not permitted"})
    assert _rtm_state(r) == before


def test_no_managing_clinician_fails_closed(monkeypatch):
    r = Recal(monkeypatch, start="step_3")
    monkeypatch.setattr(r.repos.managing_clinicians, "list_for_child",
                        lambda _c: [])
    before = _rtm_state(r)
    assert r.http("POST", START, body=CONFIRM)[0] == 403
    assert _rtm_state(r) == before


# ===========================================================================
# Startup — one action, one episode, this month's period, no minutes
# ===========================================================================


def test_starting_creates_one_episode_this_months_period_and_no_minutes(
        monkeypatch):
    r = Recal(monkeypatch, start="step_3")
    status, body = r.http("POST", START, body=CONFIRM)
    assert status == 200, body
    assert body["rtm_start"] == {"episode_created": True, "period_created": True,
                                 "cycle_month": "2026-11"}
    (episode,) = _rows(r, "pilot_rtm_episodes")
    (period,) = _rows(r, "pilot_rtm_periods")
    (att,) = _rows(r, "pilot_rtm_startup_attestations")
    assert episode["status"] == "open" and episode["child_id"] == CHILD
    assert episode["clinical_goal_refs"] == [
        {"key": "clinical", "value": r.goal.ref.goal_id}]
    assert (period["cycle_month"], period["timezone_of_record"],
            period["status"]) == ("2026-11", "America/New_York", "active")
    assert period["focus_plan_id"] == r.plan.focus_plan_id
    assert (att["start_local_date"], att["timezone_of_record"]) == (
        W1, "America/New_York")
    assert att["clinically_appropriate"] and att["caregiver_consent_documented"] \
        and att["no_billing_guarantee_acknowledged"]
    # Setup is NOT treatment-management time, and drafts nothing.
    assert _rows(r, "pilot_time_entries") == []
    assert _rows(r, "pilot_clinician_work_suggestions") == []
    assert _rows(r, "pilot_rtm_technologies") == [], "startup declares no technology"
    s = body["startup"]
    assert s["state"] == "active" and s["current_period_id"] == period["period_id"]
    assert s["attestation"]["start_local_date"] == W1
    assert s["technology_status"] == "not_declared"
    status, view = r.http("GET", VIEW)
    assert view["episodes"][0]["work"][period["period_id"]][
        "documented_minutes"] == 0


def test_one_startup_audit_with_no_date_of_service_or_text(monkeypatch):
    r = Recal(monkeypatch, start="step_3")
    r.http("POST", START, body=CONFIRM)
    r.http("POST", START, body=CONFIRM)                     # identical retry
    (event,) = _events(r, "rtm_monitoring_started")
    meta = event["metadata"]
    assert set(meta) - {"environment"} == {
        "episode_id", "period_id", "cycle_month", "startup_attestation_id",
        "rule_version"}
    assert meta["cycle_month"] == "2026-11"
    assert W1 not in json.dumps(meta), "the start DATE never enters audit"
    assert _events(r, "rtm_episode_opened") == []
    assert _events(r, "rtm_period_opened") == []


@pytest.mark.parametrize("missing", [
    "clinically_appropriate", "caregiver_consent_documented",
    "no_billing_guarantee_acknowledged"])
@pytest.mark.parametrize("how", ["absent", "false", "text"])
def test_every_confirmation_is_explicit(monkeypatch, missing, how):
    r = Recal(monkeypatch, start="step_3")
    body = dict(CONFIRM)
    if how == "absent":
        body.pop(missing)
    else:
        body[missing] = False if how == "false" else "yes"
    before = _rtm_state(r)
    assert r.http("POST", START, body=body) == (403, {"error": "not permitted"})
    assert _rtm_state(r) == before, "no partial episode/period/attestation"


def test_a_backdate_or_timezone_field_is_refused(monkeypatch):
    r = Recal(monkeypatch, start="step_3")
    for extra in ({"start_local_date": "2026-11-01"},
                  {"timezone_of_record": "UTC"}, {"cycle_month": "2026-10"}):
        assert r.http("POST", START, body={**CONFIRM, **extra})[0] == 403, extra
    assert _rows(r, "pilot_rtm_episodes") == []


# ===========================================================================
# Idempotency
# ===========================================================================


def test_an_identical_retry_returns_the_existing_state(monkeypatch):
    r = Recal(monkeypatch, start="step_3")
    first = r.http("POST", START, body=CONFIRM)[1]
    state = _rtm_state(r)
    status, again = r.http("POST", START, body=CONFIRM)
    assert status == 200
    assert again["rtm_start"] == {"episode_created": False,
                                  "period_created": False,
                                  "cycle_month": "2026-11"}
    assert again["startup"] == first["startup"]
    assert _rtm_state(r) == state
    # Once active, no confirmations are needed to read back the state.
    assert r.http("POST", START, body={})[0] == 200
    assert _rtm_state(r) == state


def test_a_lost_race_converges_on_the_winner(monkeypatch):
    """Two starts both see "not started"; the loser's create collides on the
    DERIVED episode id and returns the winner's state — never a second one."""
    from pilot_backend.rtm import startup as startup_module

    r = Recal(monkeypatch, start="step_3")
    real = startup_module.RTMStartupService.readiness
    stale = {}

    def readiness(self, principal, child_id):
        ready = real(self, principal, child_id)
        if "first" not in stale:
            stale["first"] = ready
        return ready

    monkeypatch.setattr(startup_module.RTMStartupService, "readiness", readiness)
    r.http("POST", START, body=CONFIRM)
    # Replay the stale "not started" readiness for one more start.
    calls = iter([stale["first"]])
    monkeypatch.setattr(startup_module.RTMStartupService, "readiness",
                        lambda self, p, c: next(calls, None) or real(self, p, c))
    status, body = r.http("POST", START, body=CONFIRM)
    assert status == 200 and body["rtm_start"]["episode_created"] is False
    assert _rtm_state(r)["pilot_rtm_episodes"] == 1
    assert _rtm_state(r)["pilot_rtm_periods"] == 1
    assert len(_events(r, "rtm_monitoring_started")) == 1


# ===========================================================================
# Prerequisites — fail closed, readable reasons on the read model
# ===========================================================================


def test_no_active_plan_blocks_with_a_reason(monkeypatch):
    r = Recal(monkeypatch, start="step_3", release=False)    # plan still a draft
    _s, s = _startup(r)
    assert s["state"] == "not_started" and s["blockers"] == ["no_active_plan"]
    assert r.http("POST", START, body=CONFIRM)[0] == 403
    assert _rows(r, "pilot_rtm_episodes") == []


def test_an_episode_of_a_previous_clinician_blocks(monkeypatch):
    r = Recal(monkeypatch, start="step_3")
    r.repos.rtm_episodes.create(RTMEpisode.open(
        CHILD, "prov_previous", "prac_x",
        (GoalRef(GoalKind.CLINICAL, r.goal.ref.goal_id),),
        actor_id="prov_previous"))
    _s, s = _startup(r)
    assert "episode_owned_by_previous_clinician" in s["blockers"]
    before = _rtm_state(r)
    assert r.http("POST", START, body=CONFIRM)[0] == 403
    assert _rtm_state(r) == before


def test_disagreeing_plan_timezones_block(monkeypatch):
    r = Recal(monkeypatch, start="step_3")
    from pilot_backend.domain.monthly_plan import MonthlyPlanState

    # A CLOSED legacy plan of the child in another zone (data the activation
    # gate would never write today).
    legacy = dataclasses.replace(
        r.repos.focus_plans.get_by_id(r.plan.focus_plan_id),
        focus_plan_id="mfpl_" + "0" * 32, timezone_of_record="America/Chicago",
        state=MonthlyPlanState.CLOSED)
    real = r.repos.focus_plans.list_for_child
    monkeypatch.setattr(r.repos.focus_plans, "list_for_child",
                        lambda c: list(real(c)) + [legacy])
    _s, s = _startup(r)
    assert s["blockers"] == ["timezone_inconsistent"]
    assert r.http("POST", START, body=CONFIRM)[0] == 403
    assert _rows(r, "pilot_rtm_episodes") == []


# ===========================================================================
# The first month counts from the start date; later months are whole months
# ===========================================================================


def _report(r, day, title=None):
    title = title or sorted(r.refs(r.week_one))[0]
    return r.observe(r.week_one, title, day)


def test_a_mid_month_start_counts_only_from_the_start_date(monkeypatch):
    r = Recal(monkeypatch, start="step_3")
    _report(r, W1)                        # 11-17: before RTM starts
    _report(r, "2026-11-18")              # 11-18: before RTM starts
    r.clock.set("2026-11-19")
    r.http("POST", START, body=CONFIRM)   # RTM starts 11-19
    _report(r, "2026-11-19")              # counts
    _s, view = r.http("GET", VIEW)
    (pid,) = view["episodes"][0]["work"]
    monitoring = view["episodes"][0]["work"][pid]["monitoring"]
    assert monitoring["observation_events"] == 1
    assert monitoring["monitoring_days"] == 1
    rtm = RTMService(repos=r.repos, recorder=r.world.recorder, now=r.clock)
    gathered = rtm._gather(rtm._load_period(pid))
    assert all(local >= "2026-11-19" for local in
               _scheduled_dates(r, gathered["scheduled_instances"]))
    # No RTM work may be dated before the start either.
    work = ClinicianWorkService(repos=r.repos, rtm=rtm, now=r.clock)
    with pytest.raises(ClinicianWorkRefused):
        work.log_work(r.provider, CHILD, minutes=5,
                      categories=["rtm_documentation"], local_date="2026-11-18",
                      **ATTEST)
    work.log_work(r.provider, CHILD, minutes=5,
                  categories=["rtm_documentation"], **ATTEST)


def _scheduled_dates(r, instances):
    doc = json.loads(_rows(r, "pilot_weekly_plan_snapshots")[0][
        "resolved_plan_document"])
    by_ref = {a["activity_instance_ref"]: a["local_date"] for a in doc["activities"]}
    return [by_ref[ref] for _cycle, ref in instances]


def test_month_rollover_needs_the_clinician_and_never_new_consent(monkeypatch):
    r = Recal(monkeypatch, start="step_3")
    r.http("POST", START, body=CONFIRM)
    (episode_id,) = [d["episode_id"] for d in _rows(r, "pilot_rtm_episodes")]
    r.clock.set("2026-12-01")
    _s, s = _startup(r)
    assert (s["state"], s["current_month"], s["current_period_id"]) == (
        "month_not_open", "2026-12", None)
    assert s["attestation"] is not None, "the episode's consent still stands"
    # Nothing opens December by itself: clinician work refuses until she does.
    rtm = RTMService(repos=r.repos, recorder=r.world.recorder, now=r.clock)
    work = ClinicianWorkService(repos=r.repos, rtm=rtm, now=r.clock)
    with pytest.raises(ClinicianWorkRefused):
        work.log_work(r.provider, CHILD, minutes=5,
                      categories=["rtm_documentation"], **ATTEST)
    status, body = r.http("POST", START, body={})       # no re-attestation
    assert status == 200 and body["rtm_start"] == {
        "episode_created": False, "period_created": True, "cycle_month": "2026-12"}
    months = sorted(d["cycle_month"] for d in _rows(r, "pilot_rtm_periods"))
    assert months == ["2026-11", "2026-12"], "one episode, two monthly periods"
    assert {d["episode_id"] for d in _rows(r, "pilot_rtm_periods")} == {episode_id}
    assert len(_rows(r, "pilot_rtm_startup_attestations")) == 1
    assert len(_events(r, "rtm_period_opened")) == 1
    assert len(_events(r, "rtm_monitoring_started")) == 1
    assert r.http("POST", START, body={})[1]["rtm_start"]["period_created"] is False
    work.log_work(r.provider, CHILD, minutes=5,
                  categories=["rtm_documentation"], **ATTEST)


def test_rtm_continues_across_a_clinical_renewal(monkeypatch):
    from .test_renewal_s1 import RENEWAL, SUCC_MONTH, _draft, _renew, \
        _through_final_week

    r = _through_final_week(monkeypatch)
    status, _b = r.http("POST", START, body=CONFIRM)       # mid final week, Dec
    assert status == 200
    r.observe(r.w4, sorted(r.refs(r.w4))[0], "2026-12-09")
    before = {c: _rows(r, c) for c in ("pilot_rtm_episodes", "pilot_rtm_periods",
                                       "pilot_rtm_startup_attestations")}
    succ = _draft(r)
    _renew(r, succ, "step_3")
    r.service.release_week_one(r.provider, CHILD, family_declared_capacity=3,
                               cycle_month=SUCC_MONTH, local_date=RENEWAL)
    after = {c: _rows(r, c) for c in before}
    assert after == before, "renewal never resets the RTM episode or period"
    _s, s = _startup(r)
    assert s["state"] == "active" and s["plan"]["focus_plan_id"] == succ.focus_plan_id
    r.clock.set("2026-12-20")
    (period,) = _rows(r, "pilot_rtm_periods")
    rtm = RTMService(repos=r.repos, recorder=r.world.recorder, now=r.clock)
    summary = rtm.generate_evidence_summary(r.provider, period["period_id"])
    assert set(summary.contributing_focus_plan_ids) == {
        r.plan.focus_plan_id, succ.focus_plan_id}, "one month, two plans"


# ===========================================================================
# Privacy
# ===========================================================================


def test_caregivers_never_see_startup_state(monkeypatch):
    r = Recal(monkeypatch, start="step_3")
    r.http("POST", START, body=CONFIRM)
    for path in (f"/pilot/children/{CHILD}/this-week",
                 f"/pilot/children/{CHILD}/goals",
                 f"/pilot/children/{CHILD}/monthly-plan",
                 f"/pilot/children/{CHILD}/current-cycle",
                 "/pilot/me", "/pilot/me/children"):
        status, body = r.http("GET", path, token="cg")
        text = json.dumps(body)
        assert status == 200 and not [t for t in STARTUP_LEAKS if t in text], path
    assert r.http("GET", VIEW, token="cg")[0] == 403
    assert r.http("POST", START, token="cg", body={})[0] == 403


def test_the_start_route_exists_only_for_post(monkeypatch):
    r = Recal(monkeypatch, start="step_3")
    assert r.http("GET", START)[0] == 405


def test_the_existing_time_route_also_refuses_dates_before_the_start(monkeypatch):
    r = Recal(monkeypatch, start="step_3")
    r.clock.set("2026-11-19")
    r.http("POST", START, body=CONFIRM)
    (period,) = _rows(r, "pilot_rtm_periods")
    path = f"/pilot/rtm-periods/{period['period_id']}/time-entries"
    entry = {"minutes": 5, "activity_description": "Fictional review"}
    assert r.http("POST", path, body={**entry, "local_date": "2026-11-18"})[0] \
        == 403, "the day before RTM started"
    assert r.http("POST", path, body={**entry, "local_date": "2026-11-19"})[0] \
        == 200
    assert len(_rows(r, "pilot_time_entries")) == 1
