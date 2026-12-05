"""RTM privacy fix, practice-date rule, and RTM clinician work (Slice 1).

Over the SAME `Recal` world as the P0-B2a / exception / renewal suites (real
reviewed bank and ladder, real release and observation paths). A NEW
fictional child per test. Plan activated Tue 2026-11-17 (America/New_York).
"""

from __future__ import annotations

import json
from datetime import datetime, timezone

import pytest

from pilot_backend.domain.clinician_work import (
    MIN_ACTIVE_SECONDS,
    WorkCategory,
)
from pilot_backend.domain.goals import GoalKind, GoalRef
from pilot_backend.domain.observation import AttemptOutcome, Difficulty
from pilot_backend.rtm.clinician_work import (
    ClinicianWorkRefused,
    ClinicianWorkService,
)
from pilot_backend.rtm.service import RTMService
from pilot_backend.weekly.errors import PracticeDateRejected

from .test_p0b2a_developmental_recalibration import (
    CHILD,
    NOT_READY,
    TOO_EASY,
    W1,
    W2,
    W3,
    Recal,
)

DAY2 = "2026-11-18"
OUTCOME = "Fictional: home practice reviewed; continue current plan."
ATTEST = dict(clinical_outcome=OUTCOME, included_in_other_billed_service=False,
              attested=True)


def _rtm(r, month="2026-11"):
    rtm = RTMService(repos=r.repos, recorder=r.world.recorder, now=r.clock)
    if not getattr(r, "episode", None):
        r.episode = rtm.open_episode(r.provider, CHILD,
                                     [GoalRef(GoalKind.CLINICAL, r.goal.ref.goal_id)])
    r.period = rtm.open_period(r.provider, r.episode.episode_id,
                               r.plan.focus_plan_id, cycle_month=month)
    r.rtm = rtm
    r.work = ClinicianWorkService(repos=r.repos, rtm=rtm, now=r.clock)
    return r


def _world(monkeypatch, **kw):
    r = Recal(monkeypatch, start="step_3", **kw)
    return _rtm(r)


def _rows(r, collection):
    return [d for _i, d in r.repos.store.list_all(collection)]


def _minutes(r):
    return r.rtm.documented_minutes_for(r.provider, r.period.period_id)


def _view(r, token="pr"):
    status, body = r.http("GET", f"/pilot/children/{CHILD}/rtm", token=token)
    if status != 200:
        return status, None
    (episode,) = body["episodes"]
    return status, episode["work"][r.period.period_id]


def _report(r, outcome, title, day, **kw):
    """Report WITHOUT moving the clock (`Recal.observe` sets today = day)."""
    r._fb += 1
    fid = f"fb_rtmw_{r._fb:03d}"
    r.weekly.record_observation(
        r.caregiver, outcome.cycle_id,
        r.weekly.resolve_parent_activity_ref(
            r.caregiver, outcome.cycle_id, r.refs(outcome)[title]),
        local_date=day, attempt_outcome=kw.pop("outcome_kind", AttemptOutcome.DID_IT),
        source_feedback_id=fid, **kw)
    return fid


def _observe_some(r):
    title = sorted(r.refs(r.week_one))[0]
    r.observe(r.week_one, title, W1)
    return title


# ===========================================================================
# PART 1 — the child RTM view is managing-clinician only
# ===========================================================================


RTM_BANNED = ("rper_", "rtep_", "tent_", "cwsg_", "cwat_", "cwdp_", "rsyn_",
              "documented_minutes", "clinical_outcome", "managing_provider_id",
              "time_entry", "suggestion", "reviewed_caregiver_monitoring",
              "potential_codes")


def test_rtm_view_is_managing_clinician_only(monkeypatch):
    r = _world(monkeypatch)
    _observe_some(r)
    r.work.log_work(r.provider, CHILD, minutes=7,
                    categories=["reviewed_adherence"], **ATTEST)
    status, body = r.http("GET", f"/pilot/children/{CHILD}/rtm")
    assert status == 200 and body["episodes"][0]["documented_minutes"]
    assert r.http("GET", f"/pilot/children/{CHILD}/rtm", token="cg")[0] == 403
    assert r.http("GET", f"/pilot/children/{CHILD}/rtm", token="pr2")[0] == 403


def test_no_caregiver_read_carries_clinician_rtm_data(monkeypatch):
    r = _world(monkeypatch)
    title = _observe_some(r)
    r.work.log_work(r.provider, CHILD, minutes=7,
                    categories=["reviewed_adherence"], **ATTEST)
    r.work.detect(r.provider, CHILD, "active_review", active_seconds=200,
                  reviewed_areas=["adherence"])
    for path in (f"/pilot/children/{CHILD}/this-week",
                 f"/pilot/children/{CHILD}/goals",
                 f"/pilot/children/{CHILD}/monthly-plan",
                 f"/pilot/children/{CHILD}/bridge-baseline",
                 "/pilot/me", "/pilot/me/children"):
        status, body = r.http("GET", path, token="cg")
        assert status == 200, path
        text = json.dumps(body)
        for banned in RTM_BANNED:
            assert banned not in text, (path, banned)
    for method, path in (("GET", f"/pilot/children/{CHILD}/rtm"),
                         ("POST", f"/pilot/children/{CHILD}/rtm-work"),
                         ("POST", f"/pilot/children/{CHILD}/rtm-work-detections"),
                         ("POST", f"/pilot/children/{CHILD}/rtm-caregiver-interactions")):
        assert r.http(method, path, token="cg",
                      body={} if method == "POST" else None)[0] == 403, path
    del title


# ===========================================================================
# PART 2 — practice date: week start <= date <= today (plan timezone)
# ===========================================================================


def test_today_and_earlier_practice_days_are_accepted(monkeypatch):
    r = Recal(monkeypatch, start="step_3")
    title = sorted(r.refs(r.week_one))[0]
    r.clock.set(DAY2)
    r.observe(r.week_one, title, DAY2)           # today
    r.observe(r.week_one, title, W1)             # an earlier valid day
    assert len(_rows(r, "pilot_observation_events")) == 2


@pytest.mark.parametrize("day", ["2026-11-19", "2026-11-21"],
                         ids=["tomorrow", "later-same-week"])
def test_a_future_practice_day_is_rejected_with_no_evidence(monkeypatch, day):
    r = Recal(monkeypatch, start="step_3")
    title = sorted(r.refs(r.week_one))[0]
    r.clock.set(DAY2)
    audit_before = len(_rows(r, "pilot_audit_events"))
    with pytest.raises(PracticeDateRejected):
        r.weekly.record_observation(
            r.caregiver, r.week_one.cycle_id,
            r.weekly.resolve_parent_activity_ref(
                r.caregiver, r.week_one.cycle_id, r.refs(r.week_one)[title]),
            local_date=day, attempt_outcome=AttemptOutcome.DID_IT,
            source_feedback_id="fb_future")
    assert _rows(r, "pilot_observation_events") == []
    assert len(_rows(r, "pilot_audit_events")) == audit_before
    # Over HTTP: an EXPLICIT validation error, not the constant 403.
    status, body = r.http("POST", f"/pilot/cycles/{r.week_one.cycle_id}/observations",
                          token="cg", body={"activity_ref": r.refs(r.week_one)[title],
                                            "local_date": day,
                                            "attempt_outcome": "did_it",
                                            "source_feedback_id": "fb_future_http"})
    assert (status, body) == (422, {"error": "invalid practice date"})
    assert _rows(r, "pilot_observation_events") == []


def test_dates_outside_the_released_week_are_rejected(monkeypatch):
    r = Recal(monkeypatch, start="step_3")
    title = sorted(r.refs(r.week_one))[0]
    r.clock.set("2026-11-23")
    for day in ("2026-11-16", "2026-11-23"):          # before / after the week
        with pytest.raises(PracticeDateRejected):
            _report(r, r.week_one, title, day)


def test_the_practice_day_turns_at_midnight_in_the_plan_zone(monkeypatch):
    r = Recal(monkeypatch, start="step_3")
    title = sorted(r.refs(r.week_one))[0]
    # 03:30 UTC on Nov 19 is still 22:30 on Nov 18 in New York.
    r.clock.value = datetime(2026, 11, 19, 3, 30, tzinfo=timezone.utc)
    _report(r, r.week_one, title, DAY2)
    with pytest.raises(PracticeDateRejected):
        _report(r, r.week_one, title, "2026-11-19")
    # 05:30 UTC is 00:30 on Nov 19 in New York: now Nov 19 is today.
    r.clock.value = datetime(2026, 11, 19, 5, 30, tzinfo=timezone.utc)
    _report(r, r.week_one, title, "2026-11-19")


def test_a_correction_obeys_the_same_rule(monkeypatch):
    r = Recal(monkeypatch, start="step_3")
    title = sorted(r.refs(r.week_one))[0]
    first = r.observe(r.week_one, title, W1, **TOO_EASY)
    with pytest.raises(PracticeDateRejected):
        _report(r, r.week_one, title, "2026-11-20",
                difficulty=Difficulty.JUST_RIGHT,
                supersedes_source_feedback_id=first)
    assert len(_rows(r, "pilot_observation_events")) == 1


def test_future_evidence_can_never_move_the_step(monkeypatch):
    r = Recal(monkeypatch, start="step_3")
    title = sorted(r.refs(r.week_one))[0]
    r.observe(r.week_one, title, W1, **TOO_EASY)          # today, accepted
    with pytest.raises(PracticeDateRejected):
        _report(r, r.week_one, title, DAY2, **TOO_EASY)   # tomorrow, refused
    w2 = r.release(W2)
    assert r.movement(w2).reason.value == "no_trigger", "one current rating"


# ===========================================================================
# PART 5/6 — detection drafts work; passive and machine activity never do
# ===========================================================================


def test_an_active_monitoring_review_drafts_a_suggestion(monkeypatch):
    r = _world(monkeypatch)
    _observe_some(r)
    s = r.work.detect(r.provider, CHILD, "active_review", active_seconds=194,
                      reviewed_areas=["caregiver_monitoring", "adherence",
                                      "therapy_response"])
    assert s.suggested_minutes == 3 and s.detected_active_seconds == 194
    assert {c.value for c in s.suggested_categories} == {
        "reviewed_caregiver_monitoring", "reviewed_adherence",
        "reviewed_therapy_response"}
    assert _minutes(r) == 0, "a draft never documents minutes"
    assert _rows(r, "pilot_time_entries") == []
    (event,) = [e for e in _rows(r, "pilot_audit_events")
                if e["action"] == "clinician_work_suggested"]
    assert event["metadata"]["work_trigger"] == "active_review"


@pytest.mark.parametrize("seconds,areas,observe", [
    (MIN_ACTIVE_SECONDS - 1, ["adherence"], True),     # incidental page load
    (600, [], True),                                   # nothing actively reviewed
    (600, ["adherence"], False),                       # no monitoring data yet
    (None, ["adherence"], True),                       # no session at all
], ids=["incidental", "no-areas", "no-data", "no-session"])
def test_passive_or_empty_sessions_create_nothing(monkeypatch, seconds, areas,
                                                  observe):
    r = _world(monkeypatch)
    if observe:
        _observe_some(r)
    assert r.work.detect(r.provider, CHILD, "active_review",
                         active_seconds=seconds, reviewed_areas=areas) is None
    assert _rows(r, "pilot_clinician_work_suggestions") == []


def test_a_long_session_never_inflates_the_suggestion(monkeypatch):
    r = _world(monkeypatch)
    _observe_some(r)
    s = r.work.detect(r.provider, CHILD, "active_review", active_seconds=7200,
                      reviewed_areas=["adherence"])
    assert s.detected_active_seconds == 7200, "raw provenance kept"
    assert s.suggested_minutes == 60, "the suggestion is capped"


def test_machine_adaptation_alone_creates_no_clinician_work(monkeypatch):
    r = _world(monkeypatch)
    title = sorted(r.refs(r.week_one))[0]
    r.twice(r.week_one, title=title, **TOO_EASY)
    w2 = r.release(W2)                                    # P0-B2a moves the step
    assert r.movement(w2).moved
    r.twice(w2, days=(W2, "2026-11-25"), **NOT_READY)
    r.release(W3)                                         # a review item appears
    for coll in ("pilot_clinician_work_suggestions", "pilot_time_entries",
                 "pilot_clinician_work_attestations"):
        assert _rows(r, coll) == [], coll


# ===========================================================================
# PART 7/10 — confirm with HER values; provenance kept; discard
# ===========================================================================


def test_confirming_uses_attested_values_and_keeps_detected_provenance(
        monkeypatch):
    r = _world(monkeypatch)
    _observe_some(r)
    s = r.work.detect(r.provider, CHILD, "active_review", active_seconds=194,
                      reviewed_areas=["caregiver_monitoring", "adherence"])
    before = _rows(r, "pilot_clinician_work_suggestions")
    entry, att = r.work.confirm(
        r.provider, s.suggestion_id, minutes=4,
        categories=["reviewed_caregiver_monitoring", "clinical_decision_making"],
        clinical_outcome="Fictional: edited by the clinician.",
        included_in_other_billed_service=True, attested=True)
    assert entry.minutes == 4 and _minutes(r) == 4
    assert {c.value for c in att.categories} == {
        "reviewed_caregiver_monitoring", "clinical_decision_making"}
    assert att.clinical_outcome == "Fictional: edited by the clinician."
    assert att.included_in_other_billed_service is True
    assert att.source.value == "genex_suggested" and att.suggestion_id == s.suggestion_id
    assert _rows(r, "pilot_clinician_work_suggestions") == before, \
        "the detected 3m14s / 3 min suggestion is never overwritten"
    _s, view = _view(r)
    assert view["pending_suggestions"] == [] and view["documented_minutes"] == 4
    (row,) = view["entries"]
    assert (row["minutes"], row["detected"]) == (4, {
        "trigger": "active_review", "active_seconds": 194,
        "suggested_minutes": 3}), "detected and attested values side by side"
    with pytest.raises(ClinicianWorkRefused):           # decided once
        r.work.confirm(r.provider, s.suggestion_id, minutes=4,
                       categories=["reviewed_adherence"], **ATTEST)
    assert len(_rows(r, "pilot_time_entries")) == 1, "a refused retry writes nothing"
    assert _minutes(r) == 4
    with pytest.raises(ClinicianWorkRefused):
        r.work.discard(r.provider, s.suggestion_id)


def test_discarding_documents_nothing(monkeypatch):
    r = _world(monkeypatch)
    _observe_some(r)
    s = r.work.detect(r.provider, CHILD, "active_review", active_seconds=300,
                      reviewed_areas=["adherence"])
    r.work.discard(r.provider, s.suggestion_id)
    r.work.discard(r.provider, s.suggestion_id)          # harmless replay
    assert _minutes(r) == 0 and _rows(r, "pilot_time_entries") == []
    assert len(_rows(r, "pilot_clinician_work_dispositions")) == 1
    _s, view = _view(r)
    assert view["pending_suggestions"] == []


@pytest.mark.parametrize("bad", [
    dict(attested=False), dict(categories=[]), dict(categories=["billing"]),
    dict(minutes=0), dict(minutes=True), dict(clinical_outcome="  "),
    dict(included_in_other_billed_service=None),
], ids=["unattested", "no-category", "bad-category", "zero", "bool",
        "no-outcome", "billed-unknown"])
def test_attestation_is_explicit_and_complete(monkeypatch, bad):
    r = _world(monkeypatch)
    args = dict(minutes=5, categories=["reviewed_adherence"], **ATTEST)
    args.update(bad)
    with pytest.raises(Exception):
        r.work.log_work(r.provider, CHILD, **args)
    assert _rows(r, "pilot_time_entries") == []


# ===========================================================================
# PART 8 — manual work; PART 9 — caregiver interaction
# ===========================================================================


def test_manual_work_with_several_categories(monkeypatch):
    r = _world(monkeypatch)
    entry, att = r.work.log_work(
        r.provider, CHILD, minutes=6,
        categories=["provided_caregiver_guidance", "rtm_documentation"],
        **ATTEST)
    assert att.source.value == "manual" and len(att.categories) == 2
    assert entry.local_date == W1 and _minutes(r) == 6
    with pytest.raises(ClinicianWorkRefused):
        r.work.log_work(r.provider, CHILD, minutes=6,
                        categories=["rtm_documentation"],
                        local_date="2026-11-18", **ATTEST)   # tomorrow


def test_a_logged_caregiver_interaction_counts_and_shows(monkeypatch):
    r = _world(monkeypatch)
    r.clock.set(DAY2)
    entry, att = r.work.log_interaction(
        r.provider, CHILD, modality="phone", minutes=5, local_date=W1,
        local_time="16:30", **ATTEST)
    assert att.source.value == "caregiver_interaction"
    assert WorkCategory.CAREGIVER_INTERACTION in att.categories
    (interaction,) = _rows(r, "pilot_synchronous_interactions")
    assert (interaction["modality"], interaction["local_date"],
            interaction["duration_minutes"]) == ("phone", W1, 5)
    assert _minutes(r) == 5
    _s, view = _view(r)
    (row,) = view["entries"]
    assert row["interaction"] == {"type": "phone", "local_date": W1, "minutes": 5}
    assert view["real_time_interaction_present"] is True
    with pytest.raises(ClinicianWorkRefused):        # never in the future
        r.work.log_interaction(r.provider, CHILD, modality="video", minutes=5,
                               local_date="2026-11-19", local_time="09:00",
                               **ATTEST)


def test_no_interaction_is_ever_inferred(monkeypatch):
    r = _world(monkeypatch)
    _observe_some(r)
    r.work.detect(r.provider, CHILD, "active_review", active_seconds=900,
                  reviewed_areas=["caregiver_monitoring"])
    assert _rows(r, "pilot_synchronous_interactions") == []


# ===========================================================================
# Clinical decisions — explicit actions only
# ===========================================================================


def test_a_review_resolution_can_suggest_clinical_decision_making(monkeypatch):
    r = _world(monkeypatch)
    r.twice(r.week_one, **NOT_READY)
    w2 = r.release(W2)
    item = r.movement(w2)
    with pytest.raises(ClinicianWorkRefused):        # not resolved yet
        r.work.detect(r.provider, CHILD, "review_resolution", ref=item.movement_id)
    r.recal.resolve_review(r.provider, item.movement_id, "keep_current_step")
    s = r.work.detect(r.provider, CHILD, "review_resolution", ref=item.movement_id)
    again = r.work.detect(r.provider, CHILD, "review_resolution",
                          ref=item.movement_id)
    assert again.suggestion_id == s.suggestion_id, "one suggestion per decision"
    assert WorkCategory.CLINICAL_DECISION_MAKING in s.suggested_categories
    assert s.suggested_minutes is None, "no timed session: Hannah enters minutes"
    # Simply reviewing a screen never suggests a decision.
    plain = r.work.detect(r.provider, CHILD, "active_review", active_seconds=300,
                          reviewed_areas=["caregiver_monitoring", "adherence",
                                          "therapy_response"])
    assert WorkCategory.CLINICAL_DECISION_MAKING not in plain.suggested_categories


def test_renewal_suggests_a_decision_and_first_plan_setup_does_not(monkeypatch):
    from .test_renewal_s1 import (FINAL_DAYS, RENEWAL, _draft, _through_final_week)

    def final(r):
        r.twice(r.w4, days=FINAL_DAYS, title=sorted(r.refs(r.w4))[0], **TOO_EASY)
    r = _through_final_week(monkeypatch, final=final)
    _rtm(r)
    with pytest.raises(ClinicianWorkRefused):        # the FIRST plan
        r.work.detect(r.provider, CHILD, "renewal_decision",
                      ref=r.plan.focus_plan_id)
    succ = _draft(r)
    r.clock.set(RENEWAL)
    r.recal.record_closing_evaluation(r.provider, r.plan.focus_plan_id)
    r.recal.place(r.provider, succ.focus_plan_id, "step_4")   # a step change
    r.plans.activate_plan(r.provider, succ.focus_plan_id)
    r.rtm.open_period(r.provider, r.episode.episode_id, succ.focus_plan_id,
                      cycle_month="2026-12")
    s = r.work.detect(r.provider, CHILD, "renewal_decision",
                      ref=succ.focus_plan_id)
    cats = {c.value for c in s.suggested_categories}
    assert {"clinical_decision_making", "reviewed_caregiver_monitoring",
            "reviewed_therapy_response", "reviewed_adherence",
            "modified_home_program"} <= cats


def test_an_unchanged_renewal_is_not_a_modified_home_program(monkeypatch):
    from .test_renewal_s1 import RENEWAL, _draft, _through_final_week
    r = _through_final_week(monkeypatch)                 # no final feedback
    _rtm(r)
    succ = _draft(r)
    r.clock.set(RENEWAL)
    r.recal.record_closing_evaluation(r.provider, r.plan.focus_plan_id)
    r.recal.place(r.provider, succ.focus_plan_id, "step_3")   # same step
    r.plans.activate_plan(r.provider, succ.focus_plan_id)
    r.rtm.open_period(r.provider, r.episode.episode_id, succ.focus_plan_id,
                      cycle_month="2026-12")
    s = r.work.detect(r.provider, CHILD, "renewal_decision",
                      ref=succ.focus_plan_id)
    assert WorkCategory.MODIFIED_HOME_PROGRAM not in s.suggested_categories


# ===========================================================================
# PART 11 — corrections; PART 15 — the monthly view
# ===========================================================================


def test_a_correction_keeps_history_and_totals_use_the_current_value(
        monkeypatch):
    r = _world(monkeypatch)
    entry, att = r.work.log_work(r.provider, CHILD, minutes=10,
                                 categories=["reviewed_adherence"], **ATTEST)
    fixed, fixed_att = r.work.correct(
        r.provider, entry.time_entry_id, minutes=4,
        categories=["reviewed_adherence", "rtm_documentation"],
        clinical_outcome="Fictional: corrected duration.",
        included_in_other_billed_service=False, attested=True,
        reason="entered the wrong duration")
    assert _minutes(r) == 4
    original = r.repos.time_entries.get_by_id(entry.time_entry_id)
    assert original.minutes == 10 and not original.is_current
    assert fixed.supersedes_time_entry_id == entry.time_entry_id
    assert r.repos.clinician_work_attestations.find_for_time_entry(
        entry.time_entry_id) == att, "the original attestation is kept"
    _s, view = _view(r)
    by_id = {e["time_entry_id"]: e for e in view["entries"]}
    assert by_id[entry.time_entry_id]["current"] is False
    assert by_id[fixed.time_entry_id]["current"] is True
    assert by_id[fixed.time_entry_id]["correction_reason"] == \
        "entered the wrong duration"
    assert view["documented_minutes"] == 4


def test_the_monthly_view_totals_attested_current_work(monkeypatch):
    r = _world(monkeypatch)
    _observe_some(r)
    s = r.work.detect(r.provider, CHILD, "active_review", active_seconds=180,
                      reviewed_areas=["caregiver_monitoring", "adherence"])
    r.work.confirm(r.provider, s.suggestion_id, minutes=3,
                   categories=["reviewed_caregiver_monitoring",
                               "reviewed_adherence"], **ATTEST)
    r.clock.set(DAY2)
    r.work.log_interaction(r.provider, CHILD, modality="phone", minutes=5,
                           local_date=DAY2, local_time="08:00", **ATTEST)
    pending = r.work.detect(r.provider, CHILD, "active_review",
                            active_seconds=240, reviewed_areas=["adherence"])
    _s, view = _view(r)
    assert view["documented_minutes"] == 8, "drafts never count"
    assert [e["minutes"] for e in view["entries"]] == [3, 5]
    assert [p["suggestion_id"] for p in view["pending_suggestions"]] == [
        pending.suggestion_id]
    assert view["monitoring"]["observation_events"] == 1
    assert view["monitoring"]["scheduled_opportunities"] >= 1
    assert isinstance(view["potential_codes"], list)


def test_a_later_time_today_is_still_the_future(monkeypatch):
    r = _world(monkeypatch)                    # 15:00 UTC = 10:00 in New York
    with pytest.raises(ClinicianWorkRefused):
        r.work.log_interaction(r.provider, CHILD, modality="phone", minutes=5,
                               local_date=W1, local_time="16:30", **ATTEST)
    r.work.log_interaction(r.provider, CHILD, modality="phone", minutes=5,
                           local_date=W1, local_time="09:30", **ATTEST)
    assert _minutes(r) == 5


def test_the_attestation_record_itself_refuses_an_unattested_entry():
    from pilot_backend.domain.clinician_work import (
        ClinicianWorkAttestation, ClinicianWorkError, WorkSource, attestation_id)
    with pytest.raises(ClinicianWorkError):
        ClinicianWorkAttestation(
            attestation_id=attestation_id("tent_x"), time_entry_id="tent_x",
            period_id="rper_x", child_id=CHILD, provider_id="prov_x",
            source=WorkSource.MANUAL, categories=("rtm_documentation",),
            clinical_outcome=OUTCOME, included_in_other_billed_service=False,
            attested=False)


def test_a_decision_made_by_another_clinician_is_not_this_clinicians_work(
        monkeypatch):
    import dataclasses
    r = _world(monkeypatch)
    r.twice(r.week_one, **NOT_READY)
    item = r.movement(r.release(W2))
    r.recal.resolve_review(r.provider, item.movement_id, "keep_current_step")
    repo = r.repos.developmental_review_resolutions
    real = repo.find_for_movement(item.movement_id)
    monkeypatch.setattr(repo, "find_for_movement", lambda _m: dataclasses.replace(
        real, resolved_by_actor_id="prov_someone_else"))
    with pytest.raises(ClinicianWorkRefused):
        r.work.detect(r.provider, CHILD, "review_resolution", ref=item.movement_id)
    assert _rows(r, "pilot_clinician_work_suggestions") == []


# ===========================================================================
# Production wiring: EVERY clinician-work write over the real WSGI routes
# ===========================================================================


def test_every_clinician_work_write_works_over_http(monkeypatch):
    r = _world(monkeypatch)
    _observe_some(r)
    base = f"/pilot/children/{CHILD}"
    s, b = r.http("POST", f"{base}/rtm-work-detections", body={
        "trigger": "active_review", "active_seconds": 194,
        "reviewed_areas": ["adherence"]})
    assert s == 200, b
    sid = b["suggestion"]["suggestion_id"]
    s, b = r.http("POST", f"/pilot/rtm-work-suggestions/{sid}/confirm", body={
        "minutes": 4, "categories": ["reviewed_adherence"], **ATTEST})
    assert s == 200, b
    s, b = r.http("POST", f"{base}/rtm-work-detections", body={
        "trigger": "active_review", "active_seconds": 120,
        "reviewed_areas": ["adherence"]})
    s, b = r.http("POST", f"/pilot/rtm-work-suggestions/"
                  f"{b['suggestion']['suggestion_id']}/discard", body={})
    assert s == 200 and b["suggestion"]["status"] == "discarded", b
    s, b = r.http("POST", f"{base}/rtm-work", body={
        "minutes": 10, "categories": ["rtm_documentation"], **ATTEST})
    assert s == 200, b
    tent = b["work"]["time_entry_id"]
    s, b = r.http("POST", f"/pilot/rtm-work/{tent}/correction", body={
        "minutes": 6, "categories": ["rtm_documentation"], "reason": "fix",
        **ATTEST})
    assert s == 200 and b["work"]["supersedes_time_entry_id"] == tent, b
    s, b = r.http("POST", f"{base}/rtm-caregiver-interactions", body={
        "interaction_type": "phone", "minutes": 5, "local_date": W1,
        "local_time": "09:00", **ATTEST})
    assert s == 200, b
    assert _minutes(r) == 4 + 6 + 5


@pytest.mark.parametrize("change", [
    {"included_in_other_billed_service": None}, {"attested": None},
    {"attested": False}, {"included_in_other_billed_service": "no"},
    {"attested": "true"}, {"extra": 1},
], ids=["billed-absent", "attest-absent", "unattested", "billed-text",
        "attest-text", "extra-field"])
def test_an_incomplete_attestation_is_refused_over_http(monkeypatch, change):
    r = _world(monkeypatch)
    body = {"minutes": 4, "categories": ["rtm_documentation"], **ATTEST}
    for key, value in change.items():
        if value is None:
            body.pop(key)
        else:
            body[key] = value
    s, b = r.http("POST", f"/pilot/children/{CHILD}/rtm-work", body=body)
    assert (s, b) == (403, {"error": "not permitted"})
    assert _rows(r, "pilot_time_entries") == []
