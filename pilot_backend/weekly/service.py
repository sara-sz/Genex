"""pilot_backend/weekly/service.py — the only writer of the weekly layer.

Every operation begins with the unchanged 0.2 child-access gate and ends with
an audit event, exactly as `identity/`, `goals/` and `planning/` do. No method
takes a role, uid or actor id as a parameter — the principal is the only
source of identity, asserted structurally by the same test that has guarded
every slice since 0.4A.

## Who may do what

    record an observation      a caregiver authorized for the child
    record a plan edit/defer   a caregiver authorized for the child
    plan a weekly cycle        the ACTIVE managing clinician, or a caregiver
                               when the child has none (the 0.4C rule)
    create an intervention     the ACTIVE managing clinician, only

A provider who is connected to the child but is NOT the managing clinician
cannot plan or intervene. Clinical ownership is one recorded assignment so
that "who is responsible?" has one answer.

## Released plans are recorded against, never rewritten

An intervention targeting a cycle with `released_to_parent_at` set and a
snapshot captured is stored as INTENT. The snapshot repository has no update
method and the service never attempts one; `ReleasedPlanImmutable` is raised
for anything that tries to make a current-plan intervention mutate what the
family already holds. Proposal-and-acceptance wiring is 0.5.

## Capacity is finite, including for clinicians

A clinician-added activity consumes family capacity like anything else. If
that pushes a released cycle past the declared capacity, the ledger records
the overage and the reason — the service never silently removes something the
family already received. The NEXT cycle rebalances.
"""

from __future__ import annotations

import json
from dataclasses import replace
from datetime import datetime, timezone
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple

from ..audit.events import AuditAction, AuditResult
from ..authz.decisions import AccessDecision
from ..authz.policy import authorize_child_access
from ..domain.adaptation import AdaptationOrigin, AdaptationRecord
from ..domain.alignment import (
    ActivityGoalAlignment,
    AlignmentSource,
    CapacityLedger,
    CoverageGap,
)
from ..domain.clinical_period import clinical_period_for
from ..domain.goals import GoalRef
from ..domain.identity_claims import ClaimKind, IdentityClaim, key_digest
from ..domain.ids import observation_event_id_for
from ..domain.intervention import (
    InterventionAction,
    InterventionScope,
    TherapistIntervention,
)
from ..domain.monthly_plan import MonthlyPlanState
from ..domain.observation import (
    AttemptOutcome,
    CustomizationSignalType,
    DeferRecord,
    Difficulty,
    Enjoyment,
    ObservationEvent,
    ParentCustomizationSignal,
    TimezoneSource,
    current_observations,
    same_observation,
)
from ..domain.roles import ActorRole
from ..domain.source_link import SourceSystem
from ..domain.weekly_cycle import (
    GenerationReason,
    WeeklyCycle,
    WeeklyPlanLink,
    WeeklyPlanSnapshot,
    plan_cycle_bounds,
    starter_cycle_bounds,
)
from ..domain.weekly_plan_document import (
    WeeklyPlanDocumentError,
    resolve_parent_activity_ref,
)
from ..persistence.document_store import DocumentStoreError
from ..repository.interface import DuplicateRecord, RecordNotFound
from .adaptation import (
    ADAPTATION_RULE_VERSION,
    AdaptationPlan,
    describe_change,
    plan_adaptation,
)
from .allocator import (
    ALLOCATION_ENGINE_VERSION,
    ALLOCATION_RULE_VERSION,
    AllocationResult,
    CandidateActivity,
    allocate,
    effective_allocations,
    suppressed_identities,
)
from .errors import (
    PracticeDateRejected,
    InProgressCapacityMismatch,
    InProgressStateMismatch,
    OutsideClinicalPeriod,
    OverlappingCycle,
    ReleasedPlanImmutable,
    WeeklyAuthorizationError,
    WeeklyConflict,
    WeeklyValidationError,
)

def _default_repos_factory(store):
    from ..persistence.firestore_repos import FirestoreRepositories

    return FirestoreRepositories(store)


RESOURCE_CYCLE = "weekly_cycle"
RESOURCE_SNAPSHOT = "weekly_plan_snapshot"
RESOURCE_OBSERVATION = "observation_event"
RESOURCE_CUSTOMIZATION = "parent_customization_signal"
RESOURCE_DEFER = "defer_record"
RESOURCE_INTERVENTION = "therapist_intervention"
RESOURCE_ADAPTATION = "adaptation_record"


class WeeklyService:
    """Authorized reads and writes for cycles, evidence and adaptation."""

    def __init__(self, *, repos, recorder=None, now=None,
                 repos_factory=None) -> None:
        self._repos = repos
        self._recorder = recorder
        #: Builds a repository set bound to a transaction-scoped store. Kept
        #: injectable so this package imports no persistence module at load
        #: time; the default resolves lazily.
        self._repos_factory = repos_factory or _default_repos_factory
        #: Injectable clock for deterministic tests. No request parameter
        #: reaches it.
        self._now = now

    # -- write-time uniqueness ---------------------------------------------

    def _claim(self, kind: ClaimKind, parts: Tuple[str, ...], *,
               holder_ref: str, child_id: str, actor_id: Optional[str],
               generation: int) -> IdentityClaim:
        return IdentityClaim.build(
            kind, parts, generation, holder_ref=holder_ref, child_id=child_id,
            actor_id=actor_id, now=self._stamp())

    def _next_generation(self, kind: ClaimKind, parts: Tuple[str, ...]) -> int:
        """Read OUTSIDE any transaction — see identity/service.py for why.

        A stale generation cannot produce a second winner, only a collision,
        and a collision is the refusal we want.
        """
        return self._repos.identity_claims.next_generation(
            kind, key_digest(*parts))

    def _stamp(self) -> datetime:
        return self._now() if self._now else datetime.now(timezone.utc)

    # -- gates --------------------------------------------------------------

    def _authorize(self, principal, child_id: str) -> AccessDecision:
        decision = authorize_child_access(principal, child_id, self._repos)
        if not decision.allowed:
            raise WeeklyAuthorizationError(
                f"not permitted for this child ({decision.denial.value})")
        return decision

    def _require_caregiver(self, principal, what: str) -> None:
        if principal.role is not ActorRole.CAREGIVER:
            raise WeeklyAuthorizationError(f"{what} requires a caregiver")

    def _managing_assignment(self, child_id: str):
        active = self._repos.managing_clinicians.list_for_child(child_id)
        if len(active) > 1:
            raise WeeklyConflict("more than one active managing clinician")
        return active[0] if active else None

    def _require_managing_clinician(self, principal, child_id: str, what: str):
        """The caller must BE this child's active managing clinician."""
        if principal.role is not ActorRole.PROVIDER:
            raise WeeklyAuthorizationError(f"{what} requires a provider")
        assignment = self._managing_assignment(child_id)
        if assignment is None:
            raise WeeklyConflict("this child has no active managing clinician")
        if assignment.provider_id != principal.application_id:
            raise WeeklyAuthorizationError(
                f"{what} requires this child's managing clinician")
        return assignment

    def _require_planner(self, principal, child_id: str):
        """The 0.4C single-owner rule, reused unchanged for weekly planning.

        A child WITH a managing clinician is planned by that clinician; a
        child without one is planned by an authorized caregiver. One rule, so
        two parties can never set competing direction.
        """
        assignment = self._managing_assignment(child_id)
        if assignment is not None:
            if (principal.role is not ActorRole.PROVIDER
                    or assignment.provider_id != principal.application_id):
                raise WeeklyAuthorizationError(
                    "only this child's managing clinician may plan the week")
            return assignment
        if principal.role is not ActorRole.CAREGIVER:
            raise WeeklyAuthorizationError(
                "a child with no managing clinician is planned by a caregiver")
        return None

    def _audit(self, action: AuditAction, result: AuditResult,
               resource_type: str, *, principal, child_id: str,
               resource_id: Optional[str], request_id: str, **metadata) -> None:
        if self._recorder is None:
            return
        self._recorder.record_action(
            action, result, resource_type,
            resource_id=resource_id, child_id=child_id, principal=principal,
            request_id=request_id, metadata=metadata,
        )

    # -- loads --------------------------------------------------------------

    def _load_cycle(self, cycle_id: str) -> WeeklyCycle:
        try:
            return self._repos.weekly_cycles.get_by_id(cycle_id)
        except RecordNotFound:
            raise WeeklyConflict("no such weekly cycle") from None

    def _load_plan(self, focus_plan_id: str):
        try:
            return self._repos.focus_plans.get_by_id(focus_plan_id)
        except RecordNotFound:
            raise WeeklyConflict("no such monthly focus plan") from None

    def _require_active_plan(self, focus_plan_id: str):
        plan = self._load_plan(focus_plan_id)
        if plan.state is MonthlyPlanState.DRAFT:
            raise WeeklyConflict(
                "a weekly cycle requires an activated monthly focus plan")
        if plan.state is MonthlyPlanState.CLOSED:
            raise WeeklyConflict("a closed month cannot gain a weekly cycle")
        return plan

    # =====================================================================
    # Weekly cycle
    # =====================================================================

    def create_cycle(self, principal, focus_plan_id: str, *,
                     sequence_in_month: int,
                     predecessor_cycle_id: Optional[str] = None,
                     generation_reason: Optional[GenerationReason] = None,
                     first_plan_date: Optional[str] = None,
                     request_id: str = "") -> WeeklyCycle:
        """Open cycle N of a month. Bounds are DERIVED, never supplied.

        ## `first_plan_date` selects the ANCHOR, not the bounds

        0.6A-2 restores a frozen Genex invariant this layer declared and never
        wired — `PartialReason.PLAN_ACTIVATED_MIDWEEK`, unreferenced since 0.4D.

        Without it, bounds come from `plan_cycle_bounds`: cycle 1 starts on the
        FIRST OF THE MONTH. That is right for a month-anchored sequence and
        wrong for a child's first plan, because a family that onboarded on the
        7th would be handed activities dated the 1st.

        With it, bounds come from `starter_cycle_bounds`: cycle 1 runs from the
        first-plan date to that week's Sunday, and week 2 onward is Monday to
        Sunday. The caller supplies the DATE; the calendar rule stays in the
        domain, so no caller can hand in arbitrary bounds.

        Defaulted to None, so every existing caller keeps the month anchor and
        nothing already released changes.
        """
        plan = self._require_active_plan(focus_plan_id)
        self._authorize(principal, plan.child_id)
        self._require_planner(principal, plan.child_id)

        # Advisory read: a clear refusal in the ordinary case. The claim
        # below is AUTHORITATIVE.
        existing = self._repos.weekly_cycles.list_for_plan(focus_plan_id)
        if any(c.sequence_in_month == sequence_in_month for c in existing):
            raise WeeklyConflict("this cycle already exists for the month")

        if first_plan_date:
            starts_on, ends_on, is_partial, partial_reason = (
                starter_cycle_bounds(first_plan_date, sequence_in_month))
        else:
            starts_on, ends_on, is_partial, partial_reason = plan_cycle_bounds(
                plan.cycle_month, sequence_in_month)
        if first_plan_date:
            # P0-C. The starter-anchored path is the clinical product path: a
            # week may belong to a plan only if EVERY one of its local dates
            # lies inside the clinician-approved period. The month-anchored
            # legacy path above is not a clinical-governance path and is
            # unchanged.
            period = clinical_period_for(plan)
            if period is None or not period.contains_span(starts_on, ends_on):
                raise OutsideClinicalPeriod(
                    "this week falls outside the plan's clinical period")

        # P0-C. ADVISORY child-wide overlap read, for cycles written before the
        # per-day claims existed. The claims below are AUTHORITATIVE for every
        # cycle created from now on.
        if any(c.starts_on <= ends_on and starts_on <= c.ends_on
               for c in self._repos.weekly_cycles.list_for_child(
                   plan.child_id)):
            raise OverlappingCycle("this week overlaps another week")

        reason = generation_reason or (
            GenerationReason.FIRST_CYCLE_OF_MONTH if sequence_in_month == 1
            else GenerationReason.SEQUENTIAL)

        cycle = WeeklyCycle.create(
            focus_plan_id, plan.child_id,
            sequence_in_month=sequence_in_month,
            starts_on=starts_on, ends_on=ends_on,
            is_partial=is_partial, partial_reason=partial_reason,
            predecessor_cycle_id=predecessor_cycle_id,
            generation_reason=reason,
            engine_version=ALLOCATION_ENGINE_VERSION,
            now=self._stamp())

        # Claim and record commit together: a crash persists neither, so no
        # generation is consumed and a retry proceeds normally.
        parts = (focus_plan_id, str(sequence_in_month))
        generation = self._next_generation(ClaimKind.WEEKLY_CYCLE, parts)
        # P0-C. One claim per covered local date, keyed by CHILD — not plan —
        # so a writer under a different plan targets the same documents. Never
        # released, so the generation is always 0 in practice; it is still
        # read so a future release mechanism cannot desynchronise contenders.
        day_parts = [(plan.child_id, local_date)
                     for local_date in cycle.local_dates()]
        day_generations = [self._next_generation(ClaimKind.CHILD_CARE_DAY, p)
                           for p in day_parts]

        def _acquire(store) -> None:
            tx = self._repos_factory(store)
            tx.identity_claims.claim(self._claim(
                ClaimKind.WEEKLY_CYCLE, parts, holder_ref=cycle.cycle_id,
                child_id=plan.child_id, actor_id=principal.application_id,
                generation=generation))
            for day, day_generation in zip(day_parts, day_generations):
                tx.identity_claims.claim(self._claim(
                    ClaimKind.CHILD_CARE_DAY, day, holder_ref=cycle.cycle_id,
                    child_id=plan.child_id,
                    actor_id=principal.application_id,
                    generation=day_generation))
            tx.weekly_cycles.create(cycle)

        try:
            self._repos.store.run_in_transaction(_acquire)
        except (DuplicateRecord, DocumentStoreError):
            self._audit(AuditAction.WEEKLY_CYCLE_CREATED, AuditResult.FAILURE,
                        RESOURCE_CYCLE, principal=principal,
                        child_id=plan.child_id, resource_id=None,
                        request_id=request_id, focus_plan_id=focus_plan_id,
                        cycle_sequence=sequence_in_month)
            # Name the cross-plan case when it is what happened: a concurrent
            # writer under ANOTHER plan now holds one of these dates.
            if any(c.owning_focus_plan_id != focus_plan_id
                   and c.starts_on <= ends_on and starts_on <= c.ends_on
                   for c in self._repos.weekly_cycles.list_for_child(
                       plan.child_id)):
                raise OverlappingCycle(
                    "a concurrent writer took a date of this week") from None
            raise WeeklyConflict(
                "another writer holds the claim for this cycle") from None

        self._audit(AuditAction.WEEKLY_CYCLE_CREATED, AuditResult.SUCCESS,
                    RESOURCE_CYCLE, principal=principal, child_id=plan.child_id,
                    resource_id=cycle.cycle_id, request_id=request_id,
                    cycle_id=cycle.cycle_id, focus_plan_id=focus_plan_id,
                    cycle_sequence=sequence_in_month,
                    cycle_month=plan.cycle_month,
                    is_partial_week=is_partial,
                    engine_version=ALLOCATION_ENGINE_VERSION)
        return cycle

    def link_external_plan(self, principal, cycle_id: str,
                           source_system: SourceSystem, external_plan_id: str,
                           *, coverage_local_dates: Tuple[str, ...] = (),
                           request_id: str = "") -> WeeklyPlanLink:
        """Bind a source-system plan by EXTERNAL id. Never a canonical key."""
        cycle = self._load_cycle(cycle_id)
        self._authorize(principal, cycle.child_id)
        self._require_planner(principal, cycle.child_id)

        link = WeeklyPlanLink.create(
            cycle_id, source_system, external_plan_id,
            coverage_local_dates=coverage_local_dates, now=self._stamp())
        self._repos.weekly_plan_links.create(link)
        self._audit(AuditAction.WEEKLY_PLAN_LINKED, AuditResult.SUCCESS,
                    RESOURCE_CYCLE, principal=principal, child_id=cycle.child_id,
                    resource_id=link.link_id, request_id=request_id,
                    cycle_id=cycle_id, source_system=source_system.value,
                    link_id=link.link_id)
        return link

    def capture_snapshot(self, principal, cycle_id: str,
                         source_system: SourceSystem, source_plan_id: str,
                         document: Mapping[str, Any], *,
                         source_generated_at: Optional[datetime] = None,
                         request_id: str = "") -> WeeklyPlanSnapshot:
        """Freeze what the parent-facing plan contained. Create-only."""
        cycle = self._load_cycle(cycle_id)
        self._authorize(principal, cycle.child_id)
        self._require_planner(principal, cycle.child_id)

        if self._repos.weekly_plan_snapshots.list_for_cycle(cycle_id):
            raise WeeklyConflict("this cycle already has a plan snapshot")

        snapshot = WeeklyPlanSnapshot.capture(
            cycle_id, source_system, source_plan_id, document,
            source_generated_at=source_generated_at, now=self._stamp())
        # P0-B1 hardening: claim + snapshot in ONE transaction. The read above
        # is now only the clear refusal in the ordinary case; the claim is the
        # uniqueness enforcement, because a resumable Week N+1 lets two
        # identical requests reach this step together.
        parts = (cycle_id,)
        generation = self._next_generation(ClaimKind.WEEKLY_SNAPSHOT, parts)

        def _acquire(store) -> None:
            tx = self._repos_factory(store)
            tx.identity_claims.claim(self._claim(
                ClaimKind.WEEKLY_SNAPSHOT, parts, holder_ref=cycle_id,
                child_id=cycle.child_id, actor_id=principal.application_id,
                generation=generation))
            tx.weekly_plan_snapshots.create(snapshot)

        try:
            self._repos.store.run_in_transaction(_acquire)
        except (DuplicateRecord, DocumentStoreError):
            raise WeeklyConflict(
                "another writer holds the snapshot claim for this cycle"
            ) from None
        self._audit(AuditAction.WEEKLY_PLAN_SNAPSHOT_CAPTURED,
                    AuditResult.SUCCESS, RESOURCE_SNAPSHOT, principal=principal,
                    child_id=cycle.child_id, resource_id=snapshot.snapshot_id,
                    request_id=request_id, cycle_id=cycle_id,
                    snapshot_id=snapshot.snapshot_id,
                    source_system=source_system.value)
        return snapshot

    def release_cycle(self, principal, cycle_id: str, *,
                      request_id: str = "") -> WeeklyCycle:
        """Mark the cycle as given to the family.

        Requires a snapshot: releasing a plan whose content was never captured
        would leave nothing to compare a later change against, which is the
        whole reason the snapshot exists.
        """
        cycle = self._load_cycle(cycle_id)
        self._authorize(principal, cycle.child_id)
        self._require_planner(principal, cycle.child_id)
        if not self._repos.weekly_plan_snapshots.list_for_cycle(cycle_id):
            raise WeeklyConflict(
                "a cycle cannot be released before its plan is snapshotted")
        if cycle.is_released:
            raise ReleasedPlanImmutable("this cycle has already been released")

        # P0-B1 hardening: read-check-write INSIDE a transaction, so two
        # identical requests resuming one draft cannot both release it (which
        # would overwrite `released_to_parent_at` and audit two releases).
        stamp = self._stamp()

        def _release(store):
            tx = self._repos_factory(store)
            current = tx.weekly_cycles.get_by_id(cycle_id)   # read first
            if current.is_released:
                raise ReleasedPlanImmutable(
                    "this cycle has already been released")
            done = current.release(now=stamp)
            tx.weekly_cycles.overwrite(done)
            return done

        released = self._repos.store.run_in_transaction(_release)
        self._audit(AuditAction.WEEKLY_CYCLE_RELEASED, AuditResult.SUCCESS,
                    RESOURCE_CYCLE, principal=principal, child_id=cycle.child_id,
                    resource_id=cycle_id, request_id=request_id,
                    cycle_id=cycle_id,
                    cycle_sequence=cycle.sequence_in_month)
        return released

    # =====================================================================
    # Allocation
    # =====================================================================

    def allocate_cycle(self, principal, cycle_id: str,
                       candidates: Sequence[CandidateActivity], *,
                       family_declared_capacity: int,
                       request_id: str = "") -> AllocationResult:
        """Place activities, write alignments, gaps and the capacity ledger.

        Uses the allocations EFFECTIVE for this cycle (section 26), so a
        mid-month reprioritisation changes future cycles without rewriting
        what a past cycle did.
        """
        cycle = self._load_cycle(cycle_id)
        self._authorize(principal, cycle.child_id)
        self._require_planner(principal, cycle.child_id)
        if cycle.is_released:
            raise ReleasedPlanImmutable(
                "this cycle has been released; allocate a future cycle instead")
        if self._repos.alignments.list_for_cycle(cycle_id):
            raise WeeklyConflict("this cycle has already been allocated")

        allocations, result = self._compute_allocation(
            cycle, candidates, family_declared_capacity)
        self._write_allocation(principal, cycle, allocations, result,
                               family_declared_capacity=family_declared_capacity,
                               request_id=request_id)
        return result

    def _compute_allocation(self, cycle: WeeklyCycle,
                            candidates: Sequence[CandidateActivity],
                            family_declared_capacity: int):
        """The PURE half of allocation: inputs read, allocator run, nothing
        written. Shared by `allocate_cycle` and `allocation_state` so the
        resume check recomputes with exactly the inputs the write used."""
        self._load_plan(cycle.owning_focus_plan_id)
        allocations = effective_allocations(
            self._repos.goal_allocations.list_for_plan(
                cycle.owning_focus_plan_id, include_inactive=True),
            cycle.sequence_in_month)
        self._reject_foreign_goals(allocations, cycle)

        defers = self._repos.defer_records.list_for_child(cycle.child_id)

        # THE PLACEMENT CEILING, separate from the family's declared capacity.
        #
        # `family_declared_capacity` is what the FAMILY says it can carry this
        # week. The number of activities Genex may actually place is also
        # bounded by how many days the cycle HAS, because the rendering rule in
        # `weekly_plan_document.assign_local_dates` is one activity per day and
        # refuses to stack two onto one date — a density decision nobody
        # approved.
        #
        # A short cycle therefore has fewer slots than a family may have
        # declared. A starter week anchored on a Saturday runs Sat-Sun and has
        # TWO days; a declared capacity of 3 would ask for a third placement
        # with nowhere to put it, `assign_local_dates` would raise
        # `WeeklyPlanDocumentError`, and because that is not one of the route's
        # handled refusals the whole release surfaced as a 500. That is exactly
        # the hosted PRE-PHI failure on Saturday 2026-10-31 (the same world
        # released cleanly on Friday 2026-10-30, when the cycle had three days).
        #
        # Capping here rather than in the caller keeps ONE rule for every
        # caller of this service, and keeps it at the only layer that holds
        # both the cycle and the ledger. The declared value is NOT rewritten:
        # it is still what `CapacityLedger.create` records below, so the ledger
        # says "the family declared 3, the planner allocated 2" rather than
        # pretending the family declared 2.
        placement_capacity = min(family_declared_capacity, cycle.day_count)

        result = allocate(
            cycle.cycle_id, allocations, candidates,
            capacity=placement_capacity,
            suppressed_identity_refs=suppressed_identities(
                defers, cycle.sequence_in_month),
            is_partial_week=cycle.is_partial)
        return allocations, result

    def _write_allocation(self, principal, cycle: WeeklyCycle, allocations,
                          result: AllocationResult, *,
                          family_declared_capacity: int,
                          request_id: str) -> None:
        cycle_id = cycle.cycle_id
        # Claim, alignments, gaps and ledger commit in ONE transaction.
        #
        # Every write here is a `create`, so unlike 0.4C activation there is
        # no `set` and therefore no boundary to recover across: a crash
        # persists nothing at all, and a losing writer leaves nothing behind.
        parts = (cycle_id,)
        generation = self._next_generation(ClaimKind.WEEKLY_ALLOCATION, parts)
        # `family_declared_capacity`, NOT `placement_capacity`. The ledger is
        # the audit record of what the family declared; narrowing it to the
        # cycle's day count would silently rewrite a family's own statement.
        ledger = CapacityLedger.create(
            cycle_id, cycle.child_id, family_declared_capacity,
            allocated_by_planner=result.placed_count, now=self._stamp())

        def _acquire(store) -> None:
            tx = self._repos_factory(store)
            tx.identity_claims.claim(self._claim(
                ClaimKind.WEEKLY_ALLOCATION, parts, holder_ref=cycle_id,
                child_id=cycle.child_id, actor_id=principal.application_id,
                generation=generation))
            self._persist_allocation(tx, cycle, allocations, result)
            tx.capacity_ledgers.create(ledger)

        try:
            self._repos.store.run_in_transaction(_acquire)
        except (DuplicateRecord, DocumentStoreError):
            self._audit(AuditAction.WEEKLY_CYCLE_ALLOCATED, AuditResult.FAILURE,
                        RESOURCE_CYCLE, principal=principal,
                        child_id=cycle.child_id, resource_id=cycle_id,
                        request_id=request_id, cycle_id=cycle_id)
            raise WeeklyConflict(
                "another writer holds the allocation claim for this cycle"
            ) from None

        self._audit(AuditAction.WEEKLY_CYCLE_ALLOCATED, AuditResult.SUCCESS,
                    RESOURCE_CYCLE, principal=principal, child_id=cycle.child_id,
                    resource_id=cycle_id, request_id=request_id,
                    cycle_id=cycle_id, activity_count=result.placed_count,
                    coverage_gap_count=len(result.gaps),
                    declared_capacity=family_declared_capacity,
                    rule_version=ALLOCATION_RULE_VERSION)

    def allocation_state(self, principal, cycle_id: str,
                         candidates: Sequence[CandidateActivity], *,
                         family_declared_capacity: int
                         ) -> Optional[AllocationResult]:
        """P0-B1 resume. None if the cycle is unallocated; the expected result
        if its persisted allocation is EXACTLY what `allocate_cycle` would
        write now; otherwise a refusal. Read-only.

        Allocation commits claim, alignments, gaps and ledger in one
        transaction, so "partly allocated" cannot arise from this service —
        any half state is itself a mismatch. A retry naming a different
        declared capacity is refused explicitly: the recorded capacity is the
        in-progress week's truth and a later request may not rewrite it.
        """
        cycle = self._load_cycle(cycle_id)
        self._authorize(principal, cycle.child_id)
        self._require_planner(principal, cycle.child_id)
        alignments = self._repos.alignments.list_for_cycle(cycle_id)
        ledgers = self._repos.capacity_ledgers.list_for_cycle(cycle_id)
        gaps = self._repos.coverage_gaps.list_for_cycle(cycle_id)
        if not alignments and not ledgers and not gaps:
            return None
        if len(ledgers) != 1:
            raise InProgressStateMismatch(
                "an in-progress cycle has an unexpected capacity ledger")
        ledger = ledgers[0]
        if ledger.family_declared_capacity != family_declared_capacity:
            raise InProgressCapacityMismatch(
                "this week's allocation was recorded with a different "
                "family-declared capacity")
        _allocations, expected = self._compute_allocation(
            cycle, candidates, family_declared_capacity)
        want_alignments = sorted(
            (p.activity_instance_ref, p.activity_identity_ref,
             goal_ref.as_key(), role.value, p.alignment_source.value)
            for p in expected.placements for goal_ref, role in p.aligned_goals)
        have_alignments = sorted(
            (a.activity_instance_ref, a.activity_identity_ref,
             a.goal_ref.as_key(), a.role.value, a.alignment_source.value)
            for a in alignments)
        want_gaps = sorted((g.goal_ref.as_key(), g.reason.value)
                           for g in expected.gaps)
        have_gaps = sorted((g.goal_ref.as_key(), g.reason.value) for g in gaps)
        if (have_alignments != want_alignments or have_gaps != want_gaps
                or ledger.allocated_by_planner != expected.placed_count):
            raise InProgressStateMismatch(
                "this week's persisted allocation differs from the expected one")
        return expected

    def _reject_foreign_goals(self, allocations, cycle: WeeklyCycle) -> None:
        """Every allocation must belong to this child AND this focus plan."""
        for allocation in allocations:
            if allocation.child_id != cycle.child_id:
                raise WeeklyValidationError(
                    "allocation belongs to a different child")
            if allocation.focus_plan_id != cycle.owning_focus_plan_id:
                raise WeeklyValidationError(
                    "allocation belongs to a different focus plan")

    def _persist_allocation(self, tx, cycle: WeeklyCycle, allocations,
                            result: AllocationResult) -> None:
        """Write alignments and gaps through the TRANSACTION-scoped repos."""
        by_goal = {a.goal_ref.as_key(): a for a in allocations}
        for placement in result.placements:
            for goal_ref, role in placement.aligned_goals:
                allocation = by_goal.get(goal_ref.as_key())
                tx.alignments.create(ActivityGoalAlignment.create(
                    cycle.cycle_id, cycle.child_id,
                    placement.activity_instance_ref, goal_ref,
                    activity_identity_ref=placement.activity_identity_ref,
                    role=role,
                    alignment_source=placement.alignment_source,
                    milestone_refs=placement.milestone_refs,
                    rule_version=result.rule_version,
                    allocation_id=(allocation.allocation_id
                                   if allocation else None),
                    now=self._stamp()))
        for gap in result.gaps:
            tx.coverage_gaps.create(CoverageGap.create(
                cycle.cycle_id, cycle.child_id, gap.goal_ref, gap.reason,
                capacity_available=gap.capacity_available,
                capacity_required=gap.capacity_required,
                rule_version=result.rule_version, detail=gap.detail,
                now=self._stamp()))

    # =====================================================================
    # Caregiver evidence
    # =====================================================================

    def record_observation(self, principal, cycle_id: str,
                           activity_instance_ref: str, *,
                           local_date: str, attempt_outcome: AttemptOutcome,
                           occurred_at: Optional[datetime] = None,
                           difficulty: Optional[Difficulty] = None,
                           enjoyment: Optional[Enjoyment] = None,
                           assistance: str = "", child_response: str = "",
                           observation_text_ref: str = "",
                           source_feedback_id: str = "",
                           supersedes_source_feedback_id: str = "",
                           request_id: str = "") -> ObservationEvent:
        """Record one attempt. No clinical inference anywhere in this path."""
        cycle = self._load_cycle(cycle_id)
        self._authorize(principal, cycle.child_id)
        self._require_caregiver(principal, "recording an observation")

        if not cycle.covers(local_date):
            raise PracticeDateRejected(
                "local date is outside the cycle it is recorded against")
        plan = self._load_plan(cycle.owning_focus_plan_id)
        # Practice cannot have happened in the future. "Today" is the PLAN's
        # local date (the same zone attribution uses), so an evening practice
        # in Los Angeles is still that evening's date. Corrections pass
        # through here too and obey the same rule.
        from ..domain.clinical_period import local_date_in  # noqa: WPS433
        if local_date > local_date_in(plan.timezone_of_record, self._stamp()):
            raise PracticeDateRejected("the practice date is in the future")
        self._require_instance_in_cycle(cycle, activity_instance_ref)
        if supersedes_source_feedback_id.strip():
            self._require_supersedable(cycle, activity_instance_ref,
                                       supersedes_source_feedback_id)

        event = ObservationEvent.record(
            cycle.child_id, cycle_id, activity_instance_ref,
            local_date=local_date,
            occurred_at=occurred_at or self._stamp(),
            # The plan's timezone of record. Validated at plan creation and
            # never defaulted to UTC — attribution depends on it.
            timezone_of_record=plan.timezone_of_record,
            tz_source=TimezoneSource.PLAN_OF_RECORD,
            attempt_outcome=attempt_outcome,
            difficulty=difficulty, enjoyment=enjoyment,
            assistance=assistance, child_response=child_response,
            observation_text_ref=observation_text_ref,
            source_feedback_id=source_feedback_id,
            supersedes_source_feedback_id=supersedes_source_feedback_id,
            recorded_by_caregiver_id=principal.application_id,
            now=self._stamp())

        # IDEMPOTENCY ON THE SOURCE FEEDBACK ID. P0-A.
        #
        # `source_feedback_id` was stored but enforced nowhere, so a Parent
        # client that retried a request — a tapped button on a flaky
        # connection — produced TWO observation events for one real attempt.
        # That is not a cosmetic duplicate: the adaptation layer counts
        # consecutive signals, so a retried "too hard" could manufacture a
        # threshold the family never reported.
        #
        # When the caller supplies the upstream id, the event id is DERIVED
        # from (child_id, source_feedback_id). The repository is create-only
        # and refuses a duplicate id, so the second write cannot land; the
        # existing event is returned instead, which makes a retry a safe
        # replay rather than an error the client must interpret. Deriving the
        # id rather than claiming separately keeps this in one write, with no
        # transaction boundary to recover across.
        #
        # With no id supplied the behaviour is unchanged — a random event id —
        # because this layer cannot invent an identity the caller did not
        # give it. The Parent Beta path already mints `fb_...` ids, so the
        # bridge has one to pass.
        if source_feedback_id.strip():
            event = replace(event, event_id=observation_event_id_for(
                cycle.child_id, source_feedback_id))
            try:
                self._repos.observation_events.create(event)
            except DuplicateRecord:
                # EXACT REPLAY vs CONFLICTING REUSE. One upstream id must mean
                # one observation. A delivery that repeats the same facts is a
                # retry and replays; a delivery that reuses the id for a
                # DIFFERENT activity, date, outcome or caregiver is a defect in
                # the caller, and silently returning the old event would answer
                # 200 to a request the server did not honour — the client would
                # believe its new reading was stored.
                existing = self._repos.observation_events.get_by_id(
                    event.event_id)
                if not same_observation(existing, event):
                    raise WeeklyConflict(
                        "this source feedback id already records a different "
                        "observation") from None
                return existing
        else:
            self._repos.observation_events.create(event)

        self._audit(AuditAction.OBSERVATION_RECORDED, AuditResult.SUCCESS,
                    RESOURCE_OBSERVATION, principal=principal,
                    child_id=cycle.child_id, resource_id=event.event_id,
                    request_id=request_id, cycle_id=cycle_id,
                    event_id=event.event_id,
                    attempt_outcome=attempt_outcome.value,
                    attribution_month=event.attribution_month)
        return event

    def _require_supersedable(self, cycle: WeeklyCycle,
                              activity_instance_ref: str,
                              supersedes_source_feedback_id: str) -> None:
        """A revision may only replace feedback about the SAME activity. P0-A.

        The superseded event is found by its DERIVED id, so the lookup is
        scoped to this child by construction — `observation_event_id_for`
        mixes the child id in, and an id derived for another child simply does
        not exist here. Cycle and activity are then checked explicitly.

        Without this, one family could retire another family's evidence, or a
        revision about Tuesday's activity could silently drop Monday's reading
        out of the current set. Both would change what the adaptation layer
        counts while leaving every row intact and looking correct.
        """
        superseded_id = observation_event_id_for(
            cycle.child_id, supersedes_source_feedback_id)
        try:
            superseded = self._repos.observation_events.get_by_id(superseded_id)
        except RecordNotFound:
            raise WeeklyValidationError(
                "the superseded feedback is not recorded for this child"
            ) from None
        if superseded.owning_cycle_id != cycle.cycle_id:
            raise WeeklyValidationError(
                "the superseded feedback belongs to another cycle")
        if superseded.activity_instance_ref != activity_instance_ref:
            raise WeeklyValidationError(
                "the superseded feedback is about another activity")

    def resolve_parent_activity_ref(self, principal, cycle_id: str,
                                    activity_ref: str) -> str:
        """The opaque family handle -> the internal placement ref. P0-A.

        The Parent surface emits `activity_ref` and nothing else, so feedback
        arriving from a family names an activity by a handle this layer has to
        translate before `record_observation` can see it. Resolution lives here
        rather than in transport because it needs the repositories AND the same
        authorization the write path uses — a resolver a caller could reach
        without being authorized for the child would be an enumeration oracle
        for other families' placements.

        Resolves ONLY against this cycle's released snapshot, and FAILS CLOSED
        when there is none: before release there is no family-visible week, so
        there is nothing a family could legitimately be giving feedback on.
        """
        cycle = self._load_cycle(cycle_id)
        self._authorize(principal, cycle.child_id)
        self._require_caregiver(principal, "resolving an activity ref")

        snapshots = self._repos.weekly_plan_snapshots.list_for_cycle(cycle_id)
        if not snapshots:
            raise WeeklyValidationError(
                "this cycle has no released plan to resolve against")
        # Release writes exactly one snapshot per cycle and the repository is
        # create-only, so the newest capture is the released week. Sorted so a
        # repeated call cannot depend on query order.
        newest = sorted(snapshots, key=lambda s: s.captured_at)[-1]
        try:
            document = json.loads(newest.resolved_plan_document)
        except ValueError:
            raise WeeklyValidationError(
                "the released plan document is unreadable") from None

        try:
            return resolve_parent_activity_ref(
                document, activity_ref,
                cycle_id=cycle.cycle_id, child_id=cycle.child_id)
        except WeeklyPlanDocumentError as exc:
            # One refusal shape for an unknown handle, a raw internal ref and a
            # foreign cycle alike, so the response cannot be used to tell them
            # apart.
            raise WeeklyValidationError(str(exc)) from None

    def _require_instance_in_cycle(self, cycle: WeeklyCycle,
                                   activity_instance_ref: str) -> None:
        """The instance must be aligned in THIS cycle.

        Fails closed on a cross-cycle or cross-child reference. Without this,
        a caregiver authorized for one child could post evidence against
        another child's activity instance by guessing its reference.
        """
        known = {a.activity_instance_ref
                 for a in self._repos.alignments.list_for_cycle(cycle.cycle_id)}
        if activity_instance_ref not in known:
            raise WeeklyValidationError(
                "activity instance does not belong to this cycle")

    def record_customization(self, principal, cycle_id: str,
                             activity_instance_ref: str,
                             signal_type: CustomizationSignalType, *,
                             source_overlay_ref: str = "",
                             request_id: str = "") -> ParentCustomizationSignal:
        """Record a family plan edit. Never child performance."""
        cycle = self._load_cycle(cycle_id)
        self._authorize(principal, cycle.child_id)
        self._require_caregiver(principal, "recording a plan customization")
        self._require_instance_in_cycle(cycle, activity_instance_ref)

        signal = ParentCustomizationSignal.create(
            cycle_id, cycle.child_id, activity_instance_ref, signal_type,
            actor_id=principal.application_id,
            source_overlay_ref=source_overlay_ref, now=self._stamp())
        self._repos.customization_signals.create(signal)
        self._audit(AuditAction.PLAN_CUSTOMIZATION_RECORDED, AuditResult.SUCCESS,
                    RESOURCE_CUSTOMIZATION, principal=principal,
                    child_id=cycle.child_id, resource_id=signal.signal_id,
                    request_id=request_id, cycle_id=cycle_id,
                    signal_id=signal.signal_id,
                    customization_signal_type=signal_type.value)
        return signal

    def defer_activity(self, principal, cycle_id: str,
                       activity_instance_ref: str, *,
                       suppress_for_cycles: int = 1,
                       request_id: str = "") -> DeferRecord:
        """Save for Later. Suppresses the NEXT cycle; never a retirement."""
        cycle = self._load_cycle(cycle_id)
        self._authorize(principal, cycle.child_id)
        self._require_caregiver(principal, "deferring an activity")
        self._require_instance_in_cycle(cycle, activity_instance_ref)

        identity = self._identity_for_instance(cycle_id, activity_instance_ref)
        record = DeferRecord.create(
            cycle.child_id, activity_instance_ref, identity,
            actor_id=principal.application_id, actor_role=principal.role,
            from_cycle_id=cycle_id,
            from_cycle_sequence=cycle.sequence_in_month,
            suppress_for_cycles=suppress_for_cycles, now=self._stamp())
        self._repos.defer_records.create(record)
        # A defer is also a plan customization: both rows exist because they
        # answer different questions, and the signal is what adaptation reads.
        self._repos.customization_signals.create(
            ParentCustomizationSignal.create(
                cycle_id, cycle.child_id, activity_instance_ref,
                CustomizationSignalType.DEFERRED,
                actor_id=principal.application_id, now=self._stamp()))

        self._audit(AuditAction.ACTIVITY_DEFERRED, AuditResult.SUCCESS,
                    RESOURCE_DEFER, principal=principal, child_id=cycle.child_id,
                    resource_id=record.defer_id, request_id=request_id,
                    cycle_id=cycle_id, defer_id=record.defer_id,
                    suppression_until_cycle=record.suppression_until_cycle)
        return record

    def _identity_for_instance(self, cycle_id: str,
                               activity_instance_ref: str) -> str:
        for alignment in self._repos.alignments.list_for_cycle(cycle_id):
            if alignment.activity_instance_ref == activity_instance_ref:
                return alignment.activity_identity_ref
        raise WeeklyValidationError(
            "activity instance does not belong to this cycle")

    def override_defer(self, principal, defer_id: str, *, reason: str,
                       request_id: str = "") -> DeferRecord:
        """Clinician override of a caregiver defer, with full provenance.

        The ONLY route to early reuse of a deferred activity. `reason` is a
        required keyword with no default, and the caller must be the managing
        clinician. The allocator has no access to this method — section 15: a
        system-only coverage floor must never silently defeat a defer.
        """
        try:
            record = self._repos.defer_records.get_by_id(defer_id)
        except RecordNotFound:
            raise WeeklyConflict("no such defer record") from None

        self._authorize(principal, record.child_id)
        self._require_managing_clinician(principal, record.child_id,
                                         "overriding a defer")
        if record.was_overridden:
            raise WeeklyConflict("this defer has already been overridden")

        overridden = record.with_clinician_override(
            actor_id=principal.application_id, reason=reason, now=self._stamp())
        self._repos.defer_records.update(overridden)
        self._audit(AuditAction.DEFER_OVERRIDDEN, AuditResult.SUCCESS,
                    RESOURCE_DEFER, principal=principal,
                    child_id=record.child_id, resource_id=defer_id,
                    request_id=request_id, defer_id=defer_id,
                    provider_id=principal.application_id)
        return overridden

    # =====================================================================
    # Therapist intervention
    # =====================================================================

    def create_intervention(self, principal, cycle_id: str, *,
                            action: InterventionAction,
                            applies_to: InterventionScope,
                            clinical_rationale: str,
                            target_ref: str = "", guidance_text: str = "",
                            request_id: str = "") -> TherapistIntervention:
        """Record a clinician planning decision. Managing clinician only.

        A CURRENT_PLAN intervention against a released cycle is stored as
        INTENT and does not touch the snapshot. Anything that would require
        rewriting released content raises `ReleasedPlanImmutable`.
        """
        cycle = self._load_cycle(cycle_id)
        self._authorize(principal, cycle.child_id)
        assignment = self._require_managing_clinician(
            principal, cycle.child_id, "creating a planning intervention")

        if target_ref:
            self._require_instance_in_cycle(cycle, target_ref)

        if (applies_to is InterventionScope.CURRENT_PLAN
                and cycle.is_released
                and action in (InterventionAction.REPLACE,
                               InterventionAction.REMOVE_FROM_SCHEDULING)):
            self._audit(AuditAction.THERAPIST_INTERVENTION_CREATED,
                        AuditResult.FAILURE, RESOURCE_INTERVENTION,
                        principal=principal, child_id=cycle.child_id,
                        resource_id=None, request_id=request_id,
                        cycle_id=cycle_id, intervention_action=action.value,
                        intervention_scope=applies_to.value)
            raise ReleasedPlanImmutable(
                "this cycle was released; replacing or removing content would "
                "rewrite what the family already holds — target a future cycle")

        intervention = TherapistIntervention.create(
            cycle.child_id, cycle_id, principal.application_id,
            action=action, applies_to=applies_to,
            clinical_rationale=clinical_rationale, target_ref=target_ref,
            guidance_text=guidance_text,
            managing_assignment_id=assignment.assignment_id,
            now=self._stamp())
        self._repos.interventions.create(intervention)

        if intervention.consumes_capacity:
            self._charge_clinician_capacity(cycle_id, action)

        self._audit(AuditAction.THERAPIST_INTERVENTION_CREATED,
                    AuditResult.SUCCESS, RESOURCE_INTERVENTION,
                    principal=principal, child_id=cycle.child_id,
                    resource_id=intervention.intervention_id,
                    request_id=request_id, cycle_id=cycle_id,
                    intervention_id=intervention.intervention_id,
                    intervention_action=action.value,
                    intervention_scope=applies_to.value,
                    provider_id=principal.application_id,
                    assignment_id=assignment.assignment_id)
        return intervention

    def _charge_clinician_capacity(self, cycle_id: str,
                                   action: InterventionAction) -> None:
        """A clinician-added activity consumes family capacity. Section 18.

        Records overage rather than removing anything the family already
        received. Future-cycle generation rebalances.
        """
        ledgers = self._repos.capacity_ledgers.list_for_cycle(cycle_id)
        if not ledgers:
            return
        ledger = ledgers[0]
        self._repos.capacity_ledgers.update(
            ledger.with_clinician_add(
                1, reason=f"clinician_{action.value}", now=self._stamp()))

    # =====================================================================
    # Week N -> Week N+1
    # =====================================================================

    def generate_next_cycle(self, principal, from_cycle_id: str,
                            candidates: Sequence[CandidateActivity], *,
                            family_declared_capacity: int,
                            request_id: str = ""
                            ) -> Tuple[WeeklyCycle, AllocationResult,
                                       AdaptationRecord]:
        """Generate cycle N+1 from cycle N's evidence. General in N.

        Nothing here is specific to cycle 2: the sequence is read from the
        predecessor and incremented.
        """
        previous = self._load_cycle(from_cycle_id)
        self._authorize(principal, previous.child_id)
        self._require_planner(principal, previous.child_id)

        plan = self._require_active_plan(previous.owning_focus_plan_id)
        next_sequence = previous.sequence_in_month + 1

        alignments = self._repos.alignments.list_for_cycle(from_cycle_id)
        events = self._repos.observation_events.list_for_cycle(from_cycle_id)
        signals = self._repos.customization_signals.list_for_cycle(from_cycle_id)
        defers = self._repos.defer_records.list_for_child(previous.child_id)
        gaps = self._repos.coverage_gaps.list_for_cycle(from_cycle_id)
        future = [i for i in self._repos.interventions.list_for_cycle(from_cycle_id)
                  if i.applies_to is InterventionScope.FUTURE_CYCLE]

        adaptation = plan_adaptation(
            alignments, events=events, customization_signals=signals,
            defer_records=defers, interventions=future, coverage_gaps=gaps,
            next_cycle_sequence=next_sequence)

        cycle = self.create_cycle(
            principal, previous.owning_focus_plan_id,
            sequence_in_month=next_sequence,
            predecessor_cycle_id=from_cycle_id,
            generation_reason=GenerationReason.SEQUENTIAL,
            request_id=request_id)

        # Suppressed identities are excluded from the candidate pool rather
        # than filtered afterwards, so a coverage floor can never reach one.
        usable = [c for c in candidates
                  if c.activity_identity_ref
                  not in adaptation.suppressed_identity_refs]
        result = self.allocate_cycle(
            principal, cycle.cycle_id, usable,
            family_declared_capacity=family_declared_capacity,
            request_id=request_id)

        record = AdaptationRecord.create(
            previous.child_id, previous.owning_focus_plan_id,
            from_cycle_id, cycle.cycle_id,
            normalized_signals=adaptation.signals,
            # P0-B1: only CURRENT observations are evidence; a superseded
            # submission is excluded here exactly as it is from the engine.
            evidence_event_ids=tuple(sorted(
                e.event_id for e in current_observations(tuple(events)))),
            customization_signal_ids=tuple(sorted(s.signal_id for s in signals)),
            defer_record_ids=tuple(sorted(
                d.defer_id for d in defers
                if d.suppresses(next_sequence) and not d.was_overridden)),
            rule_version=ADAPTATION_RULE_VERSION,
            origin=adaptation.origin,
            intervention_id=(future[0].intervention_id if future and
                             adaptation.origin is not AdaptationOrigin.AUTOMATIC
                             else None),
            goal_alignment_before=tuple(sorted(
                a.alignment_id for a in alignments)),
            goal_alignment_after=tuple(sorted(
                a.alignment_id for a in
                self._repos.alignments.list_for_cycle(cycle.cycle_id))),
            coverage_gaps=tuple(sorted(g.gap_id for g in gaps)),
            resulting_change=describe_change(adaptation),
            now=self._stamp())
        self._repos.adaptation_records.create(record)
        self._repos.weekly_cycles.update(
            cycle.with_adaptation(record.record_id, now=self._stamp()))

        self._audit(AuditAction.ADAPTATION_RECORDED, AuditResult.SUCCESS,
                    RESOURCE_ADAPTATION, principal=principal,
                    child_id=previous.child_id, resource_id=record.record_id,
                    request_id=request_id,
                    adaptation_record_id=record.record_id,
                    cycle_id=cycle.cycle_id,
                    adaptation_origin=adaptation.origin.value,
                    signal_count=len(adaptation.signals),
                    rule_version=ADAPTATION_RULE_VERSION)
        return cycle, result, record

    # =====================================================================
    # P0-B1: record why an adaptive Week N+1 contains what it does
    # =====================================================================

    def record_week_adaptation(self, principal, from_cycle_id: str,
                               to_cycle_id: str, *, policy_outcome,
                               selected_template_ids: Sequence[str],
                               repeated_template_ids: Sequence[str],
                               excluded_themes: Sequence[str],
                               goal_proofs: Sequence[Any],
                               developmental_movement: Any = None,
                               request_id: str = ""):
        """Write, or VERIFY and resume, the AdaptationRecord + P0-B1 decision.

        P0-B2a. When the plan carries a developmental placement, the week's
        `DevelopmentalMovement` (moved or not) is the THIRD row of the same
        transaction, and is verified on resume exactly like the other two. A
        plan without a placement passes None and nothing about P0-B1 changes.

        Called by the adaptive release composition AFTER the new cycle has been
        allocated and BEFORE it is snapshotted, so a released week always has
        its explanation.

        ## One transaction, including the cycle link (P0-B1 hardening)

        The AdaptationRecord, the WeeklyAdaptationDecision AND the cycle's
        `adaptation_record_id` link commit together. The cycle is read inside
        the transaction BEFORE any write (Firestore requires reads first), then
        written with the transaction-safe `overwrite`. So "decision without its
        record", "record without its decision" and "explanation without its
        cycle link" cannot be produced by this method.

        ## Idempotent resume

        If a decision for this cycle already exists, nothing new is created.
        The record and decision are RECOMPUTED from the same inputs and must
        match the stored ones exactly (ids and timestamps aside); a stored
        state that differs is refused, never overwritten. A stored explanation
        whose cycle link is missing — not producible by this version, but
        possible from an earlier interrupted one — is linked through the same
        transaction-safe write, and only if the cycle is unlinked.

        The authorization is the planning rule, unchanged: only this child's
        managing clinician (or, with none, a caregiver) may plan the week.
        """
        from dataclasses import replace as _replace  # noqa: WPS433

        from ..domain.adaptation_decision import (  # noqa: WPS433
            WeeklyAdaptationDecision,
        )

        previous = self._load_cycle(from_cycle_id)
        cycle = self._load_cycle(to_cycle_id)
        self._authorize(principal, cycle.child_id)
        self._require_planner(principal, cycle.child_id)
        if previous.child_id != cycle.child_id:
            raise WeeklyValidationError("the two cycles belong to different children")
        if cycle.predecessor_cycle_id != previous.cycle_id:
            raise WeeklyValidationError(
                "an adaptation must explain a cycle from its own predecessor")
        if cycle.is_released:
            raise ReleasedPlanImmutable(
                "a released cycle's explanation cannot be written afterwards")

        alignments = self._repos.alignments.list_for_cycle(from_cycle_id)
        events = self._repos.observation_events.list_for_cycle(from_cycle_id)
        signals = self._repos.customization_signals.list_for_cycle(from_cycle_id)
        defers = self._repos.defer_records.list_for_child(previous.child_id)
        gaps = self._repos.coverage_gaps.list_for_cycle(from_cycle_id)
        future = [i for i in self._repos.interventions.list_for_cycle(from_cycle_id)
                  if i.applies_to is InterventionScope.FUTURE_CYCLE]
        adaptation = plan_adaptation(
            alignments, events=events, customization_signals=signals,
            defer_records=defers, interventions=future, coverage_gaps=gaps,
            next_cycle_sequence=cycle.sequence_in_month)

        tally: Dict[str, int] = {}
        for decision in policy_outcome.decisions:
            tally[decision.branch.value] = tally.get(decision.branch.value, 0) + 1
        p0b = "; ".join(f"{k}={v}" for k, v in sorted(tally.items()))
        record = AdaptationRecord.create(
            cycle.child_id, cycle.owning_focus_plan_id,
            from_cycle_id, cycle.cycle_id,
            normalized_signals=adaptation.signals,
            evidence_event_ids=tuple(policy_outcome.current_event_ids),
            customization_signal_ids=tuple(sorted(s.signal_id for s in signals)),
            defer_record_ids=tuple(sorted(
                d.defer_id for d in defers
                if d.suppresses(cycle.sequence_in_month)
                and not d.was_overridden)),
            rule_version=ADAPTATION_RULE_VERSION,
            origin=adaptation.origin,
            intervention_id=(future[0].intervention_id if future and
                             adaptation.origin is not AdaptationOrigin.AUTOMATIC
                             else None),
            goal_alignment_before=tuple(sorted(
                a.alignment_id for a in alignments)),
            goal_alignment_after=tuple(sorted(
                a.alignment_id for a in
                self._repos.alignments.list_for_cycle(cycle.cycle_id))),
            coverage_gaps=tuple(sorted(g.gap_id for g in gaps)),
            resulting_change=f"{describe_change(adaptation)}; p0b: {p0b or 'none'}",
            now=self._stamp())
        decision = WeeklyAdaptationDecision.create(
            child_id=cycle.child_id, focus_plan_id=cycle.owning_focus_plan_id,
            from_cycle_id=from_cycle_id, to_cycle_id=cycle.cycle_id,
            adaptation_record_id=record.record_id,
            activity_decisions=policy_outcome.decisions,
            current_event_ids=policy_outcome.current_event_ids,
            superseded_event_ids=policy_outcome.superseded_event_ids,
            selected_template_ids=selected_template_ids,
            repeated_template_ids=repeated_template_ids,
            excluded_themes=excluded_themes,
            goal_proofs=goal_proofs, now=self._stamp())

        # ---- resume: an explanation for this cycle already exists ----------
        stored = self._repos.adaptation_decisions.find_for_cycle(cycle.cycle_id)
        records_for_cycle = [
            r for r in self._repos.adaptation_records.list_for_child(
                cycle.child_id) if r.to_cycle_id == cycle.cycle_id]
        if stored is not None:
            try:
                stored_record = self._repos.adaptation_records.get_by_id(
                    stored.adaptation_record_id)
            except RecordNotFound:
                raise InProgressStateMismatch(
                    "a stored decision names a missing adaptation record"
                ) from None
            if [r.record_id for r in records_for_cycle] != \
                    [stored_record.record_id]:
                raise InProgressStateMismatch(
                    "this cycle has more than one adaptation record")
            expected_record = _replace(record, record_id=stored_record.record_id,
                                       created_at=stored_record.created_at)
            expected_decision = _replace(
                decision, adaptation_record_id=stored.adaptation_record_id,
                created_at=stored.created_at)
            if expected_record != stored_record:
                raise InProgressStateMismatch(
                    "the stored adaptation record differs from the expected one")
            if expected_decision != stored:
                raise InProgressStateMismatch(
                    "the stored adaptation decision differs from the expected one")
            self._verify_movement(cycle.cycle_id, developmental_movement)
            if cycle.adaptation_record_id == stored_record.record_id:
                return stored_record, stored

            def _link(store):
                # The ONE place the link rule is enforced: inside the
                # transaction, so a concurrent writer cannot slip between the
                # check and the write. A cycle already linked to anything else
                # is refused, never re-pointed.
                tx = self._repos_factory(store)
                current = tx.weekly_cycles.get_by_id(cycle.cycle_id)
                if current.is_released or current.adaptation_record_id:
                    raise InProgressStateMismatch(
                        "the cycle links a different adaptation record")
                tx.weekly_cycles.overwrite(current.with_adaptation(
                    stored_record.record_id, now=self._stamp()))

            self._repos.store.run_in_transaction(_link)
            return stored_record, stored

        if records_for_cycle or cycle.adaptation_record_id is not None:
            raise InProgressStateMismatch(
                "this cycle has adaptation state but no decision")
        if self._repos.developmental_movements.find_for_cycle(
                cycle.cycle_id) is not None:
            raise InProgressStateMismatch(
                "this cycle has a developmental movement but no decision")
        if developmental_movement is not None and (
                developmental_movement.to_cycle_id != cycle.cycle_id
                or developmental_movement.from_cycle_id != from_cycle_id):
            raise WeeklyValidationError(
                "a developmental movement must explain this cycle")

        # ---- first write: record + decision + cycle link, atomically -------
        def _write(store):
            tx = self._repos_factory(store)
            current = tx.weekly_cycles.get_by_id(cycle.cycle_id)  # read first
            if current.is_released or current.adaptation_record_id:
                raise InProgressStateMismatch(
                    "the cycle changed before its explanation was written")
            tx.adaptation_records.create(record)
            tx.adaptation_decisions.create(decision)
            if developmental_movement is not None:
                tx.developmental_movements.create(developmental_movement)
            tx.weekly_cycles.overwrite(
                current.with_adaptation(record.record_id, now=self._stamp()))
            return decision

        try:
            self._repos.store.run_in_transaction(_write)
        except (DocumentStoreError, DuplicateRecord):
            raise WeeklyConflict(
                "this cycle already has an adaptation decision") from None

        self._audit(AuditAction.ADAPTATION_RECORDED, AuditResult.SUCCESS,
                    RESOURCE_ADAPTATION, principal=principal,
                    child_id=cycle.child_id, resource_id=record.record_id,
                    request_id=request_id,
                    adaptation_record_id=record.record_id,
                    cycle_id=cycle.cycle_id,
                    adaptation_origin=adaptation.origin.value,
                    signal_count=len(adaptation.signals),
                    rule_version=ADAPTATION_RULE_VERSION)
        return record, decision

    def _verify_movement(self, cycle_id: str, expected) -> None:
        """P0-B2a resume: the stored movement must be EXACTLY the recomputed
        one (its timestamp aside), and must exist iff one is expected."""
        from dataclasses import replace as _replace  # noqa: WPS433

        stored = self._repos.developmental_movements.find_for_cycle(cycle_id)
        if expected is None and stored is None:
            return
        if expected is None or stored is None:
            raise InProgressStateMismatch(
                "the stored developmental movement differs from the expected one")
        if _replace(expected, created_at=stored.created_at) != stored:
            raise InProgressStateMismatch(
                "the stored developmental movement differs from the expected one")

    # =====================================================================
    # Reads
    # =====================================================================

    def get_cycle(self, principal, cycle_id: str) -> WeeklyCycle:
        cycle = self._load_cycle(cycle_id)
        self._authorize(principal, cycle.child_id)
        return cycle

    def list_cycles(self, principal, focus_plan_id: str) -> List[WeeklyCycle]:
        plan = self._load_plan(focus_plan_id)
        self._authorize(principal, plan.child_id)
        return self._repos.weekly_cycles.list_for_plan(focus_plan_id)

    def list_alignments(self, principal, cycle_id: str
                        ) -> List[ActivityGoalAlignment]:
        cycle = self._load_cycle(cycle_id)
        self._authorize(principal, cycle.child_id)
        return self._repos.alignments.list_for_cycle(cycle_id)

    def list_coverage_gaps(self, principal, cycle_id: str) -> List[CoverageGap]:
        cycle = self._load_cycle(cycle_id)
        self._authorize(principal, cycle.child_id)
        return self._repos.coverage_gaps.list_for_cycle(cycle_id)

    def list_observations(self, principal, cycle_id: str
                          ) -> List[ObservationEvent]:
        cycle = self._load_cycle(cycle_id)
        self._authorize(principal, cycle.child_id)
        return self._repos.observation_events.list_for_cycle(cycle_id)

    def capacity_for(self, principal, cycle_id: str) -> Optional[CapacityLedger]:
        cycle = self._load_cycle(cycle_id)
        self._authorize(principal, cycle.child_id)
        ledgers = self._repos.capacity_ledgers.list_for_cycle(cycle_id)
        return ledgers[0] if ledgers else None

    def coverage_summary(self, principal, focus_plan_id: str, *,
                         attribution_month: Optional[str] = None):
        """Totals and per-goal attributions across the month's cycles.

        Attribution is by each event's LOCAL month, so a cycle spanning a
        boundary contributes each day to the month that day falls in.
        """
        from .counting import summarize

        plan = self._load_plan(focus_plan_id)
        self._authorize(principal, plan.child_id)
        alignments: List[ActivityGoalAlignment] = []
        events: List[ObservationEvent] = []
        for cycle in self._repos.weekly_cycles.list_for_plan(focus_plan_id):
            alignments.extend(self._repos.alignments.list_for_cycle(cycle.cycle_id))
            events.extend(
                self._repos.observation_events.list_for_cycle(cycle.cycle_id))
        return summarize(alignments, events, attribution_month=attribution_month)
