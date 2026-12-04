"""Therapist exception Slice 1 on a REAL Firestore emulator.

What only a real server can prove:
  * eight concurrent IDENTICAL resolutions of one review item write exactly
    one resolution document and exactly one audit event (create-only derived
    ids inside one transaction, no read in the transaction);
  * a conflicting resolution after the winner is refused with no second row;
  * the pending-review hold on a real server: a week that would move stays at
    the current step, still releases, and resumes moving after resolution.

A NEW fictional child per test (fresh ids in a shared emulator database);
every assertion is scoped to that child.
"""

from __future__ import annotations

import json
import threading
from concurrent.futures import ThreadPoolExecutor

import pytest

from .test_p0b2a_emulator import CAPACITY, CYCLE_MONTH, _make_world, _rows

WRITERS = 8
W1, W2, W3, W4 = "2026-10-07", "2026-10-14", "2026-10-21", "2026-10-28"


def _release(w, day):
    w.clock.set(day)
    return w.service().release_week_one(
        w.provider, w.child_id, family_declared_capacity=CAPACITY,
        cycle_month=CYCLE_MONTH, local_date=day)


def _twice(w, outcome, days, **kw):
    from pilot_backend.domain.observation import AttemptOutcome

    refs = {a["title"]: a["activity_ref"]
            for d in outcome.parent_week["days"] for a in d["activities"]}
    title = sorted(refs)[0]
    for day in days:
        w.clock.set(day)
        w.fb += 1
        instance = w.weekly.resolve_parent_activity_ref(
            w.caregiver, outcome.cycle_id, refs[title])
        w.weekly.record_observation(
            w.caregiver, outcome.cycle_id, instance, local_date=day,
            attempt_outcome=kw.get("attempt", AttemptOutcome.DID_IT),
            difficulty=kw.get("difficulty"),
            source_feedback_id=f"fb_s1{w.suffix}_{w.fb}")


@pytest.fixture()
def pending(repos, unique_suffix):
    """Placed at Bridge 2; Week 1 'wasn't ready' twice; Week 2 released with
    ONE pending review item."""
    from pilot_backend.domain.observation import AttemptOutcome
    from pilot_backend.integration.week_one_release import (
        WeekOneReleaseService,
    )
    from pilot_backend.planning.service import MonthlyPlanService
    from pilot_runtime.integration.static_activity_bank import (
        StaticActivityBank,
    )

    w = _make_world(repos, unique_suffix, place=False)
    w.suffix, w.fb = unique_suffix, 0
    w.recal().place(w.provider, w.plan.focus_plan_id, "step_3")
    # The same services `_make_world` uses, rebuilt over the same repos/clock.
    recal = w.recal()
    goals, plans, bank = recal._goals, recal._plans, StaticActivityBank()
    assert isinstance(plans, MonthlyPlanService)
    plans.activate_plan(w.provider, w.plan.focus_plan_id)
    w.service = lambda: WeekOneReleaseService(
        repos=repos, goals=goals, plans=plans, weekly=w.weekly,
        activity_bank=bank, now=w.clock, ladder=w.ladder)
    w.week_one = _release(w, W1)
    _twice(w, w.week_one, (W1, "2026-10-08"),
           attempt=AttemptOutcome.WASNT_READY_YET)
    w.week_two = _release(w, W2)
    (m,) = _rows(w, "pilot_developmental_movements", child_id=w.child_id)
    assert m["outcome"] == "requires_clinician_review", m
    w.movement_id = m["movement_id"]
    return w


def _resolution_rows(w):
    rows = _rows(w, "pilot_developmental_review_resolutions",
                 child_id=w.child_id)
    events = [d for d in _rows(w, "pilot_audit_events", child_id=w.child_id)
              if d.get("action") == "developmental_review_resolved"]
    return rows, events


def test_eight_concurrent_identical_resolutions_write_one_of_each(pending):
    w = pending
    barrier = threading.Barrier(WRITERS)
    failures = []

    def resolve(_i):
        barrier.wait(timeout=30)
        try:
            return w.recal().resolve_review(w.provider, w.movement_id,
                                            "keep_current_step")
        except Exception as exc:        # recorded, never swallowed
            failures.append(type(exc).__name__)
            return None

    with ThreadPoolExecutor(max_workers=WRITERS) as pool:
        results = list(pool.map(resolve, range(WRITERS)))
    assert len(results) == WRITERS, results
    final = w.recal().resolve_review(w.provider, w.movement_id,
                                     "keep_current_step")
    winners = [r for r in results if r is not None] + [final]
    assert {r.resolution_id for r in winners} == {final.resolution_id}
    assert len({r.resolved_at for r in winners}) == 1, \
        "every caller got the ONE stored record"
    assert len(winners) >= 2, "at least one CONCURRENT identical request succeeds"
    rows, events = _resolution_rows(w)
    assert len(rows) == 1 and len(events) == 1, (rows, events, failures)
    assert events[0]["resource_id"] == final.resolution_id
    assert events[0]["metadata"]["resolution_action"] == "keep_current_step"
    print(f"\n=== resolution {WRITERS}-way: winners={len(winners) - 1} "
          f"refused={sorted(set(failures))} resolutions=1 audit_events=1")


def test_a_conflicting_resolution_is_refused_with_no_second_row(pending):
    from pilot_backend.integration.developmental_recalibration import (
        ReviewResolutionRefused,
    )
    w = pending
    w.recal().resolve_review(w.provider, w.movement_id, "keep_current_step")
    w.recal().resolve_review(w.provider, w.movement_id, "keep_current_step")
    with pytest.raises(ReviewResolutionRefused):
        w.recal().resolve_review(w.provider, w.movement_id, "adjust_step")
    rows, events = _resolution_rows(w)
    assert len(rows) == 1 and len(events) == 1


def test_the_hold_and_its_release_on_a_real_server(pending):
    from pilot_backend.domain.observation import AttemptOutcome, Difficulty
    w = pending
    pool3 = set(w.ladder.by_step_key("step_3").pool_template_ids)
    pool4 = set(w.ladder.by_step_key("step_4").pool_template_ids)

    def placed(outcome):
        (snap,) = _rows(w, "pilot_weekly_plan_snapshots",
                        cycle_id=outcome.cycle_id)
        return {a["activity_template_id"] for a in
                json.loads(snap["resolved_plan_document"])["activities"]}

    def movement(outcome):
        (m,) = _rows(w, "pilot_developmental_movements",
                     to_cycle_id=outcome.cycle_id)
        return m

    # Pending: a would-be move is held; the week still releases at step_3.
    _twice(w, w.week_two, (W2, "2026-10-15"), difficulty=Difficulty.TOO_EASY,
           attempt=AttemptOutcome.DID_IT)
    w3 = _release(w, W3)
    held = movement(w3)
    assert (held["outcome"], held["reason"]) == ("no_move",
                                                 "awaiting_clinician_review")
    assert held["node_before_index"] == held["node_after_index"] == 2
    assert w3.released_at and placed(w3) <= pool3

    # Resolved: the next valid signal moves exactly one step.
    w.recal().resolve_review(w.provider, w.movement_id, "keep_current_step")
    _twice(w, w3, (W3, "2026-10-22"), difficulty=Difficulty.TOO_EASY,
           attempt=AttemptOutcome.DID_IT)
    w4 = _release(w, W4)
    moved = movement(w4)
    assert moved["outcome"] == "moved"
    assert (moved["node_before_index"], moved["node_after_index"]) == (2, 3)
    assert placed(w4) <= pool4
