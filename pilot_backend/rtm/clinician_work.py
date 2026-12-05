"""pilot_backend/rtm/clinician_work.py — RTM clinician work, Pilot Slice 1.

    Genex automatically captures monitoring data and drafts meaningful
    clinician RTM work. The clinician edits every suggested field and
    explicitly attests the work. Real-time caregiver interaction is manually
    documented.

Authorization is the RTM service's own: the child's ACTIVE MANAGING CLINICIAN
who owns the open episode (`RTMService._require_episode_owner`). A caregiver
or any other provider is refused before anything is read.

What creates a DRAFT suggestion (never documented minutes):
  * an ACTIVE review session reported by Therapist Dev (>= 60 active seconds,
    on monitoring data that exists) -> reviewed_* categories;
  * an explicit clinician DECISION the backend can verify in its own records:
    the clinician's own review resolution, or a renewal (a successor activated
    after an earlier clinician-approved plan) -> clinical_decision_making, and
    modified_home_program only when the clinician changed the goal version or
    the developmental step.
Machine actions (P0-B1, P0-B2a movement, closing evaluation, summaries) have
no trigger at all; first-plan setup is not a renewal and suggests nothing.

What creates DOCUMENTED minutes: only a clinician-attested `TimeEntry`, from a
confirmed suggestion, a manual entry, or a logged caregiver interaction. The
monthly total stays `documented_minutes()` over current time entries.
"""

from __future__ import annotations

from datetime import datetime
from typing import Any, Dict, List, Optional, Sequence
from zoneinfo import ZoneInfo

from ..audit.events import AuditAction, AuditResult
from ..domain.clinical_period import local_date_in
from ..domain.clinician_work import (
    MIN_ACTIVE_SECONDS,
    REVIEW_AREAS,
    ClinicianWorkAttestation,
    ClinicianWorkDisposition,
    ClinicianWorkError,
    ClinicianWorkSuggestion,
    WorkCategory,
    WorkDispositionKind,
    WorkSource,
    WorkTrigger,
    attestation_id,
    disposition_id,
)
from ..domain.monthly_plan import MonthlyPlanState
from ..domain.observation import attribution_month_for, current_observations
from ..domain.rtm_documentation import (
    InteractionModality,
    ParticipantType,
    SynchronousInteraction,
    TimeEntry,
    documented_minutes,
)
from ..repository.interface import RecordNotFound

RESOURCE_WORK = "clinician_work"

#: Caregiver-interaction modalities a clinician may log here. All synchronous.
INTERACTION_MODALITIES = {"phone": InteractionModality.PHONE,
                          "video": InteractionModality.VIDEO,
                          "in_person": InteractionModality.IN_PERSON,
                          "other_synchronous":
                              InteractionModality.OTHER_SYNCHRONOUS}


class ClinicianWorkRefused(ClinicianWorkError):
    """The work cannot be recorded as asked. PHI-safe constant 403."""


class ClinicianWorkService:

    def __init__(self, *, repos, rtm, now=None) -> None:
        from ..domain.entities import utc_now  # noqa: WPS433
        self._repos = repos
        self._rtm = rtm
        self._now = now or utc_now

    # -- shared -----------------------------------------------------------

    def _audit(self, action, principal, child_id, resource_id, request_id,
               **metadata):
        # The RTM service's own recorder path (record_action), so clinician
        # work is audited exactly like every other RTM documentation write.
        self._rtm._audit(action, AuditResult.SUCCESS, RESOURCE_WORK,
                         principal=principal, child_id=child_id,
                         resource_id=resource_id, request_id=request_id,
                         **{k: v for k, v in metadata.items()
                            if v is not None})

    def _open_period(self, principal, child_id: str, local_date: str):
        """The open monitoring period of this child for `local_date`'s month,
        owned by the calling managing clinician. Refused if there is none."""
        self._rtm._authorize(principal, child_id)
        self._rtm._require_managing_clinician(principal, child_id,
                                              "documenting RTM work")
        month = attribution_month_for(local_date)
        for episode in self._repos.rtm_episodes.list_for_child(child_id):
            if not episode.is_open:
                continue
            for period in self._repos.rtm_periods.list_for_episode(
                    episode.episode_id):
                if period.cycle_month == month and not period.is_finalized:
                    self._rtm._require_episode_owner(principal, episode,
                                                     "documenting RTM work")
                    return period
        raise ClinicianWorkRefused("no open RTM monitoring period for this month")

    def _today(self, child_id: str) -> str:
        """Today in the child's ONE timezone of record (RTM v2 rule)."""
        zones = {p.timezone_of_record for p in
                 self._repos.focus_plans.list_for_child(child_id)
                 if p.state is not MonthlyPlanState.DRAFT}
        if len(zones) != 1:
            raise ClinicianWorkRefused("the child has no single timezone")
        return local_date_in(zones.pop(), self._now())

    @staticmethod
    def _categories(values: Sequence[str]) -> List[WorkCategory]:
        try:
            out = [WorkCategory(v) for v in values]
        except ValueError:
            raise ClinicianWorkRefused("unknown work category") from None
        if not out:
            raise ClinicianWorkRefused("at least one work category is required")
        return out

    @staticmethod
    def _minutes(value) -> int:
        if isinstance(value, bool) or not isinstance(value, int) or value < 1 \
                or value > 600:
            raise ClinicianWorkRefused("minutes must be a whole number 1..600")
        return value

    # -- detection (DRAFTS only) ------------------------------------------

    def detect(self, principal, child_id: str, trigger: str, *,
               active_seconds: Optional[int] = None,
               reviewed_areas: Sequence[str] = (), ref: str = "",
               request_id: str = "") -> Optional[ClinicianWorkSuggestion]:
        """Draft a suggestion, or return None when nothing qualifies.

        None (not an error) for an incidental session — a page load or a
        glance must never become work, and must not look like a failure.
        """
        try:
            kind = WorkTrigger(trigger)
        except ValueError:
            raise ClinicianWorkRefused("unknown trigger") from None
        if active_seconds is not None and (
                isinstance(active_seconds, bool)
                or not isinstance(active_seconds, int) or active_seconds < 0):
            raise ClinicianWorkRefused("active seconds must be a whole number")
        today = self._today(child_id)
        period = self._open_period(principal, child_id, today)
        timed = (active_seconds if active_seconds is not None
                 and active_seconds >= MIN_ACTIVE_SECONDS else None)

        if kind is WorkTrigger.ACTIVE_REVIEW:
            areas = sorted(set(reviewed_areas))
            if timed is None or not areas:
                return None
            if not set(areas) <= set(REVIEW_AREAS):
                raise ClinicianWorkRefused("unknown reviewed area")
            if not self._has_monitoring_data(period):
                return None   # nothing to review yet (e.g. first-plan setup)
            categories = [REVIEW_AREAS[a] for a in areas]
            ref = ""
        elif kind is WorkTrigger.REVIEW_RESOLUTION:
            categories = self._resolution_categories(principal, child_id, ref)
            areas = []
        else:
            categories = self._renewal_categories(child_id, ref)
            areas = []

        if kind is not WorkTrigger.ACTIVE_REVIEW:
            from ..domain.clinician_work import suggestion_decision_id
            existing = self._repos.clinician_work_suggestions.find(
                suggestion_decision_id(kind, ref, principal.application_id))
            if existing is not None:
                return existing          # one suggestion per decision
        suggestion = ClinicianWorkSuggestion.create(
            child_id=child_id, provider_id=principal.application_id,
            period_id=period.period_id, local_date=today,
            timezone_of_record=period.timezone_of_record, trigger=kind,
            trigger_ref=ref, active_seconds=timed, categories=categories,
            reviewed_areas=areas, now=self._now())
        try:
            self._repos.clinician_work_suggestions.create(suggestion)
        except Exception:  # noqa: BLE001 - a racing identical decision
            raced = self._repos.clinician_work_suggestions.find(
                suggestion.suggestion_id)
            if raced is None:
                raise
            return raced
        self._audit(AuditAction.CLINICIAN_WORK_SUGGESTED, principal, child_id,
                    suggestion.suggestion_id, request_id,
                    suggestion_id=suggestion.suggestion_id,
                    period_id=period.period_id, work_trigger=kind.value,
                    work_category_count=len(suggestion.suggested_categories))
        return suggestion

    def _has_monitoring_data(self, period) -> bool:
        """Current monitoring data in the period's month ON OR AFTER the RTM
        start — the same evidence the month's summary counts."""
        return bool(self._rtm._current_month_events(period))

    def _resolution_categories(self, principal, child_id: str, movement_id: str):
        resolution = self._repos.developmental_review_resolutions \
            .find_for_movement(movement_id or "")
        if resolution is None or resolution.child_id != child_id or \
                resolution.resolved_by_actor_id != principal.application_id:
            raise ClinicianWorkRefused("no review resolution by this clinician")
        return [WorkCategory.CLINICAL_DECISION_MAKING,
                WorkCategory.REVIEWED_THERAPY_RESPONSE]

    def _renewal_categories(self, child_id: str, plan_id: str):
        """A RENEWAL only: a successor activated after an earlier approved
        plan. The first plan's setup is never treated as review work."""
        try:
            successor = self._repos.focus_plans.get_by_id(plan_id or "")
        except RecordNotFound:
            raise ClinicianWorkRefused("no such plan") from None
        if successor.child_id != child_id or \
                successor.state is not MonthlyPlanState.ACTIVE:
            raise ClinicianWorkRefused("not an activated successor")
        earlier = sorted(
            (p for p in self._repos.focus_plans.list_for_child(child_id)
             if p.focus_plan_id != plan_id and p.activated_at is not None
             and p.activated_at < successor.activated_at),
            key=lambda p: p.activated_at)
        if not earlier:
            raise ClinicianWorkRefused("a first plan is not a renewal")
        previous = earlier[-1]
        categories = [WorkCategory.REVIEWED_CAREGIVER_MONITORING,
                      WorkCategory.REVIEWED_THERAPY_RESPONSE,
                      WorkCategory.REVIEWED_ADHERENCE,
                      WorkCategory.CLINICAL_DECISION_MAKING]
        # Modified home program ONLY for an explicit clinician change.
        versions = lambda pid: {s.goal_id: s.goal_version_id  # noqa: E731
                                for s in self._repos.goal_snapshots
                                .list_for_plan(pid)}
        goal_changed = versions(previous.focus_plan_id) != versions(plan_id)
        step_changed = False
        mine = self._repos.developmental_placements.find_for_plan(plan_id)
        prior = self._repos.developmental_placements.find_for_plan(
            previous.focus_plan_id)
        if mine is not None and prior is not None:
            evaluation = self._repos.developmental_closing_evaluations \
                .find_for_placement(prior.placement_id)
            ending = (evaluation.source_step_ref if evaluation
                      else prior.starting_node_ref)
            step_changed = mine.starting_node_ref != ending
        if goal_changed or step_changed:
            categories.append(WorkCategory.MODIFIED_HOME_PROGRAM)
        return categories

    # -- clinician attestation --------------------------------------------

    def _attest(self, principal, period, *, local_date: str, minutes: int,
                categories, clinical_outcome: str, included: bool,
                attested: bool, source: WorkSource, suggestion_id: str = "",
                interaction: Optional[SynchronousInteraction] = None,
                disposition: bool = False, request_id: str = ""):
        if attested is not True:
            raise ClinicianWorkRefused("the clinician must attest the work")
        if not isinstance(included, bool):
            raise ClinicianWorkRefused("state whether another service billed it")
        if not (clinical_outcome or "").strip():
            raise ClinicianWorkRefused("a clinical outcome is required")
        if local_date < self._rtm._evidence_floor(period):
            # RTM startup rule: no RTM work before the clinician started RTM.
            raise ClinicianWorkRefused("this date is before RTM monitoring started")
        entry = TimeEntry.record(
            period.period_id, period.child_id, principal.application_id,
            local_date=local_date, timezone_of_record=period.timezone_of_record,
            minutes=minutes, activity_description=clinical_outcome.strip(),
            now=self._now())
        attestation = ClinicianWorkAttestation(
            attestation_id=attestation_id(entry.time_entry_id),
            time_entry_id=entry.time_entry_id, period_id=period.period_id,
            child_id=period.child_id, provider_id=principal.application_id,
            source=source, categories=tuple(categories),
            clinical_outcome=clinical_outcome.strip(),
            included_in_other_billed_service=included, attested=True,
            suggestion_id=suggestion_id,
            interaction_id=interaction.interaction_id if interaction else "",
            attested_at=self._now())
        decided = (ClinicianWorkDisposition(
            disposition_id=disposition_id(suggestion_id),
            suggestion_id=suggestion_id, child_id=period.child_id,
            provider_id=principal.application_id,
            kind=WorkDispositionKind.CONFIRMED,
            time_entry_id=entry.time_entry_id, decided_at=self._now())
            if disposition else None)

        def _write(store):
            tx = type(self._repos)(store)
            if decided is not None:
                tx.clinician_work_dispositions.create(decided)  # once, ever
            if interaction is not None:
                tx.synchronous_interactions.create(interaction)
            tx.time_entries.create(entry)
            tx.clinician_work_attestations.create(attestation)

        self._repos.store.run_in_transaction(_write)
        self._audit(AuditAction.CLINICIAN_WORK_ATTESTED, principal,
                    period.child_id, entry.time_entry_id, request_id,
                    time_entry_id=entry.time_entry_id,
                    period_id=period.period_id, minutes=minutes,
                    work_source=source.value,
                    suggestion_id=suggestion_id or None,
                    interaction_id=(interaction.interaction_id
                                    if interaction else None),
                    work_category_count=len(attestation.categories))
        return entry, attestation

    def _suggestion_for(self, principal, suggestion_id: str):
        suggestion = self._repos.clinician_work_suggestions.find(
            suggestion_id or "")
        if suggestion is None:
            raise ClinicianWorkRefused("no such suggestion")
        self._rtm._authorize(principal, suggestion.child_id)
        self._rtm._require_managing_clinician(principal, suggestion.child_id,
                                              "deciding RTM work")
        return suggestion

    def confirm(self, principal, suggestion_id: str, *, minutes, categories,
                clinical_outcome: str, included_in_other_billed_service,
                attested, request_id: str = ""):
        """The clinician attests a suggestion — with HER values. The suggestion
        itself (the detected provenance) is never edited."""
        suggestion = self._suggestion_for(principal, suggestion_id)
        decided = self._repos.clinician_work_dispositions.find_for_suggestion(
            suggestion.suggestion_id)
        if decided is not None:
            raise ClinicianWorkRefused("this suggestion was already decided")
        period = self._rtm._open_period_for_write(
            principal, suggestion.period_id, "confirming RTM work")[0]
        try:
            return self._attest(
                principal, period, local_date=suggestion.local_date,
                minutes=self._minutes(minutes),
                categories=self._categories(categories),
                clinical_outcome=clinical_outcome,
                included=included_in_other_billed_service, attested=attested,
                source=WorkSource.GENEX_SUGGESTED,
                suggestion_id=suggestion.suggestion_id, disposition=True,
                request_id=request_id)
        except ClinicianWorkError:
            raise
        except Exception:  # noqa: BLE001 - a racing decision on the same draft
            raise ClinicianWorkRefused(
                "this suggestion was already decided") from None

    def discard(self, principal, suggestion_id: str, *, request_id: str = ""):
        suggestion = self._suggestion_for(principal, suggestion_id)
        existing = self._repos.clinician_work_dispositions.find_for_suggestion(
            suggestion.suggestion_id)
        if existing is not None:
            if existing.kind is WorkDispositionKind.DISCARDED:
                return existing
            raise ClinicianWorkRefused("this suggestion was already confirmed")
        decided = ClinicianWorkDisposition(
            disposition_id=disposition_id(suggestion.suggestion_id),
            suggestion_id=suggestion.suggestion_id,
            child_id=suggestion.child_id,
            provider_id=principal.application_id,
            kind=WorkDispositionKind.DISCARDED, decided_at=self._now())
        try:
            self._repos.clinician_work_dispositions.create(decided)
        except Exception:  # noqa: BLE001
            raced = self._repos.clinician_work_dispositions.find_for_suggestion(
                suggestion.suggestion_id)
            if raced is not None and raced.kind is WorkDispositionKind.DISCARDED:
                return raced
            raise ClinicianWorkRefused("this suggestion was already decided") \
                from None
        self._audit(AuditAction.CLINICIAN_WORK_DISCARDED, principal,
                    suggestion.child_id, suggestion.suggestion_id, request_id,
                    suggestion_id=suggestion.suggestion_id)
        return decided

    def log_work(self, principal, child_id: str, *, minutes, categories,
                 clinical_outcome: str, included_in_other_billed_service,
                 attested, local_date: str = "", request_id: str = ""):
        """Fully MANUAL work Genex did not observe."""
        today = self._today(child_id)
        day = local_date or today
        if day > today:
            raise ClinicianWorkRefused("work cannot be documented in the future")
        period = self._open_period(principal, child_id, day)
        return self._attest(
            principal, period, local_date=day, minutes=self._minutes(minutes),
            categories=self._categories(categories),
            clinical_outcome=clinical_outcome,
            included=included_in_other_billed_service, attested=attested,
            source=WorkSource.MANUAL, request_id=request_id)

    def log_interaction(self, principal, child_id: str, *, modality: str,
                        minutes, local_date: str, local_time: str,
                        clinical_outcome: str,
                        included_in_other_billed_service, attested,
                        participant: str = "caregiver",
                        categories: Sequence[str] = (),
                        request_id: str = ""):
        """A REAL-TIME caregiver interaction, documented by the clinician.
        Never inferred: it exists only because this call was made."""
        if modality not in INTERACTION_MODALITIES:
            raise ClinicianWorkRefused("unknown interaction type")
        try:
            party = ParticipantType(participant)
        except ValueError:
            raise ClinicianWorkRefused("unknown participant") from None
        today = self._today(child_id)
        if not local_date or local_date > today:
            raise ClinicianWorkRefused("an interaction cannot be in the future")
        period = self._open_period(principal, child_id, local_date)
        try:
            occurred = datetime.fromisoformat(f"{local_date}T{local_time}:00") \
                .replace(tzinfo=ZoneInfo(period.timezone_of_record))
        except (ValueError, TypeError):
            raise ClinicianWorkRefused("time must be HH:MM") from None
        if occurred > self._now():
            raise ClinicianWorkRefused("an interaction cannot be in the future")
        mins = self._minutes(minutes)
        interaction = SynchronousInteraction.record(
            period.period_id, period.child_id, principal.application_id,
            occurred_at_utc=occurred.astimezone(ZoneInfo("UTC")),
            local_date=local_date, timezone_of_record=period.timezone_of_record,
            modality=INTERACTION_MODALITIES[modality], participant_type=party,
            duration_minutes=mins, now=self._now())
        chosen = set(self._categories(list(categories) or
                                      ["caregiver_interaction"]))
        chosen.add(WorkCategory.CAREGIVER_INTERACTION)
        return self._attest(
            principal, period, local_date=local_date, minutes=mins,
            categories=sorted(chosen, key=lambda c: c.value),
            clinical_outcome=clinical_outcome,
            included=included_in_other_billed_service, attested=attested,
            source=WorkSource.CAREGIVER_INTERACTION, interaction=interaction,
            request_id=request_id)

    def correct(self, principal, time_entry_id: str, *, minutes, categories,
                clinical_outcome: str, included_in_other_billed_service,
                attested, reason: str, request_id: str = ""):
        """Supersede an attested entry. The original entry AND its attestation
        remain; totals count only the current entry (existing RTM pattern)."""
        if attested is not True:
            raise ClinicianWorkRefused("the clinician must attest the work")
        if not (clinical_outcome or "").strip():
            raise ClinicianWorkRefused("a clinical outcome is required")
        original = self._repos.clinician_work_attestations.find_for_time_entry(
            time_entry_id or "")
        if original is None:
            raise ClinicianWorkRefused("no attested work entry")
        mins = self._minutes(minutes)
        cats = self._categories(categories)
        correction = self._rtm.correct_time(
            principal, time_entry_id, minutes=mins, reason=reason,
            activity_description=clinical_outcome.strip(),
            request_id=request_id)
        attestation = ClinicianWorkAttestation(
            attestation_id=attestation_id(correction.time_entry_id),
            time_entry_id=correction.time_entry_id,
            period_id=correction.period_id, child_id=correction.child_id,
            provider_id=principal.application_id, source=original.source,
            categories=tuple(cats), clinical_outcome=clinical_outcome.strip(),
            included_in_other_billed_service=bool(
                included_in_other_billed_service),
            attested=True, suggestion_id=original.suggestion_id,
            interaction_id=original.interaction_id, attested_at=self._now())
        self._repos.clinician_work_attestations.create(attestation)
        self._audit(AuditAction.CLINICIAN_WORK_ATTESTED, principal,
                    correction.child_id, correction.time_entry_id, request_id,
                    time_entry_id=correction.time_entry_id,
                    supersedes_time_entry_id=time_entry_id,
                    period_id=correction.period_id, minutes=mins,
                    work_source=original.source.value,
                    work_category_count=len(attestation.categories))
        return correction, attestation

    # -- the monthly view (read) ------------------------------------------

    def period_view(self, period) -> Dict[str, Any]:
        """Clinician-only. Automatic monitoring (derived on read, nothing
        persisted), the attested work entries, pending drafts and the
        POTENTIAL code candidates — never a billing guarantee."""
        from ..coding.rules import CodingInputs, evaluate  # noqa: WPS433
        from .evidence import derive_evidence_summary  # noqa: WPS433

        gathered = self._rtm._gather(period)
        summary = derive_evidence_summary(period, now=self._now(), **gathered)
        entries = [t for t in gathered["time_entries"]
                   if t.attribution_month == period.cycle_month]
        interactions = {i.interaction_id: i for i in gathered["interactions"]}
        rows = []
        for t in sorted(entries, key=lambda t: (t.local_date, t.entered_at)):
            a = self._repos.clinician_work_attestations.find_for_time_entry(
                t.time_entry_id)
            i = interactions.get(a.interaction_id) if a else None
            # Provenance: what Genex DETECTED beside what the clinician
            # ATTESTED (e.g. detected 3m14s, attested 4 min). Never merged.
            s = (self._repos.clinician_work_suggestions.find(a.suggestion_id)
                 if a and a.suggestion_id else None)
            rows.append({
                "time_entry_id": t.time_entry_id,
                "local_date": t.local_date,
                "minutes": t.minutes,
                "current": t.is_current,
                "supersedes_time_entry_id": t.supersedes_time_entry_id,
                "correction_reason": t.correction_reason or None,
                "source": a.source.value if a else "manual",
                "categories": [c.value for c in a.categories] if a else [],
                "clinical_outcome": t.activity_description,
                "included_in_other_billed_service": (
                    a.included_in_other_billed_service if a else None),
                "interaction": ({"type": i.modality.value,
                                 "local_date": i.local_date,
                                 "minutes": i.duration_minutes} if i else None),
                "detected": ({"trigger": s.trigger.value,
                              "active_seconds": s.detected_active_seconds,
                              "suggested_minutes": s.suggested_minutes}
                             if s else None),
            })
        pending = []
        for s in self._repos.clinician_work_suggestions.list_for_child(
                period.child_id):
            if s.period_id != period.period_id:
                continue
            if self._repos.clinician_work_dispositions.find_for_suggestion(
                    s.suggestion_id) is not None:
                continue
            pending.append({
                "suggestion_id": s.suggestion_id, "local_date": s.local_date,
                "trigger": s.trigger.value,
                "detected_active_seconds": s.detected_active_seconds,
                "suggested_minutes": s.suggested_minutes,
                "categories": [c.value for c in s.suggested_categories],
            })
        qualifying = [i for i in gathered["interactions"]
                      if i.attribution_month == period.cycle_month
                      and i.counts_as_real_time_communication]
        technology = gathered["technology"]
        minutes = documented_minutes(entries)
        outcome = evaluate(CodingInputs(
            documented_management_minutes=minutes,
            real_time_interactive_communication_present=bool(qualifying),
            technology_eligibility_established=(
                technology.eligibility_established if technology else False),
            period_finalized=period.is_finalized))
        return {
            "monitoring": {
                "scheduled_opportunities": summary.total_scheduled_opportunities,
                "observation_events": summary.total_distinct_observation_events,
                "monitoring_days": summary.distinct_observed_local_dates,
                "did_it": summary.did_it_count,
                "wasnt_ready_yet": summary.wasnt_ready_yet_count,
                "didnt_want_to_try": summary.didnt_want_to_try_count,
                "contributing_plans": len(summary.contributing_focus_plan_ids),
            },
            "documented_minutes": minutes,
            "entries": rows,
            "pending_suggestions": sorted(pending,
                                          key=lambda p: p["local_date"]),
            "potential_codes": [{"code": c.code, "units": c.units}
                                for c in outcome.candidates],
            "real_time_interaction_present": bool(qualifying),
        }


__all__ = ["ClinicianWorkRefused", "ClinicianWorkService",
           "INTERACTION_MODALITIES"]
