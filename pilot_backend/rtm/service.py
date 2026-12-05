"""pilot_backend/rtm/service.py — the only writer of the RTM layer.

Every operation begins with the unchanged 0.2 child-access gate and ends with
an audit event, exactly as every prior slice does. No method takes a role, uid
or actor id as a parameter — the principal is the only source of identity,
asserted structurally by the same test that has guarded every slice since
0.4A.

## One owner, throughout

Every clinician-facing write requires the caller to BE the child's ACTIVE
managing clinician. A connected but non-managing provider is refused; a
caregiver is refused. Caregivers own observation evidence (0.4D/E) and never
clinical documentation, review, action or time.

## An open episode never follows a change of managing clinician

Each operation re-checks that the episode's `managing_provider_id` is still
the active assignment holder. If the assignment has moved, every write
against that episode raises `EpisodeTransferRefused` — the clinician must
close it explicitly and open a new one. Silently continuing would move a
course of treatment between clinicians with nothing in the record saying so.

## Finalizing a month does not close an episode

`finalize_period` writes only to the period. The episode is not read for
mutation and not written. Two separate records, two separate terminal
actions, and a test asserts the episode is still OPEN afterwards.

## Derived summaries are regenerated, never edited

`generate_evidence_summary` and `generate_coding_assistance` mint a new record
each time. Confirming or rejecting coding assistance records a decision beside
the generated candidates and leaves them byte-identical.
"""

from __future__ import annotations

import json
from datetime import datetime, timezone
from typing import List, Optional, Sequence, Tuple

from ..audit.events import AuditAction, AuditResult
from ..authz.decisions import AccessDecision
from ..authz.policy import authorize_child_access
from ..coding.rules import (
    CODING_RULE_SET_ID,
    CODING_RULE_VERSION,
    CodingInputs,
    ConfirmationStatus,
    evaluate,
)
from ..domain.clinical_period import local_date_in
from ..domain.goals import GoalRef, require_clinical_goal_ref
from ..domain.identity_claims import ClaimKind, IdentityClaim, key_digest
from ..domain.month_end import MonthEndReport, ReportSection, SectionContent
from ..domain.monthly_plan import MonthlyPlanState, month_bounds, validate_cycle_month
from ..domain.observation import attribution_month_for, current_observations
from ..domain.roles import ActorRole
from ..domain.rtm import (
    EpisodeStatus,
    PeriodStatus,
    RegulatoryStatus,
    RTMEpisode,
    RTMMonitoringPeriod,
    RTMTechnology,
)
from ..domain.rtm_documentation import (
    ClinicalAction,
    ClinicalActionType,
    InteractionModality,
    ParticipantType,
    SynchronousInteraction,
    TherapistReview,
    TimeEntry,
    documented_minutes,
)
from ..domain.rtm_summary import CodingAssistanceSummary, RTMEvidenceSummary
from ..domain.weekly_plan_document import WEEKLY_PLAN_DOCUMENT_SCHEMA
from ..persistence.document_store import DocumentStoreError
from ..repository.interface import DuplicateRecord, RecordNotFound
from .errors import (
    EpisodeTransferRefused,
    FinalizedRecordImmutable,
    RTMAuthorizationError,
    RTMConflict,
    RTMTimezoneInconsistent,
    RTMValidationError,
)
from .evidence import derive_evidence_summary
from .reporting import build_sections

RESOURCE_EPISODE = "rtm_episode"
RESOURCE_PERIOD = "rtm_monitoring_period"
RESOURCE_TECHNOLOGY = "rtm_technology"
RESOURCE_REVIEW = "therapist_review"
RESOURCE_ACTION = "clinical_action"
RESOURCE_TIME = "time_entry"
RESOURCE_INTERACTION = "synchronous_interaction"
RESOURCE_EVIDENCE = "rtm_evidence_summary"
RESOURCE_CODING = "coding_assistance_summary"
RESOURCE_REPORT = "month_end_report"


def _default_repos_factory(store):
    from ..persistence.firestore_repos import FirestoreRepositories

    return FirestoreRepositories(store)


class RTMService:
    """Authorized reads and writes for RTM evidence and reporting."""

    def __init__(self, *, repos, recorder=None, now=None,
                 repos_factory=None) -> None:
        self._repos = repos
        self._recorder = recorder
        self._repos_factory = repos_factory or _default_repos_factory
        self._now = now

    def _stamp(self) -> datetime:
        return self._now() if self._now else datetime.now(timezone.utc)

    # -- gates --------------------------------------------------------------

    def _authorize(self, principal, child_id: str) -> AccessDecision:
        decision = authorize_child_access(principal, child_id, self._repos)
        if not decision.allowed:
            raise RTMAuthorizationError(
                f"not permitted for this child ({decision.denial.value})")
        return decision

    def _require_managing_clinician(self, principal, child_id: str, what: str):
        """The caller must BE this child's active managing clinician."""
        if principal.role is not ActorRole.PROVIDER:
            raise RTMAuthorizationError(f"{what} requires a provider")
        active = self._repos.managing_clinicians.list_for_child(child_id)
        if len(active) > 1:
            raise RTMConflict("more than one active managing clinician")
        if not active:
            raise RTMConflict("this child has no active managing clinician")
        assignment = active[0]
        if assignment.provider_id != principal.application_id:
            raise RTMAuthorizationError(
                f"{what} requires this child's managing clinician")
        return assignment

    def _require_episode_owner(self, principal, episode: RTMEpisode, what: str):
        """Authorize AND refuse a silently transferred episode.

        An episode whose managing clinician has changed cannot be written to
        at all. The clinician must close it and open a new one.
        """
        self._authorize(principal, episode.child_id)
        assignment = self._require_managing_clinician(
            principal, episode.child_id, what)
        if episode.managing_provider_id != assignment.provider_id:
            raise EpisodeTransferRefused(
                "this episode belongs to a previous managing clinician; close "
                "it explicitly and open a new episode")
        return assignment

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

    def _load_episode(self, episode_id: str) -> RTMEpisode:
        try:
            return self._repos.rtm_episodes.get_by_id(episode_id)
        except RecordNotFound:
            raise RTMConflict("no such RTM episode") from None

    def _load_period(self, period_id: str) -> RTMMonitoringPeriod:
        try:
            return self._repos.rtm_periods.get_by_id(period_id)
        except RecordNotFound:
            raise RTMConflict("no such monitoring period") from None

    def _open_period_for_write(self, principal, period_id: str, what: str
                               ) -> Tuple[RTMMonitoringPeriod, RTMEpisode]:
        """Load a period that may still accept evidence, with its episode."""
        period = self._load_period(period_id)
        episode = self._load_episode(period.episode_id)
        self._require_episode_owner(principal, episode, what)
        if period.is_finalized:
            raise FinalizedRecordImmutable(
                "this period is finalized; amend rather than add evidence")
        return period, episode

    # =====================================================================
    # Episode
    # =====================================================================

    def open_episode(self, principal, child_id: str,
                     goal_refs: Sequence[GoalRef], *,
                     request_id: str = "") -> RTMEpisode:
        """Open an episode. Clinical goals only, all for this child."""
        self._authorize(principal, child_id)
        assignment = self._require_managing_clinician(
            principal, child_id, "opening an RTM episode")

        if not goal_refs:
            raise RTMValidationError(
                "an RTM episode requires at least one clinical goal")
        for ref in goal_refs:
            # A caregiver-approved goal cannot satisfy this. Different TYPES.
            require_clinical_goal_ref(ref)
            try:
                goal = self._repos.clinical_goals.get_by_id(ref.goal_id)
            except RecordNotFound:
                raise RTMValidationError("no such clinical goal") from None
            if goal.child_id != child_id:
                raise RTMValidationError(
                    "clinical goal belongs to a different child")

        for existing in self._repos.rtm_episodes.list_for_child(child_id):
            if existing.is_open:
                raise RTMConflict("this child already has an open RTM episode")

        episode = RTMEpisode.open(
            child_id, principal.application_id, assignment.practice_id,
            tuple(goal_refs), actor_id=principal.application_id,
            managing_assignment_id=assignment.assignment_id,
            now=self._stamp())
        self._repos.rtm_episodes.create(episode)

        self._audit(AuditAction.RTM_EPISODE_OPENED, AuditResult.SUCCESS,
                    RESOURCE_EPISODE, principal=principal, child_id=child_id,
                    resource_id=episode.episode_id, request_id=request_id,
                    episode_id=episode.episode_id,
                    goal_count=len(goal_refs),
                    provider_id=principal.application_id,
                    assignment_id=assignment.assignment_id,
                    practice_id=assignment.practice_id)
        return episode

    def close_episode(self, principal, episode_id: str, *, reason: str,
                      request_id: str = "") -> RTMEpisode:
        """Close an episode. Explicit clinician action, with a reason.

        `reason` is a required keyword with no default. Note that this is the
        ONLY thing that closes an episode: finalizing a month does not.
        """
        episode = self._load_episode(episode_id)
        self._authorize(principal, episode.child_id)
        # Deliberately NOT _require_episode_owner: closing is the sanctioned
        # route out of a transferred episode, so the new managing clinician
        # must be able to close one opened by their predecessor.
        self._require_managing_clinician(principal, episode.child_id,
                                         "closing an RTM episode")

        closed = episode.close(actor_id=principal.application_id,
                               reason=reason, now=self._stamp())
        self._repos.rtm_episodes.update(closed)
        self._audit(AuditAction.RTM_EPISODE_CLOSED, AuditResult.SUCCESS,
                    RESOURCE_EPISODE, principal=principal,
                    child_id=episode.child_id, resource_id=episode_id,
                    request_id=request_id, episode_id=episode_id,
                    provider_id=principal.application_id)
        return closed

    def declare_technology(self, principal, episode_id: str,
                           product_descriptor: str, *,
                           technology_version: str = "",
                           attestation_ref: str = "",
                           request_id: str = "") -> RTMTechnology:
        """Record the monitoring technology. Status is always UNDER_REVIEW."""
        episode = self._load_episode(episode_id)
        self._require_episode_owner(principal, episode,
                                    "declaring RTM technology")

        technology = RTMTechnology.declare(
            episode_id, episode.child_id, product_descriptor,
            technology_version=technology_version,
            attestation_ref=attestation_ref, now=self._stamp())
        self._repos.rtm_technologies.create(technology)
        self._audit(AuditAction.RTM_TECHNOLOGY_DECLARED, AuditResult.SUCCESS,
                    RESOURCE_TECHNOLOGY, principal=principal,
                    child_id=episode.child_id,
                    resource_id=technology.technology_id,
                    request_id=request_id, episode_id=episode_id,
                    technology_id=technology.technology_id,
                    regulatory_status=technology.regulatory_status.value)
        return technology

    # =====================================================================
    # Monitoring period
    # =====================================================================

    def open_period(self, principal, episode_id: str, focus_plan_id: str, *,
                    cycle_month: str,
                    request_id: str = "") -> RTMMonitoringPeriod:
        """Open one BILLING calendar month. Wins a claim on (episode, month).

        RTM billing-evidence v2. `cycle_month` is the requested billing month,
        EXPLICIT — never inferred from a clinical plan's month label, so a
        month can be opened when no plan carries its label, when a plan
        crosses into it, or when two rolling plans contribute to it.

        `focus_plan_id` is OPENING PROVENANCE and the source of the period's
        `timezone_of_record`. It does NOT scope evidence: `_gather` reads every
        current observation attributed to the month, whichever plan owned it.

        Timezone rule (founder decision): the period may take its zone from
        the opening plan ONLY because every clinician-approved plan of the
        child must agree (`activate_plan` refuses a second zone). Should any
        approved plan of the child disagree with the opening plan — legacy
        data, or a draft opened against — this refuses rather than pick.
        """
        episode = self._load_episode(episode_id)
        self._require_episode_owner(principal, episode,
                                    "opening a monitoring period")
        if not episode.is_open:
            raise RTMConflict("a closed episode cannot gain a new period")

        try:
            plan = self._repos.focus_plans.get_by_id(focus_plan_id)
        except RecordNotFound:
            raise RTMValidationError("no such monthly focus plan") from None
        if plan.child_id != episode.child_id:
            raise RTMValidationError(
                "focus plan belongs to a different child")
        self._require_one_child_timezone(episode.child_id,
                                         plan.timezone_of_record)

        try:
            month = validate_cycle_month(cycle_month)
        except ValueError:
            raise RTMValidationError("not a valid billing month") from None
        draft = RTMMonitoringPeriod.create(
            episode_id, episode.child_id, focus_plan_id, month,
            plan.timezone_of_record, now=self._stamp())

        # Write-time uniqueness, the 0.4A mechanism. Generation read OUTSIDE
        # the transaction: a stale value cannot create a second winner, only
        # a collision, and a collision is the refusal we want.
        parts = (episode_id, month)
        generation = self._repos.identity_claims.next_generation(
            ClaimKind.RTM_MONITORING_PERIOD, key_digest(*parts))

        def _acquire(store):
            tx = self._repos_factory(store)
            claim = IdentityClaim.build(
                ClaimKind.RTM_MONITORING_PERIOD, parts, generation,
                holder_ref=draft.period_id, child_id=episode.child_id,
                actor_id=principal.application_id, now=self._stamp())
            tx.identity_claims.claim(claim)
            persisted = draft.activate(claim_id=claim.claim_id,
                                       now=self._stamp())
            tx.rtm_periods.create(persisted)
            return persisted

        try:
            period = self._repos.store.run_in_transaction(_acquire)
        except (DuplicateRecord, DocumentStoreError):
            self._audit(AuditAction.RTM_PERIOD_OPENED, AuditResult.FAILURE,
                        RESOURCE_PERIOD, principal=principal,
                        child_id=episode.child_id, resource_id=None,
                        request_id=request_id, episode_id=episode_id,
                        cycle_month=month)
            raise RTMConflict(
                "a monitoring period already exists for this episode-month"
            ) from None

        self._audit(AuditAction.RTM_PERIOD_OPENED, AuditResult.SUCCESS,
                    RESOURCE_PERIOD, principal=principal,
                    child_id=episode.child_id, resource_id=period.period_id,
                    request_id=request_id, episode_id=episode_id,
                    period_id=period.period_id, cycle_month=month,
                    focus_plan_id=focus_plan_id,
                    claim_id=period.uniqueness_claim_id,
                    claim_kind=ClaimKind.RTM_MONITORING_PERIOD.value)
        return period

    def finalize_period(self, principal, period_id: str, *,
                        request_id: str = "") -> RTMMonitoringPeriod:
        """Finalize the MONTH. The episode is deliberately left untouched."""
        period, episode = self._open_period_for_write(
            principal, period_id, "finalizing a monitoring period")

        finalized = period.finalize(actor_id=principal.application_id,
                                    now=self._stamp())
        self._repos.rtm_periods.update(finalized)
        self._audit(AuditAction.RTM_PERIOD_FINALIZED, AuditResult.SUCCESS,
                    RESOURCE_PERIOD, principal=principal,
                    child_id=period.child_id, resource_id=period_id,
                    request_id=request_id, period_id=period_id,
                    episode_id=period.episode_id,
                    cycle_month=period.cycle_month,
                    period_status=finalized.status.value)
        return finalized

    # =====================================================================
    # Clinical documentation
    # =====================================================================

    def record_review(self, principal, period_id: str, *,
                      clinical_interpretation: str,
                      reviewed_event_ids: Sequence[str] = (),
                      reviewed_cycle_ids: Sequence[str] = (),
                      request_id: str = "") -> TherapistReview:
        """Record clinician interpretation. May stand alone, with no action."""
        period, _ = self._open_period_for_write(
            principal, period_id, "recording a therapist review")
        self._require_events_in_period(period, reviewed_event_ids)

        review = TherapistReview.create(
            period_id, period.child_id, principal.application_id,
            clinical_interpretation=clinical_interpretation,
            reviewed_event_ids=tuple(reviewed_event_ids),
            reviewed_cycle_ids=tuple(reviewed_cycle_ids),
            now=self._stamp())
        self._repos.therapist_reviews.create(review)
        self._audit(AuditAction.THERAPIST_REVIEW_RECORDED, AuditResult.SUCCESS,
                    RESOURCE_REVIEW, principal=principal,
                    child_id=period.child_id, resource_id=review.review_id,
                    request_id=request_id, period_id=period_id,
                    review_id=review.review_id,
                    reviewed_event_count=len(reviewed_event_ids),
                    provider_id=principal.application_id)
        return review

    def _require_events_in_period(self, period: RTMMonitoringPeriod,
                                  event_ids: Sequence[str]) -> None:
        """Every referenced event must be CURRENT evidence of this period.

        RTM billing-evidence v2: the child's, attributed to the period's
        billing month by its own local date, and not superseded by a later
        correction — from ANY clinical plan. Fails closed on a cross-child,
        cross-month or superseded reference, and on an id that does not exist,
        so a guessed id cannot attach another child's evidence to a review.
        """
        if not event_ids:
            return
        current = {e.event_id for e in self._current_month_events(period)}
        if not set(event_ids) <= current:
            raise RTMValidationError(
                "referenced observation events are not current evidence of "
                "this period")

    def record_clinical_action(self, principal, review_id: str, *,
                               action_type: ClinicalActionType,
                               narrative: str,
                               request_id: str = "") -> ClinicalAction:
        try:
            review = self._repos.therapist_reviews.get_by_id(review_id)
        except RecordNotFound:
            raise RTMConflict("no such therapist review") from None
        period, _ = self._open_period_for_write(
            principal, review.period_id, "recording a clinical action")

        action = ClinicalAction.create(
            review_id, period.period_id, period.child_id,
            principal.application_id, action_type=action_type,
            narrative=narrative, now=self._stamp())
        self._repos.clinical_actions.create(action)
        self._audit(AuditAction.CLINICAL_ACTION_RECORDED, AuditResult.SUCCESS,
                    RESOURCE_ACTION, principal=principal,
                    child_id=period.child_id, resource_id=action.action_id,
                    request_id=request_id, period_id=period.period_id,
                    review_id=review_id, action_id=action.action_id,
                    clinical_action_type=action_type.value,
                    provider_id=principal.application_id)
        return action

    def record_time(self, principal, period_id: str, *, local_date: str,
                    minutes: int, activity_description: str,
                    source_review_id: Optional[str] = None,
                    source_action_id: Optional[str] = None,
                    request_id: str = "") -> TimeEntry:
        """Record MANUALLY entered treatment-management minutes.

        There is no automatic source anywhere in this path: `TimeEntryMethod`
        has one member and the service never infers a duration.
        """
        period, _ = self._open_period_for_write(
            principal, period_id, "recording treatment-management time")
        self._require_date_in_period(period, local_date)

        entry = TimeEntry.record(
            period_id, period.child_id, principal.application_id,
            local_date=local_date,
            timezone_of_record=period.timezone_of_record,
            minutes=minutes, activity_description=activity_description,
            source_review_id=source_review_id,
            source_action_id=source_action_id, now=self._stamp())
        self._repos.time_entries.create(entry)
        self._audit(AuditAction.TIME_ENTRY_RECORDED, AuditResult.SUCCESS,
                    RESOURCE_TIME, principal=principal,
                    child_id=period.child_id, resource_id=entry.time_entry_id,
                    request_id=request_id, period_id=period_id,
                    time_entry_id=entry.time_entry_id, minutes=minutes,
                    entry_method=entry.entry_method.value,
                    provider_id=principal.application_id)
        return entry

    def correct_time(self, principal, time_entry_id: str, *, minutes: int,
                     reason: str, activity_description: str = "",
                     request_id: str = "") -> TimeEntry:
        """Supersede a time entry. The original row is RETAINED.

        Totals count only entries nothing supersedes, so a correction cannot
        double-count the minutes it was meant to fix.
        """
        try:
            original = self._repos.time_entries.get_by_id(time_entry_id)
        except RecordNotFound:
            raise RTMConflict("no such time entry") from None
        period, _ = self._open_period_for_write(
            principal, original.period_id, "correcting a time entry")
        if not original.is_current:
            raise RTMConflict("this time entry has already been corrected")

        correction = TimeEntry.record(
            original.period_id, original.child_id, principal.application_id,
            local_date=original.local_date,
            timezone_of_record=original.timezone_of_record,
            minutes=minutes,
            activity_description=(activity_description
                                  or original.activity_description),
            source_review_id=original.source_review_id,
            source_action_id=original.source_action_id,
            supersedes_time_entry_id=time_entry_id,
            correction_reason=reason, now=self._stamp())
        self._repos.time_entries.create(correction)
        self._repos.time_entries.update(
            original.with_successor(correction.time_entry_id))

        self._audit(AuditAction.TIME_ENTRY_CORRECTED, AuditResult.SUCCESS,
                    RESOURCE_TIME, principal=principal,
                    child_id=period.child_id,
                    resource_id=correction.time_entry_id,
                    request_id=request_id, period_id=original.period_id,
                    time_entry_id=correction.time_entry_id,
                    supersedes_time_entry_id=time_entry_id, minutes=minutes,
                    provider_id=principal.application_id)
        return correction

    def _require_date_in_period(self, period: RTMMonitoringPeriod,
                                local_date: str) -> None:
        from ..domain.observation import attribution_month_for

        if attribution_month_for(local_date) != period.cycle_month:
            raise RTMValidationError(
                "local date falls outside this monitoring period's month")
        if local_date < self._evidence_floor(period):
            raise RTMValidationError(
                "local date is before RTM monitoring started")

    def record_synchronous_interaction(
            self, principal, period_id: str, *, local_date: str,
            modality: InteractionModality, participant_type: ParticipantType,
            occurred_at_utc: Optional[datetime] = None,
            duration_minutes: Optional[int] = None,
            real_time_affirmed: bool = True, note_ref: str = "",
            request_id: str = "") -> SynchronousInteraction:
        """Record a real-time contact that actually happened.

        No asynchronous exchange can reach this method: `InteractionModality`
        has no MESSAGE, EMAIL or NOTE member, and duration is never inferred.
        """
        period, _ = self._open_period_for_write(
            principal, period_id, "recording a synchronous interaction")
        self._require_date_in_period(period, local_date)

        interaction = SynchronousInteraction.record(
            period_id, period.child_id, principal.application_id,
            occurred_at_utc=occurred_at_utc or self._stamp(),
            local_date=local_date,
            timezone_of_record=period.timezone_of_record,
            modality=modality, participant_type=participant_type,
            duration_minutes=duration_minutes,
            real_time_affirmed=real_time_affirmed, note_ref=note_ref,
            now=self._stamp())
        self._repos.synchronous_interactions.create(interaction)
        self._audit(AuditAction.SYNCHRONOUS_INTERACTION_RECORDED,
                    AuditResult.SUCCESS, RESOURCE_INTERACTION,
                    principal=principal, child_id=period.child_id,
                    resource_id=interaction.interaction_id,
                    request_id=request_id, period_id=period_id,
                    interaction_id=interaction.interaction_id,
                    interaction_modality=modality.value,
                    participant_type=participant_type.value,
                    provider_id=principal.application_id)
        return interaction

    # =====================================================================
    # Derived summaries
    # =====================================================================

    def _evidence_floor(self, period: RTMMonitoringPeriod) -> str:
        """The first local date RTM evidence may come from: the day the
        episode was opened, in the period's timezone of record.

        Founder decision (RTM startup Slice 1): in the episode's FIRST month
        only observations, scheduled opportunities, time and interactions
        dated ON OR AFTER the start count — never days before the clinician
        started RTM (and before consent was confirmed). Later months are
        whole calendar months, as before, because every date in them is
        already later than the start.
        """
        episode = self._load_episode(period.episode_id)
        return local_date_in(period.timezone_of_record, episode.opened_at)

    def _current_month_events(self, period: RTMMonitoringPeriod):
        """The billing month's CURRENT observations, from every plan.

        `current_observations()` runs over ALL of the child's observations
        BEFORE the month filter, so a superseded row is excluded even if its
        correction were attributed to another month. Then each surviving
        event's OWN local-date attribution decides the month — never its cycle,
        never its plan. One row per event id, so nothing is counted twice.
        """
        current = current_observations(tuple(
            self._repos.observation_events.list_for_child(period.child_id)))
        floor = self._evidence_floor(period)
        by_id = {e.event_id: e for e in current
                 if e.attribution_month == period.cycle_month
                 and e.local_date >= floor}
        return sorted(by_id.values(), key=lambda e: (e.local_date, e.event_id))

    def _require_one_child_timezone(self, child_id: str, zone: str) -> None:
        """Fail closed unless every clinician-approved plan of the child
        carries `zone`. Nothing is converted and no zone is chosen between.

        Approved = ever activated (ACTIVE or CLOSED). That set covers every
        plan an RTM record can draw on: weekly cycles exist only under
        activated plans, so every contributing plan is in it, and the opening
        plan's zone IS the period's zone. A draft is ignored — it governs
        nothing — unless a period is opened against it, when its zone is the
        `zone` checked here.
        """
        for plan in self._repos.focus_plans.list_for_child(child_id):
            if (plan.state is not MonthlyPlanState.DRAFT
                    and plan.timezone_of_record != zone):
                raise RTMTimezoneInconsistent(
                    "the child's clinical plans disagree on the timezone "
                    "of record")

    def _released_schedule(self, cycle) -> Optional[List[Tuple[str, str]]]:
        """`(activity_instance_ref, scheduled local date)` for a RELEASED week.

        The authority is the week's single released snapshot document — the
        dates the family was actually shown. Returns None when that snapshot is
        a foreign/legacy capture with no dated schedule (the caller decides
        whether that is still exact). Any inconsistency fails closed.
        """
        snapshots = self._repos.weekly_plan_snapshots.list_for_cycle(
            cycle.cycle_id)
        if len(snapshots) != 1:
            raise RTMConflict(
                "a released week does not have exactly one plan snapshot")
        try:
            document = json.loads(snapshots[0].resolved_plan_document)
        except ValueError:
            raise RTMConflict("a released week's plan is unreadable") from None
        if not isinstance(document, dict) or \
                document.get("document_schema") != WEEKLY_PLAN_DOCUMENT_SCHEMA:
            return None
        if document.get("cycle_id") != cycle.cycle_id:
            raise RTMConflict("a released plan names a different week")
        dated = []
        for row in document.get("activities") or ():
            ref, local_date = str(row["activity_instance_ref"]), str(row["local_date"])
            if not cycle.covers(local_date):
                raise RTMConflict(
                    "a released activity is dated outside its week")
            dated.append((ref, local_date))
        return dated

    def _scheduled_in_month(self, period: RTMMonitoringPeriod):
        """Scheduled opportunities DATED inside the billing month, all plans.

        Independent of whether any observation was ever submitted. Every
        RELEASED cycle of the child whose span touches the month is read —
        whichever clinical plan owns it, never only `period.focus_plan_id` —
        and each released activity counts toward the month of its own
        scheduled local date. An unreleased week schedules nothing.

        A legacy capture without dates is exact only when the whole week lies
        inside the month (every activity then does too); a legacy week that
        straddles the month boundary is refused rather than guessed at.

        Returns `{cycle_id: (cycle, (activity_instance_ref, ...))}`.
        """
        first, last = (d.isoformat() for d in month_bounds(period.cycle_month))
        floor = self._evidence_floor(period)
        scheduled = {}
        cycles = sorted(
            self._repos.weekly_cycles.list_for_child(period.child_id),
            key=lambda c: c.cycle_id)
        for cycle in cycles:
            if cycle.child_id != period.child_id or not cycle.is_released:
                continue
            if cycle.ends_on < first or cycle.starts_on > last \
                    or cycle.ends_on < floor:
                continue
            dated = self._released_schedule(cycle)
            if dated is None:
                if not (first <= cycle.starts_on and cycle.ends_on <= last):
                    raise RTMConflict(
                        "a released week crossing the billing month has no "
                        "dated schedule")
                if cycle.starts_on < floor:
                    raise RTMConflict(
                        "a released week crossing the RTM start has no "
                        "dated schedule")
                refs = {a.activity_instance_ref for a in
                        self._repos.alignments.list_for_cycle(cycle.cycle_id)}
            else:
                refs = {ref for ref, local_date in dated
                        if attribution_month_for(local_date)
                        == period.cycle_month and local_date >= floor}
            if refs:
                scheduled[cycle.cycle_id] = (cycle, tuple(sorted(refs)))
        return scheduled

    def _gather(self, period: RTMMonitoringPeriod):
        """Everything the month's evidence, coding and report are built from.

        RTM billing-evidence v2. Two independent streams, both across every
        clinical plan of the child:

        * OBSERVED evidence — the month's CURRENT observations
          (`_current_month_events`);
        * SCHEDULED opportunities — released activities dated in the month
          (`_scheduled_in_month`), counted whether or not anyone gave feedback.

        The record's cycles are the union of the cycles either stream draws on;
        the contributing plans are those cycles' owning plans. Both are DERIVED
        (provenance), never taken from `period.focus_plan_id`, and every one of
        those plans must share the period's timezone of record.
        Reviews, actions, time and interactions stay period-scoped and are
        filtered by their own local dates by the callers, as before.
        """
        events = self._current_month_events(period)
        scheduled = self._scheduled_in_month(period)
        by_cycle = {c.cycle_id: c for c, _refs in scheduled.values()}
        for cycle_id in sorted({e.owning_cycle_id for e in events}
                               - set(by_cycle)):
            by_cycle[cycle_id] = self._repos.weekly_cycles.get_by_id(cycle_id)
        cycles = [by_cycle[c] for c in sorted(by_cycle)]
        alignments = []
        for cycle in cycles:
            alignments.extend(self._repos.alignments.list_for_cycle(cycle.cycle_id))
        contributing = tuple(sorted({c.owning_focus_plan_id for c in cycles}))
        self._require_one_child_timezone(period.child_id,
                                         period.timezone_of_record)
        technologies = self._repos.rtm_technologies.list_for_episode(
            period.episode_id)
        return {
            "cycles": cycles,
            "alignments": alignments,
            "events": events,
            "scheduled_instances": tuple(sorted(
                (cycle_id, ref) for cycle_id, (_c, refs) in scheduled.items()
                for ref in refs)),
            "contributing_focus_plan_ids": contributing,
            "reviews": self._repos.therapist_reviews.list_for_period(
                period.period_id),
            "actions": self._repos.clinical_actions.list_for_period(
                period.period_id),
            "time_entries": self._repos.time_entries.list_for_period(
                period.period_id),
            "interactions": self._repos.synchronous_interactions.list_for_period(
                period.period_id),
            "technology": technologies[-1] if technologies else None,
        }

    def generate_evidence_summary(self, principal, period_id: str, *,
                                  request_id: str = "") -> RTMEvidenceSummary:
        """Derive the factual monthly summary. Regenerable; mints a new id."""
        period = self._load_period(period_id)
        episode = self._load_episode(period.episode_id)
        self._require_episode_owner(principal, episode,
                                    "generating an RTM evidence summary")

        gathered = self._gather(period)
        summary = derive_evidence_summary(
            period, clinical_goal_refs=episode.clinical_goal_refs,
            now=self._stamp(), **gathered)
        self._repos.evidence_summaries.create(summary)

        self._audit(AuditAction.RTM_EVIDENCE_SUMMARY_GENERATED,
                    AuditResult.SUCCESS, RESOURCE_EVIDENCE,
                    principal=principal, child_id=period.child_id,
                    resource_id=summary.summary_id, request_id=request_id,
                    period_id=period_id, summary_id=summary.summary_id,
                    observation_event_count=summary.total_distinct_observation_events,
                    distinct_observed_local_dates=summary.distinct_observed_local_dates,
                    documented_minutes=summary.documented_management_minutes,
                    rule_version=summary.rule_version)
        return summary

    def generate_coding_assistance(self, principal, period_id: str, *,
                                   request_id: str = ""
                                   ) -> CodingAssistanceSummary:
        """Produce POTENTIAL code candidates. Never an authorisation."""
        period = self._load_period(period_id)
        episode = self._load_episode(period.episode_id)
        self._require_episode_owner(principal, episode,
                                    "generating coding assistance")

        gathered = self._gather(period)
        month_entries = [t for t in gathered["time_entries"]
                         if t.attribution_month == period.cycle_month]
        minutes = documented_minutes(month_entries)
        month_interactions = [i for i in gathered["interactions"]
                              if i.attribution_month == period.cycle_month]
        qualifying = [i for i in month_interactions
                      if i.counts_as_real_time_communication]
        technology = gathered["technology"]

        outcome = evaluate(CodingInputs(
            documented_management_minutes=minutes,
            real_time_interactive_communication_present=bool(qualifying),
            technology_eligibility_established=(
                technology.eligibility_established if technology else False),
            period_finalized=period.is_finalized))

        summary = CodingAssistanceSummary.create(
            period_id, period.child_id, now=self._stamp(),
            coding_rule_set_id=outcome.rule_set_id,
            coding_rule_version=outcome.rule_version,
            documented_management_minutes=minutes,
            real_time_interactive_communication_present=bool(qualifying),
            synchronous_interaction_refs=tuple(
                sorted(i.interaction_id for i in qualifying)),
            time_entry_refs=tuple(sorted(t.time_entry_id
                                         for t in month_entries
                                         if t.is_current)),
            potential_code_candidates=tuple(
                (c.code, c.units) for c in outcome.candidates),
            rule_explanations=outcome.rule_explanations,
            missing_requirement_flags=outcome.missing_requirements,
            technology_regulatory_status=(
                technology.regulatory_status if technology
                else RegulatoryStatus.UNDER_REVIEW))
        self._repos.coding_summaries.create(summary)

        self._audit(AuditAction.CODING_ASSISTANCE_GENERATED,
                    AuditResult.SUCCESS, RESOURCE_CODING, principal=principal,
                    child_id=period.child_id,
                    resource_id=summary.coding_summary_id,
                    request_id=request_id, period_id=period_id,
                    coding_summary_id=summary.coding_summary_id,
                    documented_minutes=minutes,
                    candidate_count=len(outcome.candidates),
                    missing_flag_count=len(outcome.missing_requirements),
                    coding_rule_set_id=outcome.rule_set_id,
                    coding_rule_version=outcome.rule_version)
        return summary

    def decide_coding_assistance(self, principal, coding_summary_id: str,
                                 status: ConfirmationStatus, *,
                                 note: str = "", request_id: str = ""
                                 ) -> CodingAssistanceSummary:
        """Record CONFIRMED or REJECTED beside the generated candidates.

        The candidates, explanations, flags and rule version are left exactly
        as produced, so the record answers what the clinician was looking at.
        """
        try:
            summary = self._repos.coding_summaries.get_by_id(coding_summary_id)
        except RecordNotFound:
            raise RTMConflict("no such coding assistance summary") from None
        period = self._load_period(summary.period_id)
        episode = self._load_episode(period.episode_id)
        self._require_episode_owner(principal, episode,
                                    "deciding coding assistance")

        decided = summary.with_decision(
            status, actor_id=principal.application_id, note=note,
            now=self._stamp())
        self._repos.coding_summaries.update(decided)
        self._audit(AuditAction.CODING_ASSISTANCE_DECIDED, AuditResult.SUCCESS,
                    RESOURCE_CODING, principal=principal,
                    child_id=period.child_id, resource_id=coding_summary_id,
                    request_id=request_id,
                    coding_summary_id=coding_summary_id,
                    confirmation_status=status.value,
                    provider_id=principal.application_id)
        return decided

    # =====================================================================
    # Month-end report
    # =====================================================================

    def generate_report(self, principal, period_id: str, *,
                        request_id: str = "") -> MonthEndReport:
        """Assemble sections A-K as a DRAFT. Nothing is finalized here."""
        period = self._load_period(period_id)
        episode = self._load_episode(period.episode_id)
        self._require_episode_owner(principal, episode,
                                    "generating a month-end report")

        evidence = self._repos.evidence_summaries.latest_for_period(period_id)
        coding = self._repos.coding_summaries.latest_for_period(period_id)
        if evidence is None or coding is None:
            raise RTMValidationError(
                "generate the evidence and coding summaries before the report")

        gathered = self._gather(period)
        month = period.cycle_month
        month_events = [e for e in gathered["events"]
                        if e.attribution_month == month]
        month_entries = [t for t in gathered["time_entries"]
                         if t.attribution_month == month]
        adaptations, gaps = [], []
        for cycle in gathered["cycles"]:
            if cycle.adaptation_record_id:
                try:
                    adaptations.append(
                        self._repos.adaptation_records.get_by_id(
                            cycle.adaptation_record_id))
                except RecordNotFound:  # pragma: no cover - defensive
                    pass
            gaps.extend(self._repos.coverage_gaps.list_for_cycle(cycle.cycle_id))

        contributing = gathered["contributing_focus_plan_ids"]
        goal_snapshots = []
        for plan_id in contributing:
            # Each contributing plan's OWN activation-time wording, kept per
            # plan — never collapsed onto the plan that opened the period.
            goal_snapshots.extend(
                self._repos.goal_snapshots.list_for_plan(plan_id))
        sections = build_sections(
            evidence, coding,
            goal_snapshots=goal_snapshots,
            events=month_events,
            adaptations=adaptations,
            coverage_gaps=gaps,
            reviews=gathered["reviews"],
            actions=gathered["actions"],
            time_entries=month_entries,
            minutes=documented_minutes(month_entries),
            interactions=[i for i in gathered["interactions"]
                          if i.attribution_month == month])

        report = MonthEndReport.create(
            period_id, period.child_id, period.focus_plan_id, month,
            contributing_focus_plan_ids=contributing,
            sections=sections, evidence_summary_id=evidence.summary_id,
            coding_summary_id=coding.coding_summary_id, now=self._stamp())
        self._repos.month_end_reports.create(report)
        return report

    def finalize_report(self, principal, report_id: str, *,
                        request_id: str = "") -> MonthEndReport:
        """Issue the report. After this it is amended, never edited."""
        report = self._load_report(report_id)
        period = self._load_period(report.period_id)
        episode = self._load_episode(period.episode_id)
        self._require_episode_owner(principal, episode,
                                    "finalizing a month-end report")
        if report.is_finalized:
            raise FinalizedRecordImmutable(
                "this report is already finalized; amend it instead")

        finalized = report.finalize(actor_id=principal.application_id,
                                    now=self._stamp())
        self._repos.month_end_reports.update(finalized)
        self._audit(AuditAction.MONTH_END_REPORT_FINALIZED,
                    AuditResult.SUCCESS, RESOURCE_REPORT, principal=principal,
                    child_id=report.child_id, resource_id=report_id,
                    request_id=request_id, report_id=report_id,
                    period_id=report.period_id,
                    cycle_month=report.cycle_month,
                    report_version=finalized.version,
                    report_state=finalized.state.value)
        return finalized

    def amend_report(self, principal, report_id: str, *, reason: str,
                     request_id: str = "") -> MonthEndReport:
        """Write an AMENDED successor. The predecessor is NOT edited.

        `reason` is a required keyword with no default. The successor is
        rebuilt from current evidence, so an amendment reflects what changed
        rather than a hand-edited copy of what was issued.
        """
        predecessor = self._load_report(report_id)
        period = self._load_period(predecessor.period_id)
        episode = self._load_episode(period.episode_id)
        self._require_episode_owner(principal, episode,
                                    "amending a month-end report")
        if not predecessor.is_finalized:
            raise RTMConflict("only a finalized report can be amended")
        if not predecessor.is_current:
            raise RTMConflict("this report has already been superseded")
        # Validate the reason BEFORE rebuilding. `MonthEndReport.amend` checks
        # it too, but that check runs after `generate_report` has already
        # persisted a draft — so a refused amendment used to leave an orphan
        # draft row behind. Found by a mutation sweep follow-up.
        if not (reason or "").strip():
            raise RTMValidationError("an amendment requires a stated reason")

        rebuilt = self.generate_report(principal, predecessor.period_id,
                                       request_id=request_id)
        successor = predecessor.amend(
            actor_id=principal.application_id, reason=reason,
            sections=rebuilt.sections,
            evidence_summary_id=rebuilt.evidence_summary_id,
            coding_summary_id=rebuilt.coding_summary_id, now=self._stamp())
        self._repos.month_end_reports.create(successor)
        self._repos.month_end_reports.update(
            predecessor.with_successor(successor.report_id, now=self._stamp()))

        self._audit(AuditAction.MONTH_END_REPORT_AMENDED, AuditResult.SUCCESS,
                    RESOURCE_REPORT, principal=principal,
                    child_id=predecessor.child_id,
                    resource_id=successor.report_id, request_id=request_id,
                    report_id=successor.report_id,
                    supersedes_report_id=report_id,
                    period_id=predecessor.period_id,
                    report_version=successor.version,
                    report_state=successor.state.value)
        return successor

    def _load_report(self, report_id: str) -> MonthEndReport:
        try:
            return self._repos.month_end_reports.get_by_id(report_id)
        except RecordNotFound:
            raise RTMConflict("no such month-end report") from None

    # =====================================================================
    # Reads
    # =====================================================================

    def get_episode(self, principal, episode_id: str) -> RTMEpisode:
        episode = self._load_episode(episode_id)
        self._authorize(principal, episode.child_id)
        return episode

    def get_period(self, principal, period_id: str) -> RTMMonitoringPeriod:
        period = self._load_period(period_id)
        self._authorize(principal, period.child_id)
        return period

    def list_episodes(self, principal, child_id: str) -> List[RTMEpisode]:
        self._authorize(principal, child_id)
        return self._repos.rtm_episodes.list_for_child(child_id)

    def list_time_entries(self, principal, period_id: str) -> List[TimeEntry]:
        period = self._load_period(period_id)
        self._authorize(principal, period.child_id)
        return self._repos.time_entries.list_for_period(period_id)

    def documented_minutes_for(self, principal, period_id: str) -> int:
        """Current effective minutes. Superseded entries are excluded."""
        period = self._load_period(period_id)
        self._authorize(principal, period.child_id)
        return documented_minutes(
            [t for t in self._repos.time_entries.list_for_period(period_id)
             if t.attribution_month == period.cycle_month])
