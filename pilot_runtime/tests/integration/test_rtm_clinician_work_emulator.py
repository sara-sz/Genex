"""RTM clinician work (Slice 1) on a REAL Firestore emulator.

What only a real server can prove:
  * eight concurrent confirmations of ONE suggestion document it ONCE: one
    disposition, one time entry, one attestation, one success audit event;
  * a confirmation racing a discard: exactly one disposition wins, and a
    discard winner leaves NO time entry behind;
  * every new record (suggestion, disposition, attestation, interaction) and
    a correction round-trip through the real codecs into the monthly view;
  * a future-dated caregiver observation writes nothing.

Shared P0-B2a world (activated Wed 2026-10-07, America/New_York) with two
current Week 1 observations. A NEW fictional child per test.
"""

from __future__ import annotations

import pytest

from .test_p0b2a_emulator import _make_world, _rows
from .test_renewal_emulator import _events, _race

OUTCOME = "Fictional: home practice reviewed; continue current plan."
ATTEST = dict(clinical_outcome=OUTCOME, included_in_other_billed_service=False,
              attested=True)


@pytest.fixture()
def work(repos, unique_suffix):
    from pilot_backend.audit.recorder import AuditRecorder
    from pilot_backend.domain.goals import GoalKind, GoalRef
    from pilot_backend.rtm.clinician_work import ClinicianWorkService
    from pilot_backend.rtm.service import RTMService

    w = _make_world(repos, unique_suffix, place=True)
    goal = w.recal()._goals.list_clinical_goals(w.provider, w.child_id)[0]
    recorder = AuditRecorder(repos.audit_events, environment="test")
    w.rtm = RTMService(repos=repos, recorder=recorder, now=w.clock)
    # RTM has run since the plan started (10-07): evidence before an
    # episode's start never counts (RTM startup Slice 1).
    w.clock.set("2026-10-07")
    episode = w.rtm.open_episode(w.provider, w.child_id,
                                 [GoalRef(GoalKind.CLINICAL, goal.clinical_goal_id)])
    w.clock.set("2026-10-09")
    w.period = w.rtm.open_period(w.provider, episode.episode_id,
                                 w.plan.focus_plan_id, cycle_month="2026-10")
    w.work = lambda: ClinicianWorkService(repos=repos, rtm=w.rtm, now=w.clock)
    return w


def _suggest(w, seconds=194):
    return w.work().detect(w.provider, w.child_id, "active_review",
                           active_seconds=seconds,
                           reviewed_areas=["caregiver_monitoring", "adherence"])


def _mine(w, collection):
    return _rows(w, collection, child_id=w.child_id)


def test_eight_concurrent_confirmations_document_once(work):
    w = work
    s = _suggest(w)
    results, failures = _race(lambda: w.work().confirm(
        w.provider, s.suggestion_id, minutes=4,
        categories=["reviewed_caregiver_monitoring"], **ATTEST))
    winners = [r for r in results if r is not None]
    assert len(winners) == 1, (winners, failures)
    assert set(failures) <= {"ClinicianWorkRefused"}, failures
    assert len(_mine(w, "pilot_clinician_work_dispositions")) == 1
    assert len(_mine(w, "pilot_time_entries")) == 1
    assert len(_mine(w, "pilot_clinician_work_attestations")) == 1
    assert len(_events(w, "clinician_work_attested")) == 1
    assert w.rtm.documented_minutes_for(w.provider, w.period.period_id) == 4


def test_a_confirmation_racing_a_discard_has_one_winner(work):
    w = work
    s = _suggest(w)
    flip = iter(range(8))

    def either():
        if next(flip) % 2:
            return w.work().discard(w.provider, s.suggestion_id)
        return w.work().confirm(w.provider, s.suggestion_id, minutes=3,
                                categories=["reviewed_adherence"], **ATTEST)

    _results, failures = _race(either)
    assert set(failures) <= {"ClinicianWorkRefused"}, failures
    (decided,) = _mine(w, "pilot_clinician_work_dispositions")
    entries = _mine(w, "pilot_time_entries")
    if decided["kind"] == "confirmed":
        assert [e["time_entry_id"] for e in entries] == [decided["time_entry_id"]]
    else:
        assert entries == [], "a discard winner leaves no documented minutes"


def test_every_record_round_trips_into_the_monthly_view(work):
    w = work
    s = _suggest(w)
    entry, _ = w.work().confirm(w.provider, s.suggestion_id, minutes=4,
                                categories=["reviewed_caregiver_monitoring",
                                            "clinical_decision_making"],
                                **ATTEST)
    w.work().log_interaction(w.provider, w.child_id, modality="video",
                             minutes=6, local_date="2026-10-08",
                             local_time="17:15", **ATTEST)
    manual, _ = w.work().log_work(w.provider, w.child_id, minutes=10,
                                  categories=["provided_caregiver_guidance",
                                              "rtm_documentation"], **ATTEST)
    fixed, _ = w.work().correct(w.provider, manual.time_entry_id, minutes=7,
                                categories=["provided_caregiver_guidance"],
                                reason="entered the wrong duration", **ATTEST)
    pending = _suggest(w, seconds=90)
    view = w.work().period_view(w.period)        # decodes every sidecar
    assert view["documented_minutes"] == 4 + 6 + 7
    by_id = {e["time_entry_id"]: e for e in view["entries"]}
    assert by_id[entry.time_entry_id]["source"] == "genex_suggested"
    assert by_id[manual.time_entry_id]["current"] is False
    assert by_id[fixed.time_entry_id]["correction_reason"] == \
        "entered the wrong duration"
    (interaction,) = [e for e in view["entries"] if e["interaction"]]
    assert interaction["interaction"] == {"type": "video",
                                          "local_date": "2026-10-08",
                                          "minutes": 6}
    assert [p["suggestion_id"] for p in view["pending_suggestions"]] == [
        pending.suggestion_id]
    assert view["monitoring"]["observation_events"] == 2
    (stored,) = [d for d in _mine(w, "pilot_clinician_work_suggestions")
                 if d["suggestion_id"] == s.suggestion_id]
    assert (stored["detected_active_seconds"], stored["suggested_minutes"]) == \
        (194, 3), "the detected value survives beside the attested 4 minutes"


def test_a_future_dated_observation_writes_nothing(work):
    from pilot_backend.domain.observation import AttemptOutcome
    from pilot_backend.weekly.errors import PracticeDateRejected

    w = work
    before = len(_rows(w, "pilot_observation_events"))
    ref = w.week_one.parent_week["days"][0]["activities"][0]["activity_ref"]
    instance = w.weekly.resolve_parent_activity_ref(
        w.caregiver, w.week_one.cycle_id, ref)
    with pytest.raises(PracticeDateRejected):
        w.weekly.record_observation(
            w.caregiver, w.week_one.cycle_id, instance, local_date="2026-10-10",
            attempt_outcome=AttemptOutcome.DID_IT,
            source_feedback_id="fb_rtmw_future")
    assert len(_rows(w, "pilot_observation_events")) == before
