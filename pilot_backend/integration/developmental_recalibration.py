"""pilot_backend/integration/developmental_recalibration.py — P0-B2a.

P0-B2a — constrained developmental recalibration (NOT full P0-B2).

Three provider/caregiver operations around the five-node ladder, plus the
read the release composition uses to find a plan's CURRENT node:

    caregiver  baseline_questions / submit_baseline   the three bridge items
    provider   start_view                             proposal + envelope
    provider   place                                  confirm / choose a step
    release    current_node                           placement folded over
                                                      the plan's movements

## What each audience may see

The caregiver sees each bridge's own workbook wording, the prompt, and the
four answers — no step number, no node ref, no age, nothing back but "recorded".
The clinician sees the five steps in behaviour wording, which ones have
reviewed activities, which pair may move automatically, the proposal and
whether the baseline was consistent — never a card mapping, taxonomy id or
hash (`step_key` is `step_1`..`step_5`).

## Plans without a placement

Keep P0-B1 behaviour exactly. Nothing here infers or backfills a node for an
existing plan or child.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Dict, List, Optional, Sequence, Tuple

from ..domain.developmental_ladder import (
    BASELINE_PROMPT,
    P0B2A_RULE_VERSION,
    BaselineStatus,
    BridgeAnswer,
    BridgeBaselineAnswers,
    DevelopmentalLadder,
    DevelopmentalClosingEvaluation,
    DevelopmentalPlacement,
    DevelopmentalReviewResolution,
    Direction,
    LadderError,
    LadderNode,
    MovementOutcome,
    MovementReason,
    ProposalBasis,
    ReviewResolutionAction,
    StartReason,
    clinician_review_item,
    developmental_placement_id,
    evaluate_movement,
    placement_source_for,
    propose_placement,
    propose_start,
)
from ..domain.goals import GoalKind, GoalRef, GoalStatus, SuggestionStatus
from ..domain.monthly_plan import MonthlyPlanState
from ..domain.observation import current_observations
from ..domain.roles import ActorRole
from ..repository.interface import DuplicateRecord


class RecalibrationError(Exception):
    """A P0-B2a operation was refused. PHI-safe; rendered as the constant 403."""

    PHI_SAFE_MESSAGE = True


class LadderNotApplicable(RecalibrationError):
    """No single approved goal targets the ladder's anchor milestone."""


class PlacementRefused(RecalibrationError):
    """The plan cannot take (or change) a developmental placement."""


class PlacementStateMismatch(RecalibrationError):
    """A placed plan's movement history is inconsistent. Fail closed."""


class ReviewResolutionRefused(RecalibrationError):
    """A review item cannot be resolved as asked. PHI-safe constant 403."""


class ClosingEvaluationRefused(RecalibrationError):
    """Renewal Slice 1: the closing evaluation cannot be recorded (renewal not
    open, review items pending, no placement...). PHI-safe constant 403."""


#: Provider-facing review status. Derived on read, never stored: an item on a
#: plan that a renewal closed reads as `closed_by_plan_renewal` without any
#: migration write.
REVIEW_PENDING = "pending"
REVIEW_RESOLVED = "resolved"
REVIEW_CLOSED_BY_RENEWAL = "closed_by_plan_renewal"


#: Clinician-facing wording for each baseline status / reason. Plain words:
#: no ages, no node refs.
_BASELINE_TEXT = {
    StartReason.STARTS_AT_BRIDGE: "Consistent caregiver answers",
    StartReason.ALL_YES: "Consistent caregiver answers (all three: Yes)",
    StartReason.NOT_SURE: "Caregiver was not sure — please confirm a step",
    StartReason.OUT_OF_ORDER: "Answers were out of order — please confirm a step",
    StartReason.INCOMPLETE: "Answers were incomplete — please confirm a step",
    StartReason.NO_BASELINE: "No caregiver answers yet — please choose a step",
}

_REVIEW_TEXT = {
    "wasnt_ready": "Caregiver said twice the child wasn't ready — "
                   "no automatic change; please review",
    "conflicting_signals": "Mixed feedback (easier and harder, or "
                           "disengagement) — no automatic change; please review",
    "transition_not_enabled": "Feedback suggests a step change that is not "
                              "automatic yet — please review",
    "outside_envelope": "Feedback points beyond the planned steps — "
                        "please review",
    "evidence_already_used": "This feedback was already used — please review",
}


@dataclass(frozen=True)
class _LadderGoal:
    goal_id: str
    ref: GoalRef


class DevelopmentalRecalibrationService:

    def __init__(self, *, repos: Any, goals: Any, plans: Any, weekly: Any,
                 ladder: Optional[DevelopmentalLadder], now: Any = None
                 ) -> None:
        from ..domain.entities import utc_now  # noqa: WPS433

        self._repos = repos
        self._goals = goals
        self._plans = plans
        self._weekly = weekly
        self._ladder = ladder
        self._now = now or utc_now

    # -- shared ------------------------------------------------------------

    def _require_ladder(self) -> DevelopmentalLadder:
        if self._ladder is None:
            raise LadderNotApplicable("no developmental ladder is configured")
        return self._ladder

    def ladder_goal(self, principal, child_id: str) -> _LadderGoal:
        """The ONE approved, anchored goal whose anchor is the ladder's.

        P0-B2a is single-goal: a child with any OTHER releasable goal is
        refused rather than having one goal's step move another goal's week.
        """
        ladder = self._require_ladder()
        found: List[_LadderGoal] = []
        others = 0
        for goal in self._goals.list_clinical_goals(principal, child_id):
            if goal.status is not GoalStatus.ACTIVE or \
                    not (goal.current_version_id or "").strip():
                continue
            ref = GoalRef(GoalKind.CLINICAL, goal.clinical_goal_id)
            anchor = self._goals.goal_anchor(principal, ref)
            if anchor is None or not anchor.is_activity_mappable:
                continue
            if anchor.rung.rung_ref == ladder.anchor_rung_ref:
                bound = {b.family_ref for b in anchor.rung.family_bindings}
                if not set(ladder.anchor_family_refs) <= bound:
                    raise LadderNotApplicable(
                        "the goal's anchor does not bind the ladder families")
                found.append(_LadderGoal(goal.clinical_goal_id, ref))
            else:
                others += 1
        if len(found) != 1 or others:
            raise LadderNotApplicable(
                "developmental placement needs exactly one approved goal at "
                "the ladder's milestone")
        return found[0]

    # -- caregiver ---------------------------------------------------------

    def bridge_applicable(self, child_id: str) -> bool:
        """Do the bridge questions apply to this child? Deterministic.

        The child's TARGET set is the canonical anchors of its active approved
        clinical goals or, when it has none yet, of its currently OFFERED goal
        suggestions. The questions apply iff that set is exactly {the ladder's
        anchor}. Anything else — no target, an unanchored target, another
        milestone, or this milestone plus another — is not this Pilot ladder,
        and the questions are never asked. Callers authorize first.
        """
        ladder = self._ladder
        if ladder is None:
            return False
        goals = [g for g in self._repos.clinical_goals.list_for_child(child_id)
                 if g.status is GoalStatus.ACTIVE
                 and (g.current_version_id or "").strip()]
        anchors = set()
        if goals:
            for g in goals:
                anchor = self._repos.clinical_goal_anchors.find(
                    g.clinical_goal_id)
                anchors.add(anchor.rung.rung_ref if anchor else None)
        else:
            for sug in self._repos.goal_suggestions.list_for_child(child_id):
                if sug.status is not SuggestionStatus.OFFERED:
                    continue
                anchor = self._repos.suggestion_anchors.find(
                    sug.suggestion_id)
                anchors.add(anchor.rung.rung_ref if anchor else None)
        return anchors == {ladder.anchor_rung_ref}

    def baseline_questions(self, principal, child_id: str) -> Dict[str, Any]:
        ladder = self._require_ladder()
        if principal.role is not ActorRole.CAREGIVER:
            raise RecalibrationError("the bridge questions are the family's")
        self._goals._authorize(principal, child_id)
        if not self.bridge_applicable(child_id):
            # The ONLY thing a caregiver learns about a non-matching child.
            return {"applicable": False}
        latest = self._latest_answers(child_id, ladder)
        return {
            "applicable": True,
            "submitted": latest is not None,
            "prompt": BASELINE_PROMPT,
            "options": [{"value": a.value, "label": label} for a, label in (
                (BridgeAnswer.YES, "Yes"),
                (BridgeAnswer.SOMETIMES, "Sometimes"),
                (BridgeAnswer.NOT_YET, "Not yet"),
                (BridgeAnswer.NOT_SURE, "Not sure"))],
            "questions": [{"key": f"q{i}", "text": ladder.node(ref).wording}
                          for i, ref in enumerate(
                              ladder.question_node_refs, start=1)],
        }

    def submit_baseline(self, principal, child_id: str,
                        answers: Sequence[Optional[str]]
                        ) -> BridgeBaselineAnswers:
        ladder = self._require_ladder()
        if principal.role is not ActorRole.CAREGIVER:
            raise RecalibrationError("only a caregiver answers the baseline")
        self._goals._authorize(principal, child_id)
        if not self.bridge_applicable(child_id):
            raise RecalibrationError("the bridge questions do not apply")
        if len(answers) != 3:
            raise RecalibrationError("exactly three answers are expected")
        try:
            parsed = tuple(BridgeAnswer(a) if a else None for a in answers)
        except ValueError:
            raise RecalibrationError("an answer is not recognised") from None
        record = BridgeBaselineAnswers.create(
            child_id=child_id, ladder=ladder, answers=parsed,
            actor_id=principal.application_id, now=self._now())
        return self._repos.bridge_baseline_answers.create(record)

    # -- provider ----------------------------------------------------------

    def _latest_answers(self, child_id: str, ladder: DevelopmentalLadder):
        latest = self._repos.bridge_baseline_answers.latest_for_child(child_id)
        if latest is None or latest.ladder_ref != ladder.ladder_ref or \
                tuple(latest.question_node_refs) != ladder.question_node_refs:
            # Answers to a different envelope are not evidence for this one.
            return None
        return latest

    def _require_provider(self, principal, child_id: str) -> None:
        if principal.role is not ActorRole.PROVIDER:
            raise RecalibrationError("only the managing clinician places")
        self._goals._authorize(principal, child_id)
        self._goals._require_managing_clinician(principal, child_id)

    @staticmethod
    def _step(node: LadderNode) -> Dict[str, Any]:
        return {"step_key": node.step_key, "wording": node.wording,
                "has_reviewed_activities": node.has_reviewed_pool,
                "selectable": node.has_reviewed_pool}

    def start_view(self, principal, child_id: str) -> Dict[str, Any]:
        """What Therapist Dev plan setup shows. No refs, families or ages."""
        ladder = self._require_ladder()
        self._require_provider(principal, child_id)
        self.ladder_goal(principal, child_id)
        latest = self._latest_answers(child_id, ladder)
        previous, final_ref, _evaluation = self._successor_basis(
            child_id, excluding_plan_id="")
        proposal = propose_placement(
            ladder, baseline_answers=latest.parsed() if latest else None,
            previous_final_node_ref=final_ref)
        if previous is not None and final_ref is None:
            # Renewal Slice 1: a previous plan exists but its closing
            # evaluation does not yet — the proposal is the PREVIOUS PLAN's,
            # just not available. Never fall back to a stale baseline.
            from ..domain.developmental_ladder import (  # noqa: WPS433
                PlacementProposal,
            )
            proposal = PlacementProposal(ProposalBasis.PREVIOUS_PLAN, None,
                                         proposal.baseline)
        automatic = sorted({tuple(sorted((ladder.node(a).index,
                                          ladder.node(b).index)))
                            for a, b in ladder.transitions})
        placements = []
        for plan in self._plans.list_plans(principal, child_id):
            placement = self._repos.developmental_placements.find_for_plan(
                plan.focus_plan_id)
            if placement is None:
                continue
            current = self.current_node(placement, None)
            placements.append({
                "focus_plan_id": plan.focus_plan_id,
                "cycle_month": plan.cycle_month,
                "starting_step_key": ladder.node(
                    placement.starting_node_ref).step_key,
                "current_step_key": current.step_key,
                "source": placement.source.value,
                "notes": self._review_notes(placement),
                "review_items": self._review_items(placement, plan)})
        return {
            "steps": [self._step(n) for n in ladder.nodes],
            "automatic_moves": [
                {"between": [ladder.nodes[i].step_key,
                             ladder.nodes[j].step_key]}
                for i, j in automatic],
            "proposal_basis": proposal.basis.value,
            "baseline": {
                "status": proposal.baseline.status.value,
                "summary": _BASELINE_TEXT[proposal.baseline.reason],
                "answers": ([{"question": ladder.node(ref).wording,
                              "answer": ans or None}
                             for ref, ans in zip(latest.question_node_refs,
                                                 latest.answers)]
                            if latest else []),
            },
            "proposed_step_key": (ladder.node(proposal.node_ref).step_key
                                  if proposal.node_ref else None),
            "placements": placements,
        }

    def _review_notes(self, placement) -> List[Dict[str, str]]:
        notes = []
        for m in self._repos.developmental_movements.list_for_placement(
                placement.placement_id):
            if m.outcome is MovementOutcome.REQUIRES_CLINICIAN_REVIEW:
                cycle = self._repos.weekly_cycles.get_by_id(m.to_cycle_id)
                notes.append({"week_starts_on": cycle.starts_on,
                              "note": _REVIEW_TEXT[m.reason.value]})
        return sorted(notes, key=lambda n: n["week_starts_on"])

    def _review_items(self, placement, plan) -> List[Dict[str, Any]]:
        """Provider-only structured review items (no free text, no family).

        The first six keys are the P0-B2a contract, kept for compatibility.
        Slice 1 adds what Therapist Dev needs to render an item without
        reconstructing clinical meaning: a derived status, week dates, step
        wording, the evidence summary and the resolution. Internal ids stay
        machine-readable here; Therapist Dev never displays them.
        """
        ladder = self._require_ladder()
        cycles = {c.cycle_id: c for c in self._repos.weekly_cycles.list_for_plan(
            placement.focus_plan_id)}
        seq = lambda cycle_id: getattr(cycles.get(cycle_id),  # noqa: E731
                                       "sequence_in_month", 0)
        movements = sorted(
            self._repos.developmental_movements.list_for_placement(
                placement.placement_id), key=lambda m: seq(m.to_cycle_id))
        held = [m for m in movements
                if m.reason is MovementReason.AWAITING_CLINICIAN_REVIEW]
        items = []
        for m in movements:
            item = clinician_review_item(m, ladder)
            if item is None:
                continue
            resolution = self._repos.developmental_review_resolutions \
                .find_for_movement(m.movement_id)
            status = self._review_status(plan, resolution)
            target = (ladder.neighbour(m.node_before_ref, Direction(m.direction))
                      if m.direction else None)
            items.append({
                "movement_id": item.movement_id,
                "cycle_id": item.to_cycle_id,
                "current_step_key": item.current_step_key,
                "reason": item.reason.value,
                "attempted_direction": item.attempted_direction or None,
                "evidence_event_ids": list(item.evidence_event_ids),
                # -- Slice 1 -----------------------------------------------
                "status": status,
                "week": self._dates(cycles.get(m.to_cycle_id)),
                "source_week": self._dates(cycles.get(m.from_cycle_id)),
                "current_step_wording": item.current_step_wording,
                "attempted_step_wording": target.wording if target else None,
                "evidence": self._evidence_summary(m),
                # Weeks Genex has held at this step since, while pending.
                "held_week_count": (
                    sum(1 for h in held
                        if seq(h.to_cycle_id) > seq(m.to_cycle_id))
                    if status == REVIEW_PENDING else 0),
                "resolution": self._resolution_payload(resolution),
            })
        return items

    @staticmethod
    def _review_status(plan, resolution) -> str:
        if resolution is not None:
            return REVIEW_RESOLVED
        if plan.state is not MonthlyPlanState.ACTIVE:
            return REVIEW_CLOSED_BY_RENEWAL
        return REVIEW_PENDING

    @staticmethod
    def _dates(cycle) -> Optional[Dict[str, str]]:
        if cycle is None:
            return None
        return {"starts_on": cycle.starts_on, "ends_on": cycle.ends_on}

    def _evidence_summary(self, movement) -> List[Dict[str, Any]]:
        """What the family reported, as categories only.

        Built from the movement's OWN evidence ids, so it shows exactly what
        the rule used. Each row is flagged when the family later corrected it,
        so a superseded rating is never presented as current. No free text:
        the Pilot stores only a reference to any note, and it is not read.
        """
        return self.evidence_rows(movement.from_cycle_id,
                                  movement.evidence_event_ids)

    def evidence_rows(self, cycle_id: str, event_ids) -> List[Dict[str, Any]]:
        """Categories-only rows for `event_ids` of one week (see above)."""
        events = self._repos.observation_events.list_for_cycle(cycle_id)
        by_id = {e.event_id: e for e in events}
        current = {e.event_id for e in current_observations(tuple(events))}
        snapshots = self._repos.weekly_plan_snapshots.list_for_cycle(cycle_id)
        titles = {}
        if snapshots:
            for a in snapshots[0].document().get("activities") or ():
                content = a.get("content") or {}
                titles[str(a.get("activity_instance_ref", ""))] = \
                    content.get("title")
        rows = []
        for event_id in event_ids:
            e = by_id.get(event_id)
            if e is None:
                continue
            rows.append({
                "local_date": e.local_date,
                "activity_title": titles.get(e.activity_instance_ref) or None,
                "attempt": e.attempt_outcome.value,
                "difficulty": e.difficulty.value if e.difficulty else None,
                "enjoyment": e.enjoyment.value if e.enjoyment else None,
                "corrected_later": event_id not in current,
            })
        return sorted(rows, key=lambda r: (r["local_date"],
                                           r["activity_title"] or ""))

    def _resolution_payload(self, resolution) -> Optional[Dict[str, Any]]:
        if resolution is None:
            return None
        name = None
        try:
            name = self._repos.providers.get_by_id(
                resolution.resolved_by_actor_id).display_name
        except Exception:  # noqa: BLE001 - a missing name never hides it
            name = None
        return {"action": resolution.action.value,
                "resolved_at": resolution.resolved_at.isoformat(),
                "resolved_by_display_name": name}

    # -- Slice 1: the pending-review hold and the resolution ----------------

    def review_pending(self, placement, before_sequence: int, *,
                       as_of=None) -> bool:
        """Is any review item of an EARLIER week of this plan unresolved?

        `as_of` (a resumed release): a resolution saved AFTER the in-progress
        week was created does not count, so a retry decides the hold exactly
        as the interrupted attempt did and verifies its stored records.
        """
        cycles = {c.cycle_id: c for c in self._repos.weekly_cycles.list_for_plan(
            placement.focus_plan_id)}
        for m in self._repos.developmental_movements.list_for_placement(
                placement.placement_id):
            if m.outcome is not MovementOutcome.REQUIRES_CLINICIAN_REVIEW:
                continue
            cycle = cycles.get(m.to_cycle_id)
            if cycle is None or cycle.sequence_in_month >= before_sequence:
                continue
            resolution = self._repos.developmental_review_resolutions \
                .find_for_movement(m.movement_id)
            if resolution is None or (as_of is not None
                                      and resolution.resolved_at > as_of):
                return True
        return False

    def resolve_review(self, principal, movement_id: str, action: str, *,
                       request_id: str = "") -> DevelopmentalReviewResolution:
        """The managing clinician decides ONE review item.

        Create-only on an id derived from the movement, with its audit event in
        the same transaction: an identical replay (or racing identical
        request) returns the stored resolution; a different decision for an
        already-resolved item is refused, never overwritten. Nothing here
        changes the plan's step, its goal or any released week.
        """
        try:
            act = ReviewResolutionAction(action)
        except ValueError:
            raise ReviewResolutionRefused("unknown resolution action") from None
        self._require_ladder()
        movement = (self._repos.developmental_movements.find(movement_id)
                    if (movement_id or "").startswith("dmov_") else None)
        if movement is None:
            raise ReviewResolutionRefused("no such review item")
        self._require_provider(principal, movement.child_id)
        if movement.outcome is not MovementOutcome.REQUIRES_CLINICIAN_REVIEW:
            raise ReviewResolutionRefused("that week needs no review")
        placement = self._repos.developmental_placements.find_for_plan(
            movement.focus_plan_id)
        if placement is None or placement.placement_id != movement.placement_id:
            raise ReviewResolutionRefused("the review item has no placement")

        existing = self._repos.developmental_review_resolutions \
            .find_for_movement(movement.movement_id)
        if existing is not None:
            if existing.action is act:
                return existing
            raise ReviewResolutionRefused("this item is already resolved")
        plan = self._plans.get_plan(principal, movement.focus_plan_id)
        if plan.state is not MonthlyPlanState.ACTIVE:
            raise ReviewResolutionRefused(
                "the plan was renewed; this item is closed")

        current = self.current_node(placement, None)
        resolution = DevelopmentalReviewResolution.keep_current_step(
            movement, current, actor_id=principal.application_id,
            now=self._now())
        event = review_resolution_audit_event(resolution, principal,
                                              request_id=request_id)

        def _write(store):
            # Resolution AND its audit event, atomically, with NO read inside
            # the transaction — the placement's pattern. Both ids derive from
            # the movement, so exactly one commit can win.
            tx = type(self._repos)(store)
            tx.developmental_review_resolutions.create(resolution)
            tx.audit_events.append(event)

        try:
            self._repos.store.run_in_transaction(_write)
            return resolution
        except Exception:  # noqa: BLE001 - resolved by reading the outcome
            raced = self._repos.developmental_review_resolutions \
                .find_for_movement(movement.movement_id)
            if raced is None:
                raise ReviewResolutionRefused(
                    "the decision could not be saved; try again") from None
            if raced.action is act:
                return raced
            raise ReviewResolutionRefused(
                "this item is already resolved") from None

    def _previous_placement(self, child_id: str, *, excluding_plan_id: str):
        """The child's most recent placement on ANOTHER plan, or None."""
        rows = []
        for p in self._repos.developmental_placements.list_for_child(child_id):
            if p.focus_plan_id == excluding_plan_id:
                continue
            plan = self._repos.focus_plans.get_by_id(p.focus_plan_id)
            # Renewal Slice 1: only a plan a clinician ACTIVATED is a previous
            # plan; another placed draft never feeds a proposal.
            if plan.activated_at is not None:
                rows.append(p)
        return rows[-1] if rows else None

    def _successor_basis(self, child_id: str, *, excluding_plan_id: str):
        """(previous placement, the node to propose from, its evaluation).

        Renewal Slice 1. While the previous plan is still ACTIVE its proposal
        comes ONLY from its closing evaluation — the stable end-of-plan
        judgement — and is None until that exists (placement is then
        refused). A previous plan that was closed BEFORE this slice has no
        evaluation and keeps the P0-B2a rule: its final derived node.
        """
        previous = self._previous_placement(child_id,
                                            excluding_plan_id=excluding_plan_id)
        if previous is None:
            return None, None, None
        evaluation = self._repos.developmental_closing_evaluations \
            .find_for_placement(previous.placement_id)
        if evaluation is not None:
            return previous, evaluation.proposed_step_ref, evaluation
        plan = self._repos.focus_plans.get_by_id(previous.focus_plan_id)
        if plan.state is MonthlyPlanState.ACTIVE:
            return previous, None, None
        return previous, self.current_node(previous, None).node_ref, None

    def place(self, principal, focus_plan_id: str, step_key: str
              ) -> DevelopmentalPlacement:
        """Hannah confirms the proposal or chooses another allowed step.

        Draft plans only, before any week exists, so no released (or even
        drafted) week can ever be re-interpreted. Create-only on a derived id:
        an identical retry returns the stored placement; a different step for
        an already placed plan is refused, never overwritten.
        """
        ladder = self._require_ladder()
        plan = self._plans.get_plan(principal, focus_plan_id)
        self._require_provider(principal, plan.child_id)
        goal = self.ladder_goal(principal, plan.child_id)
        try:
            node = ladder.by_step_key(step_key)
        except LadderError:
            raise PlacementRefused("unknown step") from None
        if not node.has_reviewed_pool:
            raise PlacementRefused("that step has no reviewed activities yet")

        existing = self._repos.developmental_placements.find_for_plan(
            focus_plan_id)
        if existing is not None:
            if existing.starting_node_ref == node.node_ref:
                return existing
            raise PlacementRefused("this plan's starting step is already set")
        if plan.state is not MonthlyPlanState.DRAFT:
            raise PlacementRefused("a starting step is set before activation")
        if self._weekly.list_cycles(principal, focus_plan_id):
            raise PlacementRefused("a plan with weeks cannot be placed")

        latest = self._latest_answers(plan.child_id, ladder)
        previous, final_ref, evaluation = self._successor_basis(
            plan.child_id, excluding_plan_id=focus_plan_id)
        if previous is not None and evaluation is None:
            prev_plan = self._repos.focus_plans.get_by_id(
                previous.focus_plan_id)
            if prev_plan.state is MonthlyPlanState.ACTIVE:
                # Renewal Slice 1: never confirmed early. The current plan may
                # still move, and its final week has not been judged yet.
                raise PlacementRefused(
                    "the current plan's closing evaluation comes first")
        proposal = propose_placement(
            ladder, baseline_answers=latest.parsed() if latest else None,
            previous_final_node_ref=final_ref)
        placement = DevelopmentalPlacement(
            placement_id=developmental_placement_id(focus_plan_id),
            child_id=plan.child_id, focus_plan_id=focus_plan_id,
            goal_id=goal.goal_id, ladder_ref=ladder.ladder_ref,
            envelope_node_refs=ladder.node_refs,
            starting_node_ref=node.node_ref, starting_node_index=node.index,
            proposed_node_ref=proposal.node_ref or "",
            baseline_answers_id=latest.answers_id if latest else "",
            baseline_status=proposal.baseline.status,
            source=placement_source_for(proposal, node.node_ref),
            proposal_basis=proposal.basis,
            previous_placement_id=(previous.placement_id
                                   if proposal.basis is ProposalBasis.PREVIOUS_PLAN
                                   else ""),
            rule_version=P0B2A_RULE_VERSION,
            placed_by_actor_id=principal.application_id,
            created_at=self._now())
        event = placement_audit_event(placement, principal)

        def _write(store):
            # Placement AND its audit event, atomically, with NO read inside
            # the transaction. Both documents are CREATE-ONLY under ids derived
            # from the plan, so exactly one commit can win; a replay or an
            # identical racing request collides instead of writing a second
            # row or a second event. (A read-then-write here deadlocked every
            # concurrent writer on the emulator's pessimistic locks.)
            tx = type(self._repos)(store)
            tx.developmental_placements.create(placement)
            tx.audit_events.append(event)

        try:
            self._repos.store.run_in_transaction(_write)
            return placement
        except Exception:  # noqa: BLE001 - resolved by reading the outcome
            raced = self._repos.developmental_placements.find_for_plan(
                focus_plan_id)
            if raced is None:
                # Nothing was saved (e.g. contention). PHI-safe refusal; an
                # identical retry is safe.
                raise PlacementRefused(
                    "the starting step could not be saved; try again") from None
            if raced.starting_node_ref == node.node_ref:
                return raced
            raise PlacementRefused(
                "this plan's starting step is already set") from None

    # -- the release composition's read -------------------------------------

    def verified_placement(self, plan, goal_ids: Sequence[str]
                           ) -> Optional[DevelopmentalPlacement]:
        """The plan's placement, verified against the loaded ladder, or None.

        None means P0-B1 behaviour, unchanged. A placement that no longer
        matches the configured envelope, or a plan whose goals are not the
        placed single goal, fails closed.
        """
        placement = self._repos.developmental_placements.find_for_plan(
            plan.focus_plan_id)
        if placement is None:
            return None
        ladder = self._require_ladder()
        if placement.ladder_ref != ladder.ladder_ref or \
                tuple(placement.envelope_node_refs) != ladder.node_refs:
            raise PlacementStateMismatch(
                "the plan's envelope is not the configured ladder")
        if list(goal_ids) != [placement.goal_id]:
            raise PlacementStateMismatch(
                "a placed plan must release exactly its placed goal")
        return placement

    def current_node(self, placement, before_sequence: Optional[int]
                     ) -> LadderNode:
        """The placement's start folded over the plan's movement records.

        `before_sequence` limits the fold to weeks before it (None = all).
        Every adaptive week of a placed plan has a movement record, written in
        its decision's transaction; a missing or discontinuous one refuses.
        """
        ladder = self._require_ladder()
        node = ladder.node(placement.starting_node_ref)
        cycles = sorted(self._repos.weekly_cycles.list_for_plan(
            placement.focus_plan_id), key=lambda c: c.sequence_in_month)
        for cycle in cycles:
            if cycle.sequence_in_month <= 1:
                continue
            if before_sequence is not None and \
                    cycle.sequence_in_month >= before_sequence:
                break
            movement = self._repos.developmental_movements.find_for_cycle(
                cycle.cycle_id)
            if movement is None:
                if cycle.is_released:
                    raise PlacementStateMismatch(
                        "a placed plan's week has no developmental record")
                continue
            if movement.node_before_ref != node.node_ref or \
                    movement.placement_id != placement.placement_id:
                raise PlacementStateMismatch(
                    "a developmental record does not follow its predecessor")
            node = ladder.node(movement.node_after_ref)
        return node

    # -- Renewal Slice 1 ----------------------------------------------------

    def pending_review_count(self, placement) -> int:
        """Unresolved review items of the WHOLE plan (every week)."""
        return sum(
            1 for m in self._repos.developmental_movements.list_for_placement(
                placement.placement_id)
            if m.outcome is MovementOutcome.REQUIRES_CLINICIAN_REVIEW
            and self._repos.developmental_review_resolutions.find_for_movement(
                m.movement_id) is None)

    def horizon(self, plan):
        from .governing_plan import release_horizon  # noqa: WPS433
        return release_horizon(
            plan, self._repos.weekly_cycles.list_for_plan(plan.focus_plan_id),
            now=self._now())

    def closing_inputs(self, principal, plan, placement):
        """(final released cycle, evaluation) — pure; writes nothing.

        The final released week's CURRENT observations through P0-B1's policy
        (different practice dates, superseded rows excluded), then the SAME
        `evaluate_movement` from the plan's actual ending step, with the same
        consumed-evidence guard. Never a hold: callers require zero pending
        review items first.
        """
        from ..weekly.repeated_signal_policy import (  # noqa: WPS433
            RepeatedSignalPolicyError,
            decide as decide_adaptation,
        )
        ladder = self._require_ladder()
        released = sorted(
            (c for c in self._repos.weekly_cycles.list_for_plan(
                plan.focus_plan_id) if c.is_released),
            key=lambda c: c.sequence_in_month)
        if not released:
            raise ClosingEvaluationRefused("the plan released no week")
        final = released[-1]
        ending = self.current_node(placement, None)
        try:
            policy = decide_adaptation(
                self._weekly.list_alignments(principal, final.cycle_id),
                self._weekly.list_observations(principal, final.cycle_id))
        except RepeatedSignalPolicyError as exc:
            raise ClosingEvaluationRefused(str(exc)) from exc
        evaluation = evaluate_movement(
            ladder, ending.node_ref, policy.decisions,
            consumed_event_ids=self.consumed_evidence(
                placement, excluding_cycle_id=""))
        return final, evaluation

    def closing_readiness(self, plan, placement) -> Optional[str]:
        """None when a closing evaluation may be recorded, else why not."""
        if plan.state is not MonthlyPlanState.ACTIVE:
            return "plan_not_active"
        if not self.horizon(plan).renewal_open:
            return "renewal_not_open"
        if self.pending_review_count(placement):
            return "pending_reviews"
        return None

    def record_closing_evaluation(self, principal, focus_plan_id: str, *,
                                  request_id: str = ""
                                  ) -> DevelopmentalClosingEvaluation:
        """The managing clinician freezes the end-of-plan judgement.

        Create-only on an id derived from the placement, with its audit event
        in one transaction (the placement's pattern). An identical retry
        returns the stored record. Writes nothing to the plan, its weeks, its
        snapshots or its movements, and consumes no evidence.
        """
        self._require_ladder()
        plan = self._plans.get_plan(principal, focus_plan_id)
        self._require_provider(principal, plan.child_id)
        placement = self._repos.developmental_placements.find_for_plan(
            focus_plan_id)
        if placement is None:
            raise ClosingEvaluationRefused("this plan has no developmental step")
        existing = self._repos.developmental_closing_evaluations \
            .find_for_placement(placement.placement_id)
        if existing is not None:
            return existing
        blocked = self.closing_readiness(plan, placement)
        if blocked:
            raise ClosingEvaluationRefused(blocked)
        final, evaluation = self.closing_inputs(principal, plan, placement)
        record = DevelopmentalClosingEvaluation.create(
            placement=placement, ladder=self._ladder,
            source_cycle_id=final.cycle_id, evaluation=evaluation,
            actor_id=principal.application_id, now=self._now())
        event = closing_evaluation_audit_event(record, principal,
                                               request_id=request_id)

        def _write(store):
            tx = type(self._repos)(store)
            tx.developmental_closing_evaluations.create(record)
            tx.audit_events.append(event)

        try:
            self._repos.store.run_in_transaction(_write)
            return record
        except Exception:  # noqa: BLE001 - resolved by reading the outcome
            raced = self._repos.developmental_closing_evaluations \
                .find_for_placement(placement.placement_id)
            if raced is None:
                raise ClosingEvaluationRefused(
                    "the closing evaluation could not be saved; try again"
                ) from None
            return raced

    def consumed_evidence(self, placement, *, excluding_cycle_id: str
                          ) -> Tuple[str, ...]:
        """Every observation an EARLIER move already used."""
        return tuple(sorted({
            e for m in self._repos.developmental_movements.list_for_placement(
                placement.placement_id)
            if m.moved and m.to_cycle_id != excluding_cycle_id
            for e in m.evidence_event_ids}))


def placement_audit_event_id(placement_id: str) -> str:
    import hashlib  # noqa: WPS433
    digest = hashlib.sha256(
        f"developmental_placement_audit|{placement_id}".encode("utf-8"))
    return f"audt_{digest.hexdigest()[:32]}"


def placement_audit_event(placement: DevelopmentalPlacement, principal):
    """The ONE audit event for a first placement. Opaque provenance only."""
    from dataclasses import replace  # noqa: WPS433

    from ..audit.events import AuditAction, AuditEvent, AuditResult  # noqa

    event = AuditEvent.build(
        AuditAction.DEVELOPMENTAL_PLACEMENT_CONFIRMED, AuditResult.SUCCESS,
        "developmental_placement", resource_id=placement.placement_id,
        child_id=placement.child_id,
        actor_application_id=principal.application_id,
        actor_auth_subject=getattr(principal, "auth_subject", None),
        actor_role=principal.role,
        metadata={
            "placement_id": placement.placement_id,
            "focus_plan_id": placement.focus_plan_id,
            "goal_id": placement.goal_id,
            "ladder_ref": placement.ladder_ref,
            "rule_version": placement.rule_version,
            "starting_node_ref": placement.starting_node_ref,
            "starting_node_index": placement.starting_node_index,
            "proposed_node_ref": placement.proposed_node_ref,
            "placement_source": placement.source.value,
            "proposal_basis": placement.proposal_basis.value,
            "baseline_status": placement.baseline_status.value,
            "previous_placement_id": placement.previous_placement_id,
        },
        now=placement.created_at)
    return replace(event, event_id=placement_audit_event_id(
        placement.placement_id))


def closing_evaluation_audit_event_id(evaluation_id: str) -> str:
    import hashlib  # noqa: WPS433
    digest = hashlib.sha256(
        f"developmental_closing_evaluation_audit|{evaluation_id}".encode(
            "utf-8"))
    return f"audt_{digest.hexdigest()[:32]}"


def closing_evaluation_audit_event(evaluation, principal, *,
                                   request_id: str = ""):
    """The ONE audit event for a closing evaluation. Opaque provenance."""
    from dataclasses import replace  # noqa: WPS433

    from ..audit.events import AuditAction, AuditEvent, AuditResult  # noqa

    event = AuditEvent.build(
        AuditAction.DEVELOPMENTAL_CLOSING_EVALUATED, AuditResult.SUCCESS,
        "developmental_closing_evaluation",
        resource_id=evaluation.evaluation_id, child_id=evaluation.child_id,
        actor_application_id=principal.application_id,
        actor_auth_subject=getattr(principal, "auth_subject", None),
        actor_role=principal.role, request_id=request_id,
        metadata={
            "closing_evaluation_id": evaluation.evaluation_id,
            "placement_id": evaluation.placement_id,
            "focus_plan_id": evaluation.focus_plan_id,
            "cycle_id": evaluation.source_cycle_id,
            "evaluation_outcome": evaluation.outcome.value,
            "evaluation_reason": evaluation.reason.value,
            "attempted_direction": evaluation.direction,
            "step_before_ref": evaluation.source_step_ref,
            "step_before_index": evaluation.source_step_index,
            "step_after_ref": evaluation.proposed_step_ref,
            "step_after_index": evaluation.proposed_step_index,
            "rule_version": evaluation.rule_version,
        },
        now=evaluation.evaluated_at)
    return replace(event, event_id=closing_evaluation_audit_event_id(
        evaluation.evaluation_id))


def review_resolution_audit_event_id(resolution_id: str) -> str:
    import hashlib  # noqa: WPS433
    digest = hashlib.sha256(
        f"developmental_review_resolution_audit|{resolution_id}".encode(
            "utf-8"))
    return f"audt_{digest.hexdigest()[:32]}"


def review_resolution_audit_event(resolution: DevelopmentalReviewResolution,
                                  principal, *, request_id: str = ""):
    """The ONE audit event for a review resolution. Opaque provenance only."""
    from dataclasses import replace  # noqa: WPS433

    from ..audit.events import AuditAction, AuditEvent, AuditResult  # noqa

    event = AuditEvent.build(
        AuditAction.DEVELOPMENTAL_REVIEW_RESOLVED, AuditResult.SUCCESS,
        "developmental_review_resolution",
        resource_id=resolution.resolution_id, child_id=resolution.child_id,
        actor_application_id=principal.application_id,
        actor_auth_subject=getattr(principal, "auth_subject", None),
        actor_role=principal.role, request_id=request_id,
        metadata={
            "resolution_id": resolution.resolution_id,
            "movement_id": resolution.movement_id,
            "placement_id": resolution.placement_id,
            "focus_plan_id": resolution.focus_plan_id,
            "cycle_id": resolution.to_cycle_id,
            "review_reason": resolution.review_reason.value,
            "attempted_direction": resolution.attempted_direction,
            "resolution_action": resolution.action.value,
            "step_before_ref": resolution.step_before_ref,
            "step_before_index": resolution.step_before_index,
            "step_after_ref": resolution.step_after_ref,
            "step_after_index": resolution.step_after_index,
            "rule_version": resolution.rule_version,
        },
        now=resolution.resolved_at)
    return replace(event, event_id=review_resolution_audit_event_id(
        resolution.resolution_id))


__all__ = [
    "ClosingEvaluationRefused",
    "closing_evaluation_audit_event",
    "closing_evaluation_audit_event_id",
    "DevelopmentalRecalibrationService",
    "REVIEW_CLOSED_BY_RENEWAL",
    "REVIEW_PENDING",
    "REVIEW_RESOLVED",
    "ReviewResolutionRefused",
    "review_resolution_audit_event",
    "review_resolution_audit_event_id",
    "placement_audit_event",
    "placement_audit_event_id",
    "LadderNotApplicable",
    "PlacementRefused",
    "PlacementStateMismatch",
    "RecalibrationError",
]
