"""pilot_backend/integration/renewal.py — Renewal Slice 1 activation rules.

The 28-day clinician review and successor renewal (December Pilot). This
module answers ONE question for `MonthlyPlanService.activate_plan` and for the
provider plan review: what still blocks activating this successor draft?

It reads repositories only (no principal, no network) so the SAME rules hold
for the HTTP route and for any direct service caller. Every rule is a
monotonic fact once renewal is open — the incumbent can release nothing
more, so no new review item can appear; resolutions, closing evaluations
and placements are create-only — which is why checking before the
activation transaction cannot be raced into a weaker state.

Blocker codes (machine-readable; Therapist Dev maps them to words):

    renewal_not_open            the incumbent still governs a week
    pending_reviews             the incumbent has unresolved review items
    goal_not_allocated          the successor has no active goal allocation
    goal_not_current            an allocated goal is not active / has no version
    closing_evaluation_missing  the placed incumbent's final week is unjudged
    placement_missing           the child is on the developmental pathway
    placement_stale             not built on the incumbent's closing proposal
    placement_goal_mismatch     the placement's goal is not allocated here
    placement_invalid           envelope/ladder mismatch or step not selectable

A child that never had a developmental placement keeps P0-B1 behaviour: no
placement is ever required of it.
"""

from __future__ import annotations

from datetime import datetime
from typing import List, Optional, Sequence

from ..domain.developmental_ladder import MovementOutcome
from ..domain.goals import GoalKind, GoalStatus
from ..domain.monthly_plan import MonthlyPlanState
from .governing_plan import release_horizon

#: "The caller did not pass a ladder" — distinct from "no ladder is configured"
#: (None), which fails closed for a child on the developmental pathway.
UNSET = object()

ORDER = ("renewal_not_open", "pending_reviews", "goal_not_allocated",
         "goal_not_current", "closing_evaluation_missing",
         "placement_missing", "placement_stale", "placement_goal_mismatch",
         "placement_invalid")


def pending_review_count(repos, placement) -> int:
    """Unresolved review items of a placed plan, across every week."""
    return sum(
        1 for m in repos.developmental_movements.list_for_placement(
            placement.placement_id)
        if m.outcome is MovementOutcome.REQUIRES_CLINICIAN_REVIEW
        and repos.developmental_review_resolutions.find_for_movement(
            m.movement_id) is None)


def activated_placements(repos, child_id: str, *, excluding_plan_id: str):
    """Placements of plans a clinician ACTIVATED, oldest first."""
    rows = []
    for p in repos.developmental_placements.list_for_child(child_id):
        if p.focus_plan_id == excluding_plan_id:
            continue
        if repos.focus_plans.get_by_id(p.focus_plan_id).activated_at is not None:
            rows.append(p)
    return rows


def _goal(repos, allocation):
    try:
        if allocation.goal_kind is GoalKind.CLINICAL:
            return repos.clinical_goals.get_by_id(allocation.goal_id)
        return repos.caregiver_goals.get_by_id(allocation.goal_id)
    except Exception:  # noqa: BLE001 - an unreadable goal is not current
        return None


def successor_blockers(repos, plan, others: Sequence, *, now: datetime,
                       ladder=UNSET) -> List[str]:
    """Every rule the successor draft `plan` still fails. [] = may activate.

    `others` are the child's OTHER active plans (the incumbent, normally one).
    """
    codes = set()

    allocations = repos.goal_allocations.list_for_plan(plan.focus_plan_id)
    if not allocations:
        codes.add("goal_not_allocated")
    for allocation in allocations:
        goal = _goal(repos, allocation)
        if goal is None or goal.status is not GoalStatus.ACTIVE or \
                not (goal.current_version_id or "").strip():
            codes.add("goal_not_current")

    for other in others:
        horizon = release_horizon(
            other, repos.weekly_cycles.list_for_plan(other.focus_plan_id),
            now=now)
        if not horizon.renewal_open:
            codes.add("renewal_not_open")
        placed = repos.developmental_placements.find_for_plan(
            other.focus_plan_id)
        if placed is not None and pending_review_count(repos, placed):
            codes.add("pending_reviews")

    previous_rows = activated_placements(repos, plan.child_id,
                                         excluding_plan_id=plan.focus_plan_id)
    mine = repos.developmental_placements.find_for_plan(plan.focus_plan_id)
    if previous_rows or mine is not None:
        previous = previous_rows[-1] if previous_rows else None
        evaluation = None
        if previous is not None:
            evaluation = repos.developmental_closing_evaluations \
                .find_for_placement(previous.placement_id)
            prev_plan = repos.focus_plans.get_by_id(previous.focus_plan_id)
            if evaluation is None and \
                    prev_plan.state is MonthlyPlanState.ACTIVE:
                codes.add("closing_evaluation_missing")
        if mine is None:
            codes.add("placement_missing")
        else:
            if previous is not None and (
                    mine.previous_placement_id != previous.placement_id
                    or (evaluation is not None and (
                        mine.proposed_node_ref != evaluation.proposed_step_ref
                        or mine.created_at < evaluation.evaluated_at))):
                codes.add("placement_stale")
            allocated = {a.goal_id for a in allocations}
            if mine.goal_id not in allocated:
                codes.add("placement_goal_mismatch")
            if ladder is not UNSET:
                if ladder is None or mine.ladder_ref != ladder.ladder_ref or \
                        tuple(mine.envelope_node_refs) != ladder.node_refs or \
                        not ladder.node(mine.starting_node_ref).has_reviewed_pool:
                    codes.add("placement_invalid")
    return [c for c in ORDER if c in codes]


def first_activation_blocker(repos, plan, others, *, now: datetime,
                             ladder=UNSET) -> Optional[str]:
    """The renewal blocker activation refuses on (governance timing and the
    timezone are refused earlier by `activate_plan` itself)."""
    codes = [c for c in successor_blockers(repos, plan, others, now=now,
                                           ladder=ladder)
             if c not in ("renewal_not_open", "goal_not_allocated")]
    return codes[0] if codes else None


# ---------------------------------------------------------------------------
# The provider-only plan review (one read for the whole renewal workflow)
# ---------------------------------------------------------------------------

RENEWAL_NOT_DUE = "not_due"
RENEWAL_DUE_THIS_WEEK = "due_this_week"
RENEWAL_DUE_NOW = "due_now"
RENEWAL_SUCCESSOR_READY = "successor_draft_ready"


class PlanReview:
    """`GET /pilot/children/{child}/plan-review` — provider only.

    Everything Therapist Dev needs to render and RESUME renewal: the governing
    plan's summary and horizon, the closing evaluation, and any successor
    draft (drafts have no other read, which is why a prepared successor used
    to disappear on reload). Categories and counts only; superseded feedback
    is excluded and no caregiver text exists to include. Ids are machine
    handles for actions and are never rendered.
    """

    def __init__(self, *, repos, recal, ladder, now) -> None:
        self._repos = repos
        self._recal = recal
        self._ladder = ladder
        self._now = now

    # -- entry -----------------------------------------------------------------

    def review(self, principal, child_id: str) -> dict:
        self._recal._require_provider(principal, child_id)
        plans = self._repos.focus_plans.list_for_child(child_id)
        active = sorted((p for p in plans if p.state is MonthlyPlanState.ACTIVE),
                        key=lambda p: p.activated_at)
        incumbent = active[-1] if active else None
        drafts = [p for p in plans if p.state is MonthlyPlanState.DRAFT
                  and not self._repos.weekly_cycles.list_for_plan(p.focus_plan_id)
                  and (incumbent is None or p.created_at >= incumbent.activated_at)]
        draft = sorted(drafts, key=lambda p: p.created_at)[-1] if drafts else None
        draft_view = (self._draft(principal, draft, active) if draft is not None
                      else None)
        return {
            "incumbent": (self._incumbent(principal, incumbent, draft_view)
                          if incumbent is not None else None),
            "successor_draft": draft_view,
        }

    # -- the incumbent --------------------------------------------------------

    def _incumbent(self, principal, plan, draft_view) -> dict:
        from ..domain.observation import AttemptOutcome, current_observations
        horizon = self._recal.horizon(plan)
        if horizon.renewal_open:
            status = (RENEWAL_SUCCESSOR_READY
                      if draft_view and draft_view["activation_ready"]
                      else RENEWAL_DUE_NOW)
        elif horizon.in_final_week:
            status = RENEWAL_DUE_THIS_WEEK
        else:
            status = RENEWAL_NOT_DUE
        cycles = sorted(self._repos.weekly_cycles.list_for_plan(
            plan.focus_plan_id), key=lambda c: c.sequence_in_month)
        released = [c for c in cycles if c.is_released]
        weeks, all_current = [], []
        for c in released:
            events = current_observations(tuple(
                self._repos.observation_events.list_for_cycle(c.cycle_id)))
            all_current.extend(events)
            weeks.append({
                "starts_on": c.starts_on, "ends_on": c.ends_on,
                "scheduled": len({a.activity_instance_ref for a in
                                  self._repos.alignments.list_for_cycle(
                                      c.cycle_id)}),
                "observations": len(events),
                "completed": sum(1 for e in events
                                 if e.attempt_outcome is AttemptOutcome.DID_IT),
            })

        def tally(values):
            out = {}
            for v in values:
                if v:
                    out[v] = out.get(v, 0) + 1
            return out

        snapshots = {s.goal_id: s for s in self._repos.goal_snapshots
                     .list_for_plan(plan.focus_plan_id)}
        goals = []
        for allocation in self._repos.goal_allocations.list_for_plan(
                plan.focus_plan_id):
            goal = _goal(self._repos, allocation)
            frozen = snapshots.get(allocation.goal_id)
            current_id = (goal.current_version_id or "") if goal else ""
            current_text = ""
            if current_id:
                current_text = self._repos.goal_versions.get_by_id(
                    current_id).text
            goals.append({
                "goal_id": allocation.goal_id,
                "frozen_version_id": frozen.goal_version_id if frozen else None,
                "frozen_text": frozen.goal_text_at_snapshot if frozen else None,
                "current_version_id": current_id or None,
                "current_text": current_text or None,
                "revised_for_successor": bool(
                    frozen and current_id
                    and current_id != frozen.goal_version_id),
            })
        changes = 0
        for c in released:
            decision = self._repos.adaptation_decisions.find_for_cycle(
                c.cycle_id)
            if decision is not None:
                changes += sum(1 for d in decision.activity_decisions
                               if d.branch.value != "no_change")
        return {
            "focus_plan_id": plan.focus_plan_id,
            "state": plan.state.value,
            "timezone_of_record": plan.timezone_of_record,
            "period": {"starts_on": horizon.period_starts_on,
                       "ends_on": horizon.period_ends_on},
            "final_week": ({"starts_on": horizon.final_week[1],
                            "ends_on": horizon.final_week[2]}
                           if horizon.final_week else None),
            "renewal_status": status,
            "earliest_activation_date": horizon.earliest_activation_date,
            "can_release_more": horizon.can_release_more,
            "goal_revision_open": not (released and horizon.can_release_more),
            "goals": goals,
            "weeks": weeks,
            "totals": {
                "weeks_released": len(released),
                "scheduled": sum(w["scheduled"] for w in weeks),
                "observations": len(all_current),
                "practice_dates": len({e.local_date for e in all_current}),
            },
            "patterns": {
                "attempt": tally(e.attempt_outcome.value for e in all_current),
                "difficulty": tally(e.difficulty.value if e.difficulty else None
                                    for e in all_current),
                "enjoyment": tally(e.enjoyment.value if e.enjoyment else None
                                   for e in all_current),
            },
            "adaptation": {"activity_changes": changes},
            "developmental": self._developmental(principal, plan, cycles),
            "monitoring": self._monitoring(plan),
        }

    def _developmental(self, principal, plan, cycles) -> Optional[dict]:
        placement = self._repos.developmental_placements.find_for_plan(
            plan.focus_plan_id)
        if placement is None or self._ladder is None:
            return None
        ladder = self._ladder
        by_id = {c.cycle_id: c for c in cycles}
        movements = sorted(
            self._repos.developmental_movements.list_for_placement(
                placement.placement_id),
            key=lambda m: getattr(by_id.get(m.to_cycle_id),
                                  "sequence_in_month", 0))
        statuses = {"pending": 0, "resolved": 0}
        for m in movements:
            if m.outcome is MovementOutcome.REQUIRES_CLINICIAN_REVIEW:
                resolved = self._repos.developmental_review_resolutions \
                    .find_for_movement(m.movement_id) is not None
                statuses["resolved" if resolved else "pending"] += 1
        ending = self._recal.current_node(placement, None)
        return {
            "starting_step_key": ladder.node(placement.starting_node_ref).step_key,
            "starting_step_wording": ladder.node(
                placement.starting_node_ref).wording,
            "ending_step_key": ending.step_key,
            "ending_step_wording": ending.wording,
            "moves": [{
                "week_starts_on": getattr(by_id.get(m.to_cycle_id),
                                          "starts_on", None),
                "from_step_wording": ladder.node(m.node_before_ref).wording,
                "to_step_wording": ladder.node(m.node_after_ref).wording,
                "direction": m.direction,
            } for m in movements if m.moved],
            "held_weeks": sum(
                1 for m in movements
                if m.reason.value == "awaiting_clinician_review"),
            "review_items": statuses,
            "closing_evaluation": self._closing(principal, plan, placement),
        }

    def _closing(self, principal, plan, placement) -> dict:
        ladder = self._ladder
        record = self._repos.developmental_closing_evaluations \
            .find_for_placement(placement.placement_id)
        if record is not None:
            status, outcome = "recorded", record
            source_cycle_id = record.source_cycle_id
            fields = (record.outcome, record.reason, record.direction,
                      record.proposed_step_ref, record.evidence_event_ids)
        else:
            blocked = self._recal.closing_readiness(plan, placement)
            if blocked:
                return {"status": "not_ready", "blocker": blocked}
            final, evaluation = self._recal.closing_inputs(principal, plan,
                                                           placement)
            status, source_cycle_id = "ready", final.cycle_id
            fields = (evaluation.outcome, evaluation.reason,
                      evaluation.direction, evaluation.node_after_ref,
                      evaluation.evidence_event_ids)
        outcome_v, reason_v, direction, proposed_ref, evidence = fields
        source = self._repos.weekly_cycles.get_by_id(source_cycle_id)
        proposed = ladder.node(proposed_ref)
        return {
            "status": status,
            "source_week": {"starts_on": source.starts_on,
                            "ends_on": source.ends_on},
            "outcome": outcome_v.value,
            "reason": reason_v.value,
            "direction": direction or None,
            "proposed_step_key": proposed.step_key,
            "proposed_step_wording": proposed.wording,
            "evidence": self._recal.evidence_rows(source_cycle_id, evidence),
        }

    def _monitoring(self, plan) -> dict:
        episodes = self._repos.rtm_episodes.list_for_child(plan.child_id)
        periods = self._repos.rtm_periods.list_for_child(plan.child_id)
        return {"rtm_episode_present": any(e.is_open for e in episodes),
                "rtm_period_present": bool(periods)}

    # -- the successor draft --------------------------------------------------

    def _draft(self, principal, draft, active) -> dict:
        others = [p for p in active if p.focus_plan_id != draft.focus_plan_id]
        allocations = self._repos.goal_allocations.list_for_plan(
            draft.focus_plan_id)
        placement = self._repos.developmental_placements.find_for_plan(
            draft.focus_plan_id)
        previous, final_ref, evaluation = self._recal._successor_basis(
            draft.child_id, excluding_plan_id=draft.focus_plan_id)
        required = previous is not None or placement is not None
        placement_allowed = placement is None and not (
            previous is not None and final_ref is None)
        blockers = successor_blockers(self._repos, draft, others,
                                      now=self._now(), ladder=self._ladder)
        ladder = self._ladder
        proposal = None
        if ladder is not None and final_ref is not None:
            node = ladder.node(final_ref)
            proposal = {"step_key": node.step_key, "wording": node.wording,
                        "basis": ("closing_evaluation" if evaluation
                                  else "previous_plan")}
        return {
            "focus_plan_id": draft.focus_plan_id,
            "state": draft.state.value,
            "cycle_month": draft.cycle_month,
            "timezone_of_record": draft.timezone_of_record,
            "allocated_goal_ids": [a.goal_id for a in allocations],
            "placement_required": required,
            "placement_allowed": placement_allowed,
            "placement": ({
                "step_key": ladder.node(placement.starting_node_ref).step_key,
                "wording": ladder.node(placement.starting_node_ref).wording,
                "source": placement.source.value,
            } if placement is not None and ladder is not None else None),
            "proposal": proposal,
            "blockers": blockers,
            "activation_ready": not blockers,
        }


__all__ = [
    "PlanReview",
    "ORDER",
    "UNSET",
    "activated_placements",
    "first_activation_blocker",
    "pending_review_count",
    "successor_blockers",
]
