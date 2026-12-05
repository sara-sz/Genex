"""RTM startup Slice 1 on a REAL Firestore emulator.

What only a real server can prove:
  * eight concurrent starts converge: ONE episode, ONE period for the month,
    ONE startup attestation, ONE `rtm_monitoring_started` event — and every
    caller gets that same state back;
  * eight concurrent month openings after a rollover write ONE period;
  * the startup attestation round-trips through the real codec.

Shared P0-B2a world (activated Wed 2026-10-07, America/New_York). A NEW
fictional child per test.
"""

from __future__ import annotations

import pytest

from .test_p0b2a_emulator import _make_world, _rows
from .test_renewal_emulator import _events, _race

CONFIRM = dict(clinically_appropriate=True, caregiver_consent_documented=True,
               no_billing_guarantee_acknowledged=True)


@pytest.fixture()
def world(repos, unique_suffix):
    from pilot_backend.audit.recorder import AuditRecorder
    from pilot_backend.rtm.service import RTMService
    from pilot_backend.rtm.startup import RTMStartupService

    w = _make_world(repos, unique_suffix, place=True)
    w.clock.set("2026-10-09")
    recorder = AuditRecorder(repos.audit_events, environment="test")
    rtm = RTMService(repos=repos, recorder=recorder, now=w.clock)
    w.startup = lambda: RTMStartupService(repos=repos, rtm=rtm, now=w.clock)
    return w


def _mine(w, collection):
    return _rows(w, collection, child_id=w.child_id)


def test_eight_concurrent_starts_converge_on_one_state(world):
    w = world
    results, failures = _race(lambda: w.startup().start(
        w.provider, w.child_id, **CONFIRM))
    assert failures == [], failures
    assert len(_mine(w, "pilot_rtm_episodes")) == 1
    assert len(_mine(w, "pilot_rtm_periods")) == 1
    assert len(_mine(w, "pilot_rtm_startup_attestations")) == 1
    assert len(_events(w, "rtm_monitoring_started")) == 1
    assert sum(r.episode_created for r in results) == 1
    assert {r.episode.episode_id for r in results} == {
        _mine(w, "pilot_rtm_episodes")[0]["episode_id"]}
    assert {r.period.period_id for r in results} == {
        _mine(w, "pilot_rtm_periods")[0]["period_id"]}
    assert _mine(w, "pilot_time_entries") == []
    ready = w.startup().readiness(w.provider, w.child_id)
    att = w.startup()._repos.rtm_startup_attestations.find_for_episode(
        ready.episode.episode_id)
    assert (ready.state, att.start_local_date, att.timezone_of_record) == (
        "active", "2026-10-09", "America/New_York")


def test_eight_concurrent_month_openings_write_one_period(world):
    w = world
    w.startup().start(w.provider, w.child_id, **CONFIRM)
    w.clock.set("2026-11-02")
    results, failures = _race(lambda: w.startup().start(w.provider, w.child_id))
    assert failures == [], failures
    months = sorted(d["cycle_month"] for d in _mine(w, "pilot_rtm_periods"))
    assert months == ["2026-10", "2026-11"]
    assert sum(r.period_created for r in results) == 1
    assert len(_mine(w, "pilot_rtm_startup_attestations")) == 1
    assert len(_events(w, "rtm_period_opened")) == 1
