"""Therapist exception / safety workflow — Slice 1.

Dependency-pure, over the SAME `Recal` world the P0-B2a suite uses: the real
reviewed bank, the real five-node ladder artifact, real F-B v2 generation and
verbatim approval, the real Week 1 / adaptive release path and the real
caregiver observation path. A NEW fictional child per test.

Founder decisions under test:
  1. a PENDING review item stops automatic developmental movement; weekly
     release continues at the current step;
  2. no `adjust_step` — the only resolution is `keep_current_step`;
  3. a mid-plan goal revision that would stall weekly care is refused.
"""

from __future__ import annotations

import json

import pytest

from pilot_backend.domain.developmental_ladder import (
    REVIEW_RESOLUTION_RULE_VERSION,
    DevelopmentalReviewResolution,
    LadderError,
    MovementOutcome,
    MovementReason,
    ReviewResolutionAction,
    developmental_review_resolution_id,
)
from pilot_backend.domain.goals import GoalKind, GoalRef
from pilot_backend.domain.observation import Difficulty
from pilot_backend.goals.errors import GoalRevisionDeferred
from pilot_backend.integration.developmental_recalibration import (
    ReviewResolutionRefused,
)
from pilot_backend.integration.week_one_release import ClinicalBoundaryRefused

from .test_p0b2a_developmental_recalibration import (
    CHILD,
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
AFTER_PERIOD = "2026-12-16"    # the Nov 17 plan's 28-day period has ended
RESOLVE = {"action": "keep_current_step"}


def _route(movement_id):
    return f"/pilot/developmental-reviews/{movement_id}/resolution"


def _sync_goal_clock(r):
    """The World's goal service runs on its own fixed October clock. The
    revision guard reads governance at the goal service's 'now', so align it
    with the release clock the rest of the world uses."""
    r.goals._now = r.clock


def _pending_world(monkeypatch, start="step_3"):
    """Week 1 -> 'wasn't ready' twice -> Week 2 released with a PENDING
    review item (the step stays put)."""
    r = Recal(monkeypatch, start=start)
    r.twice(r.week_one, **NOT_READY)
    r.w2 = r.release(W2)
    r.item = r.movement(r.w2)
    assert r.item.outcome is MovementOutcome.REQUIRES_CLINICIAN_REVIEW
    assert r.item.reason is MovementReason.WASNT_READY
    return r


def _items(r, plan_index=0):
    return r.recal.start_view(r.provider, CHILD)["placements"][plan_index][
        "review_items"]


def _rows(r, collection):
    return [d for _i, d in r.repos.store.list_all(collection)]


def _events(r, action):
    return [d for d in _rows(r, "pilot_audit_events")
            if d.get("action") == action]


# ===========================================================================
# 0. The hazard this slice closes — and the December safety rule
# ===========================================================================


def test_hazard_a_mid_plan_goal_revision_stalls_the_next_adaptive_week(
        monkeypatch):
    """Pinned at 888188d (commit bb3691a) through the service. The service now
    refuses that write, so the hazardous STATE is reproduced directly — a new
    current version on a goal in active weekly care — to keep proving WHY the
    guard exists: the next adaptive week refuses on the goal-invariant proof.
    Unplaced (P0-B1) plans are affected too."""
    from pilot_backend.domain.goals import EditType, GoalVersion
    from pilot_backend.domain.roles import ActorRole

    r = Recal(monkeypatch)
    goal = r.repos.clinical_goals.get_by_id(r.goal.ref.goal_id)
    previous = r.repos.goal_versions.get_by_id(goal.current_version_id)
    version = GoalVersion.create(
        r.goal.ref, previous.version_number + 1,
        "Help {child} use new words during play.", EditType.MODIFIED,
        actor_id="prov_fixture", actor_role=ActorRole.PROVIDER,
        reason="bypassed guard", supersedes_version_id=previous.version_id,
        now=r.clock())
    r.repos.goal_versions.append(version)
    r.repos.clinical_goals.update(goal.with_current_version(
        version.version_id, now=r.clock()))
    with pytest.raises(ClinicalBoundaryRefused):
        r.release(W2)


def test_a_mid_plan_goal_revision_is_refused_and_care_continues(monkeypatch):
    r = Recal(monkeypatch, start="step_3")
    _sync_goal_clock(r)
    versions_before = _rows(r, "pilot_goal_versions")
    with pytest.raises(GoalRevisionDeferred):
        r.goals.revise_goal(r.provider, r.goal.ref, "Help {child} say more.",
                            reason="clinician update")
    # Over HTTP: the constant refusal, and nothing written.
    status, _ = r.http("POST", f"/pilot/goals/clinical/{r.goal.ref.goal_id}"
                       "/revisions", body={"text": "Help {child} say more.",
                                           "edit_type": "modified",
                                           "reason": "clinician update"})
    assert status == 403
    assert _rows(r, "pilot_goal_versions") == versions_before
    # Weekly care continues under the approved goal.
    w2 = r.release(W2)
    assert w2.created is True and w2.released_at


def test_a_revision_before_weekly_care_begins_is_still_allowed(monkeypatch):
    r = Recal(monkeypatch, start="step_3", release=False)   # DRAFT plan
    _sync_goal_clock(r)
    v = r.goals.revise_goal(r.provider, r.goal.ref, "Help {child} say more.",
                            reason="before activation")
    assert v.version_number == 2


def test_renewal_reopens_revision_and_pending_items_must_be_resolved_first(
        monkeypatch):
    """Renewal is the place a goal changes: once the incumbent can release no
    more weeks a revision is allowed, and the successor snapshots the NEW
    wording. Renewal Slice 1: a PENDING item on the incumbent now BLOCKS the
    successor's activation — it is resolved in the renewal window (the plan
    is still ACTIVE), never silently closed by the renewal."""
    from pilot_backend.goals.errors import SuccessorActivationBlocked

    r = _pending_world(monkeypatch)
    _sync_goal_clock(r)
    r.clock.set(AFTER_PERIOD)
    v = r.goals.revise_goal(r.provider, r.goal.ref,
                            "Help {child} combine words at snack time.",
                            reason="renewal")
    assert v.version_number == 2

    successor = r.plans.create_plan(r.provider, CHILD, "2026-12", TZ)
    r.plans.allocate_goal(r.provider, successor.focus_plan_id, r.goal.ref,
                          priority_rank=1)
    with pytest.raises(SuccessorActivationBlocked) as refused:
        r.plans.activate_plan(r.provider, successor.focus_plan_id)
    assert refused.value.code == "pending_reviews"
    # Resolved in the renewal window, then the end-of-plan judgement, then the
    # clinician's step, then activation.
    r.recal.resolve_review(r.provider, r.item.movement_id, "keep_current_step")
    r.recal.record_closing_evaluation(r.provider, r.plan.focus_plan_id)
    r.recal.place(r.provider, successor.focus_plan_id, "step_3")
    r.plans.activate_plan(r.provider, successor.focus_plan_id)
    week = r.service.release_week_one(
        r.provider, CHILD, family_declared_capacity=3, cycle_month="2026-12",
        local_date=AFTER_PERIOD)
    snap = r.repos.weekly_plan_snapshots.list_for_cycle(week.cycle_id)[0]
    assert snap.document()["goals"][0]["goal_version_id"] == v.version_id

    old = [p for p in r.recal.start_view(r.provider, CHILD)["placements"]
           if p["focus_plan_id"] == r.plan.focus_plan_id][0]
    assert [i["status"] for i in old["review_items"]] == ["resolved"], \
        "no item closed without a clinical decision"


# ===========================================================================
# 1. The pending-review hold (Decision 1)
# ===========================================================================


def test_a_pending_review_holds_a_move_that_would_otherwise_happen(
        monkeypatch):
    r = _pending_world(monkeypatch)
    w2_before = r.snapshot_doc(r.w2)
    r.twice(r.w2, days=(W2, "2026-11-25"), **TOO_EASY)  # WOULD move B2 -> B3
    w3 = r.release(W3)

    m = r.movement(w3)
    assert m.outcome is MovementOutcome.NO_MOVE
    assert m.reason is MovementReason.AWAITING_CLINICIAN_REVIEW
    assert m.direction == "up", "the held direction is kept for provenance"
    assert m.node_before_index == m.node_after_index == 2
    assert r.recal.current_node(r.placement, None).step_key == "step_3"
    assert w3.created is True and w3.released_at, "the week still releases"
    assert r.placed(w3) <= pool("step_3"), "the current step's own pool"
    assert len(r.placed(w3)) == 3
    # Nothing from the held week is consumed as a successful move.
    assert r.recal.consumed_evidence(r.placement, excluding_cycle_id="") == ()
    # The older item is still pending, untouched; Week 2 is immutable.
    (item,) = _items(r)
    assert item["status"] == "pending" and item["held_week_count"] == 1
    assert r.snapshot_doc(r.w2) == w2_before
    assert _rows(r, "pilot_developmental_review_resolutions") == []


def test_the_hold_never_skips_and_still_varies_activities(monkeypatch):
    """P0-B1 same-step variation continues: a disengaged activity is swapped
    for a different theme while the step stays put."""
    from pilot_backend.domain.adaptation_decision import AdaptationBranch
    from .test_p0b2a_developmental_recalibration import DIDNT

    r = _pending_world(monkeypatch)
    r.twice(r.w2, days=(W2, "2026-11-25"), **DIDNT)
    w3 = r.release(W3)
    m = r.movement(w3)
    assert m.reason is MovementReason.DISENGAGEMENT_SAME_NODE
    decision = r.repos.adaptation_decisions.find_for_cycle(w3.cycle_id)
    assert AdaptationBranch.CHANGE_THEME in decision.branches
    assert r.placed(w3) <= pool("step_3")


def test_a_new_exception_while_pending_is_its_own_review_item(monkeypatch):
    r = _pending_world(monkeypatch)
    r.twice(r.w2, days=(W2, "2026-11-25"), **NOT_READY)
    w3 = r.release(W3)
    assert r.movement(w3).outcome is MovementOutcome.REQUIRES_CLINICIAN_REVIEW
    assert [i["status"] for i in _items(r)] == ["pending", "pending"]


def test_resolving_resumes_automatic_movement(monkeypatch):
    r = _pending_world(monkeypatch)
    r.twice(r.w2, days=(W2, "2026-11-25"), **TOO_EASY)
    w3 = r.release(W3)
    assert r.movement(w3).reason is MovementReason.AWAITING_CLINICIAN_REVIEW

    node_before = r.recal.current_node(r.placement, None)
    movements_before = json.dumps(r.movement_docs(), sort_keys=True,
                                  default=str)
    resolution = r.recal.resolve_review(r.provider, r.item.movement_id,
                                        "keep_current_step")
    # Resolving changes NOTHING about the step or any stored movement.
    assert r.recal.current_node(r.placement, None) == node_before
    assert json.dumps(r.movement_docs(), sort_keys=True,
                      default=str) == movements_before
    assert (resolution.step_before_index, resolution.step_after_index) == (2, 2)

    # The next week with valid evidence moves exactly one step again.
    r.twice(w3, days=(W3, "2026-12-01"), **TOO_EASY)
    w4 = r.release(W4)
    m = r.movement(w4)
    assert m.outcome is MovementOutcome.MOVED
    assert (m.node_before_index, m.node_after_index) == (2, 3)
    assert r.placed(w4) <= pool("step_4")
    # The held week's evidence was never consumed; only W3's was used now.
    held = r.movement(w3)
    assert not set(held.evidence_event_ids) & set(m.evidence_event_ids)


W5 = "2026-12-14"


@pytest.mark.parametrize("first", ["A", "B"], ids=["older-first", "newer-first"])
def test_automatic_movement_needs_zero_pending_items_on_the_plan(monkeypatch,
                                                                  first):
    """INVARIANT: automatic developmental movement is allowed only when there
    are ZERO pending review items on the active plan. Resolving one of two
    is not enough; each week's evidence is its own and is never reused.

    TEST-TIME SETTING: the founder's sequence needs FIVE weekly releases in
    ONE plan (Week 1, A, B, held, move) and a real 28-day clinical period
    holds at most four. The period is lengthened to 35 days for THIS test
    only, before the plan is activated; the hold rule does not read the
    period at all, so the invariant proven here is the production one."""
    from pilot_backend.domain import clinical_period
    monkeypatch.setattr(clinical_period, "CLINICAL_PERIOD_DAYS", 35)
    r = _pending_world(monkeypatch)                     # W2 -> item A pending
    a = r.item
    r.twice(r.w2, days=(W2, "2026-11-25"), **NOT_READY)
    w3 = r.release(W3)                                  # item B, while A pending
    b = r.movement(w3)
    assert b.outcome is MovementOutcome.REQUIRES_CLINICIAN_REVIEW
    assert [i["status"] for i in _items(r)] == ["pending", "pending"]

    # Resolve ONLY one of them — the older (founder's order) or the newer.
    done, left = (a, b) if first == "A" else (b, a)
    r.recal.resolve_review(r.provider, done.movement_id, "keep_current_step")
    by_id = {i["movement_id"]: i["status"] for i in _items(r)}
    assert by_id == {done.movement_id: "resolved", left.movement_id: "pending"}

    # Clean evidence that would ordinarily move B2 -> B3 (an enabled move).
    r.twice(w3, days=(W3, "2026-12-01"), **TOO_EASY)
    w4 = r.release(W4)
    held = r.movement(w4)
    assert held.outcome is MovementOutcome.NO_MOVE
    assert held.reason is MovementReason.AWAITING_CLINICIAN_REVIEW
    assert held.node_before_index == held.node_after_index == 2
    assert r.recal.current_node(r.placement, None).step_key == "step_3"
    assert w4.created is True and w4.released_at, "weekly release continues"
    assert r.placed(w4) <= pool("step_3")
    by_id = {i["movement_id"]: i for i in _items(r)}
    assert by_id[left.movement_id]["status"] == "pending"
    assert by_id[left.movement_id]["held_week_count"] >= 1

    # Resolve the other one: now ZERO pending.
    r.recal.resolve_review(r.provider, left.movement_id, "keep_current_step")
    assert {i["status"] for i in _items(r)} == {"resolved"}

    # A LATER week with NEW valid evidence moves exactly one adjacent step.
    r.twice(w4, days=(W4, "2026-12-08"), **TOO_EASY)
    w5 = r.release(W5)
    moved = r.movement(w5)
    assert moved.outcome is MovementOutcome.MOVED
    assert (moved.node_before_index, moved.node_after_index) == (2, 3)
    assert r.placed(w5) <= pool("step_4")
    # Only W4's own observations; nothing from the held week was reused.
    assert not set(moved.evidence_event_ids) & set(held.evidence_event_ids)
    w4_events = {e.event_id for e in r.repos.observation_events.list_for_cycle(
        w4.cycle_id)}
    assert set(moved.evidence_event_ids) <= w4_events
    assert len([d for d in r.movement_docs() if d["outcome"] == "moved"]) == 1


def test_resolving_a_directional_item_never_takes_that_direction(monkeypatch):
    """`keep_current_step` on an item that POINTED somewhere (here: too hard at
    Bridge 2, pointing down to a step that is not automatic) keeps the step —
    now and for the next week's pool."""
    r = Recal(monkeypatch, start="step_3")
    r.twice(r.week_one, **TOO_HARD)
    w2 = r.release(W2)
    item = r.movement(w2)
    assert (item.reason, item.direction) == (
        MovementReason.TRANSITION_NOT_ENABLED, "down")
    r.recal.resolve_review(r.provider, item.movement_id, "keep_current_step")
    assert r.recal.current_node(r.placement, None).step_key == "step_3"
    w3 = r.release(W3)                                   # no new signal
    assert r.movement(w3).reason is MovementReason.NO_TRIGGER
    assert r.movement(w3).node_after_index == 2
    assert r.placed(w3) <= pool("step_3")


def test_a_week_that_resumes_after_a_resolution_keeps_its_original_hold(
        monkeypatch):
    """The hold is decided as of the in-progress week's creation, so an
    interrupted release that is retried after the clinician resolved still
    verifies and reuses its committed records."""
    r = _pending_world(monkeypatch)
    r.twice(r.w2, days=(W2, "2026-11-25"), **TOO_EASY)
    real = r.weekly.capture_snapshot

    def boom(*a, **k):
        raise RuntimeError("interrupted before the snapshot")

    r.weekly.capture_snapshot = boom
    with pytest.raises(RuntimeError):
        r.release(W3)
    r.weekly.capture_snapshot = real
    (held,) = [d for d in r.movement_docs()
               if d["reason"] == "awaiting_clinician_review"]
    r.clock.set("2026-12-01")
    r.recal.resolve_review(r.provider, r.item.movement_id, "keep_current_step")
    w3 = r.release(W3)
    assert w3.created is True and w3.released_at
    assert r.movement(w3).reason is MovementReason.AWAITING_CLINICIAN_REVIEW
    assert [d for d in r.movement_docs()
            if d["reason"] == "awaiting_clinician_review"] == [held]


def test_an_unplaced_plan_has_no_hold_no_items_and_no_resolutions(
        monkeypatch):
    r = Recal(monkeypatch)                       # P0-B1 only, never placed
    r.twice(r.week_one, **NOT_READY)
    w2 = r.release(W2)
    assert w2.created is True
    assert r.movement_docs() == []
    assert _rows(r, "pilot_developmental_review_resolutions") == []


# ===========================================================================
# 2. Resolution
# ===========================================================================


def test_the_managing_clinician_resolves_once_with_one_audit_event(
        monkeypatch):
    r = _pending_world(monkeypatch)
    status, body = r.http("POST", _route(r.item.movement_id), body=RESOLVE)
    assert status == 200, body
    assert body["resolution"] == {
        "movement_id": r.item.movement_id, "status": "resolved",
        "action": "keep_current_step",
        "resolved_at": body["resolution"]["resolved_at"]}
    (stored,) = _rows(r, "pilot_developmental_review_resolutions")
    assert stored["resolution_id"] == developmental_review_resolution_id(
        r.item.movement_id)
    assert stored["action"] == "keep_current_step"
    assert stored["review_reason"] == "wasnt_ready"
    assert stored["step_before_ref"] == stored["step_after_ref"] == \
        LADDER.by_step_key("step_3").node_ref
    assert stored["rule_version"] == REVIEW_RESOLUTION_RULE_VERSION
    (event,) = _events(r, "developmental_review_resolved")
    md = event["metadata"]
    assert md["resolution_id"] == stored["resolution_id"]
    assert md["movement_id"] == r.item.movement_id
    assert md["cycle_id"] == r.w2.cycle_id
    assert md["focus_plan_id"] == r.plan.focus_plan_id
    assert md["review_reason"] == "wasnt_ready"
    assert md["resolution_action"] == "keep_current_step"
    assert md["step_before_index"] == md["step_after_index"] == "2"
    assert not set(md) & {"evidence_event_ids", "note", "activity_title"}

    # An identical replay returns the SAME record and writes nothing more.
    again = r.http("POST", _route(r.item.movement_id), body=RESOLVE)
    assert again[0] == 200
    assert again[1]["resolution"]["resolved_at"] == \
        body["resolution"]["resolved_at"]
    assert len(_rows(r, "pilot_developmental_review_resolutions")) == 1
    assert len(_events(r, "developmental_review_resolved")) == 1


def test_a_conflicting_second_resolution_is_refused(monkeypatch):
    r = _pending_world(monkeypatch)
    r.recal.resolve_review(r.provider, r.item.movement_id, "keep_current_step")
    stored = _rows(r, "pilot_developmental_review_resolutions")
    for body in ({"action": "adjust_step"}, {"action": "dismiss"},
                 {"action": "keep_current_step", "step_key": "step_4"}):
        assert r.http("POST", _route(r.item.movement_id), body=body)[0] == 403
    assert _rows(r, "pilot_developmental_review_resolutions") == stored
    assert len(_events(r, "developmental_review_resolved")) == 1


def test_who_may_resolve(monkeypatch):
    r = _pending_world(monkeypatch)
    route = _route(r.item.movement_id)
    assert r.http("POST", route, token="cg", body=RESOLVE)[0] == 403
    assert r.http("POST", route, token="pr2", body=RESOLVE)[0] == 403
    assert r.http("POST", route, token="nobody", body=RESOLVE)[0] in (401, 403)
    assert _rows(r, "pilot_developmental_review_resolutions") == []
    assert r.http("POST", route, body=RESOLVE)[0] == 200


def test_what_may_be_resolved(monkeypatch):
    r = Recal(monkeypatch, start="step_3")
    r.twice(r.week_one, **TOO_EASY)
    moved = r.movement(r.release(W2))
    assert moved.outcome is MovementOutcome.MOVED
    for movement_id in (moved.movement_id, "dmov_" + "0" * 32, "nope",
                        r.plan.focus_plan_id):
        assert r.http("POST", _route(movement_id), body=RESOLVE)[0] == 403
        with pytest.raises(ReviewResolutionRefused):
            r.recal.resolve_review(r.provider, movement_id,
                                   "keep_current_step")
    assert _rows(r, "pilot_developmental_review_resolutions") == []


def test_a_resolution_on_a_closed_plan_is_refused(monkeypatch):
    r = _pending_world(monkeypatch)
    r.plans.close_plan(r.provider, r.plan.focus_plan_id)
    assert r.http("POST", _route(r.item.movement_id), body=RESOLVE)[0] == 403
    assert _rows(r, "pilot_developmental_review_resolutions") == []
    assert [i["status"] for i in _items(r)] == ["closed_by_plan_renewal"]


def test_the_resolution_record_cannot_describe_a_move():
    with pytest.raises(LadderError):
        DevelopmentalReviewResolution(
            resolution_id=developmental_review_resolution_id("dmov_x"),
            movement_id="dmov_x", child_id="c", focus_plan_id="p",
            placement_id="dplc_x", to_cycle_id="w",
            review_reason=MovementReason.WASNT_READY, attempted_direction="",
            action=ReviewResolutionAction.KEEP_CURRENT_STEP,
            step_before_ref="node1:a", step_before_index=2,
            step_after_ref="node1:b", step_after_index=3,
            resolved_by_actor_id="prov_x")
    with pytest.raises(LadderError):   # only review reasons can be resolved
        DevelopmentalReviewResolution(
            resolution_id=developmental_review_resolution_id("dmov_x"),
            movement_id="dmov_x", child_id="c", focus_plan_id="p",
            placement_id="dplc_x", to_cycle_id="w",
            review_reason=MovementReason.REPEATED_TOO_EASY,
            attempted_direction="up",
            action=ReviewResolutionAction.KEEP_CURRENT_STEP,
            step_before_ref="node1:a", step_before_index=2,
            step_after_ref="node1:a", step_after_index=2,
            resolved_by_actor_id="prov_x")
    assert [a.value for a in ReviewResolutionAction] == ["keep_current_step"]


# ===========================================================================
# 3. The provider review-item read model
# ===========================================================================


def test_a_pending_item_reads_in_plain_structured_terms(monkeypatch):
    r = _pending_world(monkeypatch)
    (item,) = _items(r)
    # The P0-B2a contract keys are all still present.
    for key in ("movement_id", "cycle_id", "current_step_key", "reason",
                "attempted_direction", "evidence_event_ids"):
        assert key in item, key
    assert item["status"] == "pending" and item["resolution"] is None
    assert item["week"] == {"starts_on": "2026-11-23", "ends_on": "2026-11-29"}
    assert item["source_week"] == {"starts_on": W1, "ends_on": "2026-11-22"}
    assert item["current_step_wording"] == \
        "Uses more single words for needs, objects, actions"
    assert item["attempted_step_wording"] is None      # wasnt_ready has none
    assert item["held_week_count"] == 0
    rows = item["evidence"]
    assert len(rows) == 2
    title = sorted(r.refs(r.week_one))[0]
    for row in rows:
        assert set(row) == {"local_date", "activity_title", "attempt",
                            "difficulty", "enjoyment", "corrected_later"}
        assert row["activity_title"] == title
        assert row["attempt"] == "wasnt_ready_yet"
        assert row["corrected_later"] is False
    assert [r_["local_date"] for r_ in rows] == [W1, "2026-11-18"]


def test_a_direction_item_names_the_step_it_pointed_to(monkeypatch):
    r = Recal(monkeypatch, start="step_2")        # B1 up is not automatic
    r.twice(r.week_one, **TOO_EASY)
    r.release(W2)
    (item,) = _items(r)
    assert item["reason"] == "transition_not_enabled"
    assert item["attempted_direction"] == "up"
    assert item["attempted_step_wording"] == \
        LADDER.by_step_key("step_3").wording
    assert {row["difficulty"] for row in item["evidence"]} == {"too_easy"}


def test_a_resolved_item_carries_its_resolution(monkeypatch):
    r = _pending_world(monkeypatch)
    r.recal.resolve_review(r.provider, r.item.movement_id, "keep_current_step")
    (item,) = _items(r)
    assert item["status"] == "resolved"
    res = item["resolution"]
    assert res["action"] == "keep_current_step" and res["resolved_at"]
    assert set(res) == {"action", "resolved_at", "resolved_by_display_name"}


def test_a_later_correction_is_never_shown_as_current_evidence(monkeypatch):
    """The movement used two CURRENT ratings. If the family later corrects
    one, the item still shows exactly what the rule used, flagged."""
    r = Recal(monkeypatch, start="step_2")
    title = sorted(r.refs(r.week_one))[0]
    first = r.observe(r.week_one, title, W1, **TOO_EASY)
    r.observe(r.week_one, title, "2026-11-18", **TOO_EASY)
    r.release(W2)
    r.observe(r.week_one, title, W1, difficulty=Difficulty.JUST_RIGHT,
              supersedes=first)
    (item,) = _items(r)
    flags = {row["local_date"]: row["corrected_later"]
             for row in item["evidence"]}
    assert flags == {W1: True, "2026-11-18": False}


# ===========================================================================
# 4. Privacy — nothing of this reaches a caregiver
# ===========================================================================


CAREGIVER_BANNED = ("review_items", "resolution", "awaiting_clinician_review",
                    "pending", "closed_by_plan_renewal", "wasnt_ready\"",
                    "node1:", "ldr1:", "dmov_", "drsl_", "step_", "held_week",
                    "evidence")


def test_caregiver_responses_carry_no_review_or_resolution(monkeypatch):
    r = _pending_world(monkeypatch)
    r.recal.resolve_review(r.provider, r.item.movement_id, "keep_current_step")
    for path in (f"/pilot/children/{CHILD}/this-week",
                 f"/pilot/children/{CHILD}/goals",
                 f"/pilot/children/{CHILD}/monthly-plan",
                 f"/pilot/children/{CHILD}/bridge-baseline",
                 "/pilot/me", "/pilot/me/children"):
        status, body = r.http("GET", path, token="cg")
        assert status == 200, (path, body)
        text = json.dumps(body)
        for banned in CAREGIVER_BANNED:
            assert banned not in text, (path, banned)
    assert r.http("GET", f"/pilot/children/{CHILD}/developmental-start",
                  token="cg")[0] == 403
    assert r.http("POST", _route(r.item.movement_id), token="cg",
                  body=RESOLVE)[0] == 403


def test_the_audit_trail_carries_no_caregiver_content(monkeypatch):
    r = _pending_world(monkeypatch)
    r.recal.resolve_review(r.provider, r.item.movement_id, "keep_current_step")
    (event,) = _events(r, "developmental_review_resolved")
    text = json.dumps(event, default=str)
    for banned in ("wasnt_ready_yet", "too_easy", W1, "2026-11-18",
                   sorted(r.refs(r.week_one))[0]):
        assert banned not in text, banned
