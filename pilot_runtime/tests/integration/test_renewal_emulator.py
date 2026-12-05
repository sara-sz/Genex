"""Renewal Slice 1 on a REAL Firestore emulator.

What only a real server can prove:
  * eight concurrent closing evaluations of one plan write ONE evaluation and
    ONE audit event;
  * eight concurrent activations of one eligible successor converge: one
    successor ACTIVE, one incumbent CLOSED, one governance hand-off, one
    activation event and one close event — every identical caller succeeds.

The world (activated Wed 2026-10-07, America/New_York): period 10-07..11-03;
weeks 10-07..11, 10-12..18, 10-19..25, 10-26..11-01; renewal opens Mon 11-02.
A NEW fictional child per test; every assertion is scoped to it.
"""

from __future__ import annotations

import threading
from concurrent.futures import ThreadPoolExecutor

import pytest

from .test_p0b2a_emulator import CAPACITY, CYCLE_MONTH, TZ, _make_world, _rows

WRITERS = 8
WEEKS = ("2026-10-07", "2026-10-14", "2026-10-21", "2026-10-28")
RENEWAL = "2026-11-02"


@pytest.fixture()
def renewal(repos, unique_suffix):
    """Placed at Bridge 2, four weeks released, a successor draft allocated,
    the clock on the day renewal opens."""
    from pilot_backend.integration.week_one_release import (
        WeekOneReleaseService,
    )
    from pilot_runtime.integration.static_activity_bank import (
        StaticActivityBank,
    )

    w = _make_world(repos, unique_suffix, place=False)
    recal = w.recal()
    goals, plans, bank = recal._goals, recal._plans, StaticActivityBank()
    w.goals, w.plans = goals, plans
    recal.place(w.provider, w.plan.focus_plan_id, "step_3")
    plans.activate_plan(w.provider, w.plan.focus_plan_id)
    service = WeekOneReleaseService(
        repos=repos, goals=goals, plans=plans, weekly=w.weekly,
        activity_bank=bank, now=w.clock, ladder=w.ladder)
    for day in WEEKS:
        w.clock.set(day)
        service.release_week_one(w.provider, w.child_id,
                                 family_declared_capacity=CAPACITY,
                                 cycle_month=CYCLE_MONTH, local_date=day)
    w.clock.set(RENEWAL)
    goal = goals.list_clinical_goals(w.provider, w.child_id)[0]
    w.successor = plans.create_plan(w.provider, w.child_id, "2026-11", TZ)
    from pilot_backend.domain.goals import GoalKind, GoalRef
    plans.allocate_goal(w.provider, w.successor.focus_plan_id,
                        GoalRef(GoalKind.CLINICAL, goal.clinical_goal_id),
                        priority_rank=1)
    return w


def _race(fn):
    barrier = threading.Barrier(WRITERS)
    failures = []

    def call(_i):
        barrier.wait(timeout=30)
        try:
            return fn()
        except Exception as exc:        # recorded, never swallowed
            failures.append(type(exc).__name__)
            return None

    with ThreadPoolExecutor(max_workers=WRITERS) as pool:
        results = list(pool.map(call, range(WRITERS)))
    return results, failures


def _events(w, action):
    return [d for d in _rows(w, "pilot_audit_events", child_id=w.child_id)
            if d.get("action") == action and d.get("result") == "success"]


def test_eight_concurrent_closing_evaluations_write_one(renewal):
    w = renewal
    results, failures = _race(lambda: w.recal().record_closing_evaluation(
        w.provider, w.plan.focus_plan_id))
    final = w.recal().record_closing_evaluation(w.provider, w.plan.focus_plan_id)
    winners = [r for r in results if r is not None] + [final]
    assert len(winners) - 1 == WRITERS, ("every identical caller succeeds",
                                         failures)
    assert {r.evaluation_id for r in winners} == {final.evaluation_id}
    rows = _rows(w, "pilot_developmental_closing_evaluations",
                 child_id=w.child_id)
    assert len(rows) == 1, (rows, failures)
    assert len(_events(w, "developmental_closing_evaluated")) == 1
    print(f"\n=== closing evaluation {WRITERS}-way: "
          f"winners={len(winners) - 1} refused={sorted(set(failures))}")


def test_eight_concurrent_activations_converge(renewal):
    w = renewal
    w.recal().record_closing_evaluation(w.provider, w.plan.focus_plan_id)
    w.recal().place(w.provider, w.successor.focus_plan_id, "step_3")
    claims_before = len(_rows(w, "pilot_identity_claims", child_id=w.child_id))
    results, failures = _race(lambda: w.plans.activate_plan(
        w.provider, w.successor.focus_plan_id))
    final = w.plans.activate_plan(w.provider, w.successor.focus_plan_id)
    winners = [r for r in results if r is not None]
    assert len(winners) == WRITERS, ("every identical caller succeeds",
                                     failures)
    assert {r.focus_plan_id for r in winners + [final]} == {
        w.successor.focus_plan_id}
    assert len({r.activated_at for r in winners + [final]}) == 1
    states = {d["focus_plan_id"]: d["state"] for d in
              _rows(w, "pilot_monthly_focus_plans", child_id=w.child_id)}
    assert states == {w.plan.focus_plan_id: "closed",
                      w.successor.focus_plan_id: "active"}
    succ_events = [e for e in _events(w, "monthly_plan_activated")
                   if e["resource_id"] == w.successor.focus_plan_id]
    close_events = [e for e in _events(w, "monthly_plan_closed")
                    if e["resource_id"] == w.plan.focus_plan_id]
    assert len(succ_events) == 1 and len(close_events) == 1
    claims = _rows(w, "pilot_identity_claims", child_id=w.child_id)
    # ONE hand-off: the incumbent's governance generation released and the
    # successor's claimed — exactly two new claim documents.
    assert len(claims) - claims_before == 2, (claims_before, len(claims))
    print(f"\n=== activation {WRITERS}-way: winners={len(winners)} "
          f"refused={sorted(set(failures))} active=1 closed=1 events=1+1")
