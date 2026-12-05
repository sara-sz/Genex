"""28-day clinician review + successor renewal — December Slice 1.

Dependency-pure, over the SAME `Recal` world the P0-B2a and exception suites
use (real reviewed bank, real five-node ladder, real generation + approval,
the real release and observation paths). A NEW fictional child per test.

The Recal plan is activated Tue 2026-11-17 (America/New_York):
    period 11-17 .. 12-14; weeks W1 11-17..22, W2 11-23..29, W3 11-30..12-06,
    W4 12-07..13 (the FINAL whole week); renewal opens Mon 12-14.
"""

from __future__ import annotations

import json
from datetime import datetime, timezone
from types import SimpleNamespace as NS

import pytest

from pilot_backend.domain.developmental_ladder import (
    CLOSING_EVALUATION_RULE_VERSION,
    DevelopmentalPlacement,
    MovementOutcome,
    MovementReason,
    PlacementSource,
    ProposalBasis,
    developmental_placement_id,
)
from pilot_backend.domain.goals import GoalStatus
from pilot_backend.domain.observation import Difficulty
from pilot_backend.goals.errors import (
    ClinicalTimezoneMismatch,
    GoalRevisionDeferred,
    SuccessorActivationBlocked,
    SuccessorActivationPremature,
)
from pilot_backend.integration.developmental_recalibration import (
    ClosingEvaluationRefused,
    PlacementRefused,
    PlacementStateMismatch,
    ReviewResolutionRefused,
)
from pilot_backend.integration.governing_plan import release_horizon

from .test_p0b2a_developmental_recalibration import (
    CHILD,
    DIDNT,
    LADDER,
    NOT_READY,
    TOO_EASY,
    TOO_HARD,
    TZ,
    W1,
    W2,
    W3,
    Recal,
    pool,
)

W4 = "2026-12-07"
FINAL_DAYS = (W4, "2026-12-08")
MID_FINAL = "2026-12-09"
RENEWAL = "2026-12-14"
SUCC_MONTH = "2026-12"


# ---------------------------------------------------------------------------
# helpers
# ---------------------------------------------------------------------------


def _through_final_week(monkeypatch, start="step_3", final=None, **kw):
    """Weeks 1-4 released with NO feedback in Weeks 1-3 (so no movement), then
    optional feedback in the FINAL week. The clock ends mid-final-week."""
    r = Recal(monkeypatch, start=start, **kw)
    r.goals._now = r.clock            # the World's goal service has its own clock
    r.w2, r.w3, r.w4 = r.release(W2), r.release(W3), r.release(W4)
    if final is not None:
        final(r)
    r.clock.set(MID_FINAL)
    return r


def _draft(r):
    succ = r.plans.create_plan(r.provider, CHILD, SUCC_MONTH, TZ)
    r.plans.allocate_goal(r.provider, succ.focus_plan_id, r.goal.ref,
                          priority_rank=1)
    return succ


def _renew(r, succ, step):
    """Renewal window: closing evaluation, the clinician's step, activation."""
    r.clock.set(RENEWAL)
    r.recal.record_closing_evaluation(r.provider, r.plan.focus_plan_id)
    r.recal.place(r.provider, succ.focus_plan_id, step)
    return r.plans.activate_plan(r.provider, succ.focus_plan_id)


def _rows(r, collection):
    return [d for _i, d in r.repos.store.list_all(collection)]


def _events(r, action, result="success"):
    return [d for d in _rows(r, "pilot_audit_events")
            if d.get("action") == action and d.get("result") == result]


def _review(r, token="pr"):
    status, body = r.http("GET", f"/pilot/children/{CHILD}/plan-review",
                          token=token)
    return status, (body.get("plan_review") if status == 200 else body)


def _frozen(r):
    """Every historical clinical record of the incumbent, for immutability."""
    keep = ("pilot_weekly_plan_snapshots", "pilot_developmental_movements",
            "pilot_developmental_placements", "pilot_observation_events",
            "pilot_goal_versions", "pilot_monthly_goal_snapshots",
            "pilot_developmental_review_resolutions",
            "pilot_weekly_adaptation_decisions")
    return {c: json.dumps(sorted(_rows(r, c), key=json.dumps), sort_keys=True,
                          default=str) for c in keep}


# ===========================================================================
# 1. Renewal timing — the real period / whole-week rule
# ===========================================================================


def _plan_at(instant):
    return NS(focus_plan_id="p", is_active=True, activated_at=instant,
              timezone_of_record="America/Los_Angeles")


def _weeks(bounds, released):
    return [NS(sequence_in_month=i + 1, starts_on=s, ends_on=e,
               is_released=i < released,
               covers=lambda d, s=s, e=e: s <= d <= e)
            for i, (s, e) in enumerate(bounds)]


def test_the_smoke_world_calendar():
    """Activation Fri Dec 4, LA: period Dec 4-31; releasable weeks Dec 4-6,
    7-13, 14-20, 21-27; renewal opens Dec 28 (Dec 28-31 hold no week)."""
    plan = _plan_at(datetime(2026, 12, 4, 19, 38, tzinfo=timezone.utc))
    weeks = [("2026-12-04", "2026-12-06"), ("2026-12-07", "2026-12-13"),
             ("2026-12-14", "2026-12-20"), ("2026-12-21", "2026-12-27")]
    h = release_horizon(plan, _weeks(weeks, 4), now=plan.activated_at,
                        local_date="2026-12-27")
    assert (h.period_starts_on, h.period_ends_on) == ("2026-12-04", "2026-12-31")
    assert h.final_week == (4, "2026-12-21", "2026-12-27")
    assert h.governs_today and h.in_final_week and not h.can_release_more
    assert h.earliest_activation_date == "2026-12-28"
    for day in ("2026-12-28", "2026-12-31"):
        h = release_horizon(plan, _weeks(weeks, 4), now=plan.activated_at,
                            local_date=day)
        assert h.renewal_open and not h.governs_today, day
    # The final week not yet released: it can still release, renewal shut.
    h = release_horizon(plan, _weeks(weeks, 3), now=plan.activated_at,
                        local_date="2026-12-22")
    assert h.can_release_more and h.in_final_week and not h.renewal_open


@pytest.mark.parametrize("day,first_week_end,weeks,opens", [
    ("2026-11-30", "2026-12-06", 4, "2026-12-28"),   # Monday: 4 full weeks
    ("2026-12-01", "2026-12-06", 4, "2026-12-28"),   # Tuesday
    ("2026-12-03", "2026-12-06", 4, "2026-12-28"),   # Thursday
    ("2026-12-05", "2026-12-06", 4, "2026-12-28"),   # Saturday: 2-day Week 1
    ("2026-12-06", "2026-12-06", 4, "2026-12-28"),   # Sunday: 1-day Week 1
])
def test_the_whole_week_rule_across_activation_weekdays(day, first_week_end,
                                                         weeks, opens):
    y, m, d = (int(x) for x in day.split("-"))
    plan = _plan_at(datetime(y, m, d, 18, 0, tzinfo=timezone.utc))
    h = release_horizon(plan, [], now=plan.activated_at, local_date=day)
    assert h.period_starts_on == day
    assert h.final_week[0] == weeks, "a partial first week counts as a week"
    assert h.final_week[2] <= h.period_ends_on, "every week fits whole"
    assert h.earliest_activation_date == opens


def test_activation_is_refused_until_renewal_opens(monkeypatch):
    r = _through_final_week(monkeypatch)
    succ = _draft(r)
    with pytest.raises(SuccessorActivationPremature):
        r.plans.activate_plan(r.provider, succ.focus_plan_id)
    assert r.repos.focus_plans.get_by_id(succ.focus_plan_id).state.value == "draft"


# ===========================================================================
# 2. The closing evaluation — the final week's feedback informs renewal
# ===========================================================================


def _final(signal, title_index=0, days=FINAL_DAYS):
    def apply(r):
        title = sorted(r.refs(r.w4))[title_index]
        r.twice(r.w4, days=days, title=title, **signal)
    return apply


def _evaluate(r):
    r.clock.set(RENEWAL)
    return r.recal.record_closing_evaluation(r.provider, r.plan.focus_plan_id)


@pytest.mark.parametrize("start,signal,outcome,reason,proposed", [
    ("step_3", TOO_EASY, "moved", "repeated_too_easy", "step_4"),
    ("step_4", TOO_HARD, "moved", "repeated_too_hard", "step_3"),
    ("step_3", NOT_READY, "requires_clinician_review", "wasnt_ready", "step_3"),
    ("step_2", TOO_EASY, "requires_clinician_review",
     "transition_not_enabled", "step_2"),
    ("step_5", TOO_EASY, "requires_clinician_review", "outside_envelope",
     "step_5"),
    ("step_3", DIDNT, "no_move", "disengagement_same_node", "step_3"),
], ids=["b2-easy-b3", "b3-hard-b2", "not-ready", "unsupported", "outside",
        "disengaged"])
def test_the_final_week_is_judged_by_the_same_rule(monkeypatch, start, signal,
                                                   outcome, reason, proposed):
    r = _through_final_week(monkeypatch, start=start, final=_final(signal))
    node_before = r.recal.current_node(r.placement, None)
    frozen = _frozen(r)
    ev = _evaluate(r)
    assert (ev.outcome.value, ev.reason.value) == (outcome, reason)
    assert LADDER.node(ev.proposed_step_ref).step_key == proposed
    assert ev.source_cycle_id == r.w4.cycle_id
    assert ev.source_step_ref == node_before.node_ref
    assert ev.rule_version == CLOSING_EVALUATION_RULE_VERSION
    # The incumbent ended where it actually ended: nothing historical moved.
    assert r.recal.current_node(r.placement, None) == node_before
    assert _frozen(r) == frozen
    assert len(r.repos.weekly_cycles.list_for_plan(r.plan.focus_plan_id)) == 4
    assert r.recal.consumed_evidence(r.placement, excluding_cycle_id="") == ()


def test_conflicting_final_week_needs_clinician_judgement(monkeypatch):
    def both(r):
        a, b = sorted(r.refs(r.w4))[:2]
        r.twice(r.w4, days=FINAL_DAYS, title=a, **TOO_EASY)
        r.twice(r.w4, days=FINAL_DAYS, title=b, **TOO_HARD)
    r = _through_final_week(monkeypatch, final=both)
    ev = _evaluate(r)
    assert ev.outcome is MovementOutcome.REQUIRES_CLINICIAN_REVIEW
    assert ev.reason is MovementReason.CONFLICTING_SIGNALS
    assert LADDER.node(ev.proposed_step_ref).step_key == "step_3"


@pytest.mark.parametrize("final", [
    _final(TOO_EASY, days=(W4,)),                         # a single signal
    _final(TOO_EASY, days=(W4, W4)),                      # two on one day
    None,                                                 # no feedback at all
], ids=["single", "same-day", "none"])
def test_insufficient_final_feedback_proposes_the_ending_step(monkeypatch,
                                                              final):
    r = _through_final_week(monkeypatch, final=final)
    ev = _evaluate(r)
    assert ev.outcome is MovementOutcome.NO_MOVE
    assert LADDER.node(ev.proposed_step_ref).step_key == "step_3"


def test_superseded_final_feedback_is_excluded(monkeypatch):
    def corrected(r):
        title = sorted(r.refs(r.w4))[0]
        first = r.observe(r.w4, title, W4, **TOO_EASY)
        r.observe(r.w4, title, W4, difficulty=Difficulty.JUST_RIGHT,
                  supersedes=first)
        r.observe(r.w4, title, "2026-12-08", **TOO_EASY)
    r = _through_final_week(monkeypatch, final=corrected)
    ev = _evaluate(r)
    assert ev.outcome is MovementOutcome.NO_MOVE, "the corrected pair is not two"


def test_the_closing_evaluation_is_immutable_and_idempotent(monkeypatch):
    r = _through_final_week(monkeypatch, final=_final(TOO_EASY))
    first = _evaluate(r)
    stored = _rows(r, "pilot_developmental_closing_evaluations")
    # Late feedback after the freeze never changes it.
    r.observe(r.w4, sorted(r.refs(r.w4))[1], "2026-12-09", **TOO_HARD)
    again = r.recal.record_closing_evaluation(r.provider, r.plan.focus_plan_id)
    assert again == first
    assert _rows(r, "pilot_developmental_closing_evaluations") == stored
    assert len(_events(r, "developmental_closing_evaluated")) == 1
    from pilot_backend.repository.interface import DuplicateRecord
    from dataclasses import replace
    with pytest.raises(DuplicateRecord):
        r.repos.developmental_closing_evaluations.create(
            replace(first, evaluated_by_actor_id="someone_else"))


def test_the_closing_evaluation_waits_for_renewal_and_for_reviews(monkeypatch):
    r = _through_final_week(monkeypatch)
    with pytest.raises(ClosingEvaluationRefused):          # final week running
        r.recal.record_closing_evaluation(r.provider, r.plan.focus_plan_id)
    # A pending review on the incumbent blocks it too, until resolved.
    p = _through_final_week(monkeypatch, final=_final(NOT_READY))
    p.clock.set(RENEWAL)
    # NOT_READY in the FINAL week is judged by the closing evaluation; make a
    # weekly review item by giving Week 3 two "wasn't ready" ratings instead.
    q = Recal(monkeypatch, start="step_3")
    q.goals._now = q.clock
    q.w2 = q.release(W2)
    q.twice(q.w2, days=(W2, "2026-11-25"), **NOT_READY)
    q.w3 = q.release(W3)
    item = q.movement(q.w3)
    assert item.outcome is MovementOutcome.REQUIRES_CLINICIAN_REVIEW
    q.w4 = q.release(W4)
    q.clock.set(RENEWAL)
    with pytest.raises(ClosingEvaluationRefused):
        q.recal.record_closing_evaluation(q.provider, q.plan.focus_plan_id)
    q.recal.resolve_review(q.provider, item.movement_id, "keep_current_step")
    assert q.recal.record_closing_evaluation(q.provider, q.plan.focus_plan_id)


def test_a_broken_movement_chain_refuses_the_closing_evaluation(monkeypatch):
    r = Recal(monkeypatch, start="step_3")
    r.twice(r.week_one, **TOO_EASY)
    w2 = r.release(W2)
    r.release(W3)
    r.release(W4)
    # Tamper: the moved week's record disappears (missing previous final node).
    r.repos.store._data["pilot_developmental_movements"].pop(
        r.movement(w2).movement_id)
    r.clock.set(RENEWAL)
    with pytest.raises(PlacementStateMismatch):
        r.recal.record_closing_evaluation(r.provider, r.plan.focus_plan_id)
    assert _rows(r, "pilot_developmental_closing_evaluations") == []


def test_an_unplaced_incumbent_has_no_closing_evaluation_and_stays_p0b1(
        monkeypatch):
    r = Recal(monkeypatch)                                 # never placed
    r.goals._now = r.clock
    r.release(W2), r.release(W3), r.release(W4)
    succ = _draft(r)
    r.clock.set(RENEWAL)
    with pytest.raises(ClosingEvaluationRefused):
        r.recal.record_closing_evaluation(r.provider, r.plan.focus_plan_id)
    active = r.plans.activate_plan(r.provider, succ.focus_plan_id)
    assert active.state.value == "active", "no placement is ever required"
    assert _rows(r, "pilot_developmental_placements") == []


# ===========================================================================
# 3. Successor placement — proposal only, never early, never carried
# ===========================================================================


def test_successor_placement_is_never_confirmed_early(monkeypatch):
    r = _through_final_week(monkeypatch, final=_final(TOO_EASY))
    succ = _draft(r)
    with pytest.raises(PlacementRefused):                  # final week running
        r.recal.place(r.provider, succ.focus_plan_id, "step_4")
    r.clock.set(RENEWAL)
    with pytest.raises(PlacementRefused):                  # not yet judged
        r.recal.place(r.provider, succ.focus_plan_id, "step_4")
    assert r.repos.developmental_placements.find_for_plan(
        succ.focus_plan_id) is None


def test_the_closing_proposal_is_confirmed_explicitly(monkeypatch):
    r = _through_final_week(monkeypatch, final=_final(TOO_EASY))
    succ = _draft(r)
    _evaluate(r)
    view = r.recal.start_view(r.provider, CHILD)
    assert view["proposal_basis"] == "previous_plan"
    assert view["proposed_step_key"] == "step_4", "from the closing evaluation"
    before = len(_events(r, "developmental_placement_confirmed"))
    placed = r.recal.place(r.provider, succ.focus_plan_id, "step_4")
    assert placed.source is PlacementSource.CONFIRMED_PREVIOUS_PLAN_STEP
    assert placed.proposal_basis is ProposalBasis.PREVIOUS_PLAN
    assert placed.previous_placement_id == r.placement.placement_id
    assert placed.focus_plan_id == succ.focus_plan_id
    assert len(_events(r, "developmental_placement_confirmed")) == before + 1
    # The incumbent's own placement is untouched.
    assert r.repos.developmental_placements.find_for_plan(
        r.plan.focus_plan_id) == r.placement


def test_the_clinician_may_choose_another_step(monkeypatch):
    r = _through_final_week(monkeypatch, final=_final(TOO_EASY))
    succ = _draft(r)
    _evaluate(r)
    placed = r.recal.place(r.provider, succ.focus_plan_id, "step_3")
    assert placed.source is PlacementSource.CLINICIAN_CHOICE
    assert placed.proposed_node_ref == LADDER.by_step_key("step_4").node_ref
    r.plans.activate_plan(r.provider, succ.focus_plan_id)


def test_an_abandoned_placed_draft_is_never_a_previous_plan(monkeypatch):
    """Only a plan a clinician ACTIVATED feeds a proposal. A second draft's
    proposal and lineage come from the incumbent, never from the first draft
    that happened to be placed (and then abandoned)."""
    r = _through_final_week(monkeypatch, final=_final(TOO_EASY))
    first = _draft(r)
    _evaluate(r)
    r.recal.place(r.provider, first.focus_plan_id, "step_3")   # abandoned
    second = _draft(r)
    view = r.recal.start_view(r.provider, CHILD)
    assert view["proposed_step_key"] == "step_4", "the incumbent's proposal"
    placed = r.recal.place(r.provider, second.focus_plan_id, "step_4")
    assert placed.previous_placement_id == r.placement.placement_id
    assert placed.source is PlacementSource.CONFIRMED_PREVIOUS_PLAN_STEP
    assert r.plans.activate_plan(r.provider, second.focus_plan_id).state.value \
        == "active"


def test_a_stale_legacy_placement_is_refused_at_activation(monkeypatch):
    """A placement written BEFORE the closing evaluation (only possible for
    records predating this slice) is stale and refused."""
    r = _through_final_week(monkeypatch, final=_final(TOO_EASY))
    succ = _draft(r)
    r.clock.set(RENEWAL)
    node = LADDER.by_step_key("step_3")                    # the OLD fold
    legacy = DevelopmentalPlacement(
        placement_id=developmental_placement_id(succ.focus_plan_id),
        child_id=CHILD, focus_plan_id=succ.focus_plan_id,
        goal_id=r.goal.ref.goal_id, ladder_ref=LADDER.ladder_ref,
        envelope_node_refs=LADDER.node_refs, starting_node_ref=node.node_ref,
        starting_node_index=node.index, proposed_node_ref=node.node_ref,
        baseline_answers_id="", baseline_status=r.placement.baseline_status,
        source=PlacementSource.CONFIRMED_PREVIOUS_PLAN_STEP,
        proposal_basis=ProposalBasis.PREVIOUS_PLAN,
        previous_placement_id=r.placement.placement_id,
        rule_version=r.placement.rule_version, placed_by_actor_id="prov_x",
        created_at=r.clock())
    r.repos.developmental_placements.create(legacy)
    with pytest.raises(SuccessorActivationBlocked) as refused:
        r.plans.activate_plan(r.provider, succ.focus_plan_id)
    assert refused.value.code == "closing_evaluation_missing"
    r.clock.set("2026-12-15")
    r.recal.record_closing_evaluation(r.provider, r.plan.focus_plan_id)
    with pytest.raises(SuccessorActivationBlocked) as refused:
        r.plans.activate_plan(r.provider, succ.focus_plan_id)
    assert refused.value.code == "placement_stale"


def test_an_invalid_step_is_refused_by_the_composed_service(monkeypatch):
    r = _through_final_week(monkeypatch)
    succ = _draft(r)
    _evaluate(r)
    node = LADDER.by_step_key("step_1")                    # no reviewed pool
    bad = DevelopmentalPlacement(
        placement_id=developmental_placement_id(succ.focus_plan_id),
        child_id=CHILD, focus_plan_id=succ.focus_plan_id,
        goal_id=r.goal.ref.goal_id, ladder_ref=LADDER.ladder_ref,
        envelope_node_refs=LADDER.node_refs, starting_node_ref=node.node_ref,
        starting_node_index=node.index,
        proposed_node_ref=LADDER.by_step_key("step_3").node_ref,
        baseline_answers_id="", baseline_status=r.placement.baseline_status,
        source=PlacementSource.CLINICIAN_CHOICE,
        proposal_basis=ProposalBasis.PREVIOUS_PLAN,
        previous_placement_id=r.placement.placement_id,
        rule_version=r.placement.rule_version, placed_by_actor_id="prov_x",
        created_at=r.clock())
    r.repos.developmental_placements.create(bad)
    status, _ = r.http("POST", f"/pilot/monthly-plans/{succ.focus_plan_id}"
                       "/activate")
    assert status == 403
    _s, review = _review(r)
    assert "placement_invalid" in review["successor_draft"]["blockers"]
    assert r.repos.focus_plans.get_by_id(succ.focus_plan_id).state.value == "draft"


# ===========================================================================
# 4. Pending reviews block activation; resolvable in the renewal window
# ===========================================================================


def test_a_pending_incumbent_review_blocks_activation_until_resolved(
        monkeypatch):
    r = Recal(monkeypatch, start="step_3")
    r.goals._now = r.clock
    r.w2 = r.release(W2)
    r.twice(r.w2, days=(W2, "2026-11-25"), **NOT_READY)
    r.w3 = r.release(W3)
    item = r.movement(r.w3)
    r.w4 = r.release(W4)
    succ = _draft(r)
    r.clock.set(RENEWAL)
    status, review = _review(r)
    assert review["incumbent"]["developmental"]["review_items"] == {
        "pending": 1, "resolved": 0}
    assert "pending_reviews" in review["successor_draft"]["blockers"]
    with pytest.raises(SuccessorActivationBlocked) as refused:
        r.plans.activate_plan(r.provider, succ.focus_plan_id)
    assert refused.value.code == "pending_reviews"
    # Resolvable in the renewal window: the incumbent is still ACTIVE.
    assert r.http("POST", f"/pilot/developmental-reviews/{item.movement_id}"
                  "/resolution", body={"action": "keep_current_step"})[0] == 200
    r.recal.record_closing_evaluation(r.provider, r.plan.focus_plan_id)
    r.recal.place(r.provider, succ.focus_plan_id, "step_3")
    assert r.plans.activate_plan(r.provider, succ.focus_plan_id).state.value \
        == "active"
    # Once the incumbent is CLOSED its history cannot change: a replay of the
    # recorded decision returns it unchanged; anything else is refused.
    resolved = _rows(r, "pilot_developmental_review_resolutions")
    again = r.recal.resolve_review(r.provider, item.movement_id,
                                   "keep_current_step")
    assert again.movement_id == item.movement_id
    with pytest.raises(ReviewResolutionRefused):
        r.recal.resolve_review(r.provider, item.movement_id, "adjust_step")
    assert _rows(r, "pilot_developmental_review_resolutions") == resolved
    statuses = [i["status"] for p in r.recal.start_view(
        r.provider, CHILD)["placements"] for i in p["review_items"]]
    assert "closed_by_plan_renewal" not in statuses, "no silent closure"


# ===========================================================================
# 5. Goal revision timing
# ===========================================================================


def test_goal_revision_opens_once_no_further_week_can_release(monkeypatch):
    r = Recal(monkeypatch, start="step_3")
    r.goals._now = r.clock
    r.w2, r.w3 = r.release(W2), r.release(W3)
    r.clock.set("2026-12-02")                      # W4 can still release
    with pytest.raises(GoalRevisionDeferred):
        r.goals.revise_goal(r.provider, r.goal.ref, "Help {child} say more.",
                            reason="renewal")
    r.clock.set(W4)                                # final week, NOT released
    with pytest.raises(GoalRevisionDeferred):
        r.goals.revise_goal(r.provider, r.goal.ref, "Help {child} say more.",
                            reason="renewal")
    r.w4 = r.release(W4)                           # final week released
    r.clock.set(MID_FINAL)
    v = r.goals.revise_goal(r.provider, r.goal.ref,
                            "Help {child} combine words at snack time.",
                            reason="renewal")
    _s, review = _review(r)
    goal = review["incumbent"]["goals"][0]
    assert goal["revised_for_successor"] is True
    assert goal["current_version_id"] == v.version_id
    old_snapshots = _rows(r, "pilot_monthly_goal_snapshots")
    succ = _draft(r)
    _renew(r, succ, "step_3")
    frozen = {s.goal_version_id for s in r.repos.goal_snapshots.list_for_plan(
        succ.focus_plan_id)}
    assert frozen == {v.version_id}, "the successor freezes the revision"
    incumbent_snaps = [s for s in _rows(r, "pilot_monthly_goal_snapshots")
                       if s["focus_plan_id"] == r.plan.focus_plan_id]
    assert incumbent_snaps == [s for s in old_snapshots
                               if s["focus_plan_id"] == r.plan.focus_plan_id]
    assert all(s["goal_version_id"] != v.version_id for s in incumbent_snaps)


# ===========================================================================
# 6. Activation — failure states, idempotency
# ===========================================================================


def test_activation_failure_states(monkeypatch):
    r = _through_final_week(monkeypatch)
    succ = _draft(r)
    r.clock.set(RENEWAL)
    # missing closing evaluation and placement
    with pytest.raises(SuccessorActivationBlocked) as refused:
        r.plans.activate_plan(r.provider, succ.focus_plan_id)
    assert refused.value.code == "closing_evaluation_missing"
    r.recal.record_closing_evaluation(r.provider, r.plan.focus_plan_id)
    with pytest.raises(SuccessorActivationBlocked) as refused:
        r.plans.activate_plan(r.provider, succ.focus_plan_id)
    assert refused.value.code == "placement_missing"
    r.recal.place(r.provider, succ.focus_plan_id, "step_3")
    # wrong goal version: the allocated goal is no longer current
    r.goals.set_goal_status(r.provider, r.goal.ref, GoalStatus.PAUSED)
    with pytest.raises(SuccessorActivationBlocked) as refused:
        r.plans.activate_plan(r.provider, succ.focus_plan_id)
    assert refused.value.code == "goal_not_current"
    r.goals.set_goal_status(r.provider, r.goal.ref, GoalStatus.ACTIVE)
    # wrong timezone
    other = r.plans.create_plan(r.provider, CHILD, SUCC_MONTH,
                                "America/Los_Angeles")
    r.plans.allocate_goal(r.provider, other.focus_plan_id, r.goal.ref,
                          priority_rank=1)
    with pytest.raises(ClinicalTimezoneMismatch):
        r.plans.activate_plan(r.provider, other.focus_plan_id)
    # missing goal
    empty = r.plans.create_plan(r.provider, CHILD, SUCC_MONTH, TZ)
    with pytest.raises(Exception):
        r.plans.activate_plan(r.provider, empty.focus_plan_id)
    assert {p.state.value for p in r.repos.focus_plans.list_for_child(CHILD)
            if p.focus_plan_id != r.plan.focus_plan_id} == {"draft"}
    assert r.plans.activate_plan(r.provider, succ.focus_plan_id).state.value \
        == "active"


def test_an_identical_activation_retry_is_harmless(monkeypatch):
    r = _through_final_week(monkeypatch)
    succ = _draft(r)
    first = _renew(r, succ, "step_3")
    counts = (len(_events(r, "monthly_plan_activated")),
              len(_events(r, "monthly_plan_closed")))
    again = r.plans.activate_plan(r.provider, succ.focus_plan_id)
    assert again.state.value == "active" and again.activated_at == first.activated_at
    status, _ = r.http("POST", f"/pilot/monthly-plans/{succ.focus_plan_id}"
                       "/activate")
    assert status == 200
    assert (len(_events(r, "monthly_plan_activated")),
            len(_events(r, "monthly_plan_closed"))) == counts
    states = {p.focus_plan_id: p.state.value
              for p in r.repos.focus_plans.list_for_child(CHILD)}
    assert states == {r.plan.focus_plan_id: "closed",
                      succ.focus_plan_id: "active"}


def test_activation_retries_when_every_racer_lost_to_contention(monkeypatch):
    """Deterministic version of the emulator race: the first hand-off attempt
    loses to contention and NOBODY took governance, so the activation re-runs
    and wins — with exactly one activation and one close event."""
    from pilot_backend.persistence.document_store import DocumentStoreError

    r = _through_final_week(monkeypatch)
    succ = _draft(r)
    r.clock.set(RENEWAL)
    r.recal.record_closing_evaluation(r.provider, r.plan.focus_plan_id)
    r.recal.place(r.provider, succ.focus_plan_id, "step_3")
    real = r.repos.store.run_in_transaction
    calls = {"n": 0}

    def contended(fn):
        calls["n"] += 1
        if calls["n"] == 1:
            raise DocumentStoreError("transaction conflicted and was abandoned")
        return real(fn)

    r.repos.store.run_in_transaction = contended
    try:
        active = r.plans.activate_plan(r.provider, succ.focus_plan_id)
    finally:
        r.repos.store.run_in_transaction = real
    assert active.state.value == "active" and calls["n"] == 2
    assert len(_events(r, "monthly_plan_activated")) == 2      # plan 1 + succ
    assert len(_events(r, "monthly_plan_closed")) == 1
    assert _events(r, "monthly_plan_activated", result="failure") == []


def test_retired_history_cannot_be_changed(monkeypatch):
    r = _through_final_week(monkeypatch, final=_final(TOO_EASY))
    succ = _draft(r)
    frozen = _frozen(r)
    ev = _evaluate(r)
    r.recal.place(r.provider, succ.focus_plan_id, "step_4")
    r.plans.activate_plan(r.provider, succ.focus_plan_id)
    # The closed incumbent's evaluation is returned as-is, never redone.
    assert r.recal.record_closing_evaluation(
        r.provider, r.plan.focus_plan_id) == ev
    # A closed plan cannot gain a placement.
    with pytest.raises(PlacementRefused):
        r.recal.place(r.provider, r.plan.focus_plan_id, "step_2")
    # Weekly snapshots, observations, movements, goal versions, resolutions,
    # adaptation decisions: byte-identical. (Placements and goal snapshots
    # GAIN the successor's rows; the incumbent's own are checked below.)
    keep = [k for k in frozen if k not in ("pilot_developmental_placements",
                                           "pilot_monthly_goal_snapshots")]
    now = _frozen(r)
    assert {k: now[k] for k in keep} == {k: frozen[k] for k in keep}
    assert r.repos.developmental_placements.find_for_plan(
        r.plan.focus_plan_id) == r.placement


def test_a_closed_plan_without_an_evaluation_never_gains_one(monkeypatch):
    r = _through_final_week(monkeypatch)
    r.clock.set(RENEWAL)
    r.plans.close_plan(r.provider, r.plan.focus_plan_id)
    with pytest.raises(ClosingEvaluationRefused):
        r.recal.record_closing_evaluation(r.provider, r.plan.focus_plan_id)
    assert _rows(r, "pilot_developmental_closing_evaluations") == []


# ===========================================================================
# 7. The successor's first week, and RTM independence
# ===========================================================================


def test_the_successor_week_one_uses_the_confirmed_step(monkeypatch):
    r = _through_final_week(monkeypatch, final=_final(TOO_EASY))
    succ = _draft(r)
    _renew(r, succ, "step_4")
    week = r.service.release_week_one(
        r.provider, CHILD, family_declared_capacity=3, cycle_month=SUCC_MONTH,
        local_date=RENEWAL)
    assert week.focus_plan_id == succ.focus_plan_id
    placed = r.repos.weekly_plan_snapshots.list_for_cycle(week.cycle_id)[0]
    ids = {a["activity_template_id"] for a in placed.document()["activities"]}
    assert ids <= pool("step_4")


def test_renewal_does_not_reset_rtm(monkeypatch):
    from pilot_backend.domain.goals import GoalKind, GoalRef
    from pilot_backend.rtm.service import RTMService

    r = _through_final_week(monkeypatch)
    rtm = RTMService(repos=r.repos, recorder=r.world.recorder, now=r.clock)
    # RTM has run since Dec 1: evidence before an episode's start never counts.
    resume = r.clock.value
    r.clock.set("2026-12-01")
    episode = rtm.open_episode(r.provider, CHILD, [GoalRef(
        GoalKind.CLINICAL, r.goal.ref.goal_id)])
    r.clock.value = resume
    period = rtm.open_period(r.provider, episode.episode_id,
                             r.plan.focus_plan_id, cycle_month="2026-12")
    rtm.record_time(r.provider, period.period_id, local_date="2026-12-08",
                    minutes=12, activity_description="Reviewed home practice")
    r.observe(r.w4, sorted(r.refs(r.w4))[0], "2026-12-08")
    before = {c: _rows(r, c) for c in ("pilot_rtm_episodes", "pilot_rtm_periods",
                                       "pilot_time_entries")}
    succ = _draft(r)
    _renew(r, succ, "step_3")
    r.service.release_week_one(r.provider, CHILD, family_declared_capacity=3,
                               cycle_month=SUCC_MONTH, local_date=RENEWAL)
    after = {c: _rows(r, c) for c in before}
    assert after == before, "activation closed, reset or rewrote no RTM record"
    r.clock.set("2026-12-20")
    summary = rtm.generate_evidence_summary(r.provider, period.period_id)
    assert set(summary.contributing_focus_plan_ids) == {
        r.plan.focus_plan_id, succ.focus_plan_id}, "one month across two plans"
    assert rtm.documented_minutes_for(r.provider, period.period_id) == 12


# ===========================================================================
# 8. The provider plan review — contract, resume, privacy
# ===========================================================================


def test_the_plan_review_walks_the_renewal(monkeypatch):
    r = Recal(monkeypatch, start="step_3")
    r.goals._now = r.clock
    r.w2 = r.release(W2)
    _s, review = _review(r)
    inc = review["incumbent"]
    assert inc["renewal_status"] == "not_due"
    assert inc["period"] == {"starts_on": W1, "ends_on": RENEWAL}
    assert inc["final_week"] == {"starts_on": W4, "ends_on": "2026-12-13"}
    assert inc["earliest_activation_date"] == RENEWAL
    assert inc["goal_revision_open"] is False
    assert review["successor_draft"] is None

    r.w3, r.w4 = r.release(W3), r.release(W4)
    corrected, signalled = sorted(r.refs(r.w4))[:2]
    first = r.observe(r.w4, corrected, W4, **TOO_EASY)
    r.observe(r.w4, corrected, W4, difficulty=Difficulty.JUST_RIGHT,
              supersedes=first)
    r.twice(r.w4, days=FINAL_DAYS, title=signalled, **TOO_EASY)
    r.clock.set(MID_FINAL)
    succ = _draft(r)
    _s, review = _review(r)
    inc, draft = review["incumbent"], review["successor_draft"]
    assert inc["renewal_status"] == "due_this_week"
    assert inc["goal_revision_open"] is True
    # The correction is itself current feedback; the superseded original is
    # excluded (it would make the count 4 and too_easy 3).
    assert inc["totals"] == {"weeks_released": 4, "scheduled": 12,
                             "observations": 3, "practice_dates": 2}
    assert inc["patterns"]["difficulty"] == {"too_easy": 2, "just_right": 1}
    assert inc["developmental"]["starting_step_key"] == "step_3"
    assert inc["developmental"]["closing_evaluation"] == {
        "status": "not_ready", "blocker": "renewal_not_open"}
    assert draft["focus_plan_id"] == succ.focus_plan_id, "the draft survives reload"
    assert draft["placement_allowed"] is False
    assert "renewal_not_open" in draft["blockers"]

    r.clock.set(RENEWAL)
    _s, review = _review(r)
    ce = review["incumbent"]["developmental"]["closing_evaluation"]
    assert review["incumbent"]["renewal_status"] == "due_now"
    assert ce["status"] == "ready" and ce["proposed_step_key"] == "step_4"
    assert ce["source_week"] == {"starts_on": W4, "ends_on": "2026-12-13"}
    assert [e["difficulty"] for e in ce["evidence"]] == ["too_easy", "too_easy"]
    assert _rows(r, "pilot_developmental_closing_evaluations") == [], \
        "reading the review writes nothing"

    status, body = r.http("POST", f"/pilot/monthly-plans/{r.plan.focus_plan_id}"
                          "/closing-evaluation")
    assert status == 200 and body["closing_evaluation"]["proposed_step_key"] \
        == "step_4"
    _s, review = _review(r)
    draft = review["successor_draft"]
    assert review["incumbent"]["developmental"]["closing_evaluation"][
        "status"] == "recorded"
    assert draft["placement_allowed"] is True
    assert draft["proposal"] == {"step_key": "step_4",
                                 "wording": LADDER.by_step_key("step_4").wording,
                                 "basis": "closing_evaluation"}
    r.recal.place(r.provider, succ.focus_plan_id, "step_4")
    _s, review = _review(r)
    assert review["successor_draft"]["activation_ready"] is True
    assert review["successor_draft"]["placement"]["step_key"] == "step_4"
    assert review["incumbent"]["renewal_status"] == "successor_draft_ready"


def test_nothing_of_renewal_reaches_a_caregiver(monkeypatch):
    r = _through_final_week(monkeypatch, final=_final(TOO_EASY))
    succ = _draft(r)
    r.clock.set(RENEWAL)
    assert _review(r, token="cg")[0] == 403
    assert r.http("POST", f"/pilot/monthly-plans/{r.plan.focus_plan_id}"
                  "/closing-evaluation", token="cg")[0] == 403
    assert r.http("POST", f"/pilot/monthly-plans/{r.plan.focus_plan_id}"
                  "/closing-evaluation", token="pr2")[0] == 403
    assert _rows(r, "pilot_developmental_closing_evaluations") == []
    _renew(r, succ, "step_4")
    banned = ("plan_review", "closing", "renewal", "proposal", "node1:",
              "ldr1:", "dcev_", "dmov_", "step_", "review_items", "evaluation")
    for path in (f"/pilot/children/{CHILD}/this-week",
                 f"/pilot/children/{CHILD}/goals",
                 f"/pilot/children/{CHILD}/monthly-plan",
                 f"/pilot/children/{CHILD}/bridge-baseline",
                 "/pilot/me", "/pilot/me/children"):
        status, body = r.http("GET", path, token="cg")
        assert status == 200, path
        text = json.dumps(body)
        for b in banned:
            assert b not in text, (path, b)
