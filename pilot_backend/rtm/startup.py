"""pilot_backend/rtm/startup.py — the ONE product action that starts RTM.

`start` is an idempotent "ensure" for the calling managing clinician:

  * no open episode       -> creates the episode, this month's period and the
                             startup attestation in ONE transaction (requires
                             the three explicit confirmations);
  * open episode, no period for this month
                          -> opens this month's period only (month rollover:
                             explicit, clinician-triggered; consent is not
                             re-attested — it belongs to the episode);
  * open episode + period -> returns the existing state, writes nothing.

It composes the EXISTING records and rules — `RTMEpisode.open`,
`RTMMonitoringPeriod.create/activate`, the (episode, month) identity claim,
the managing-clinician gate and the one-timezone rule — and adds no billing
logic. Starting creates NO time entry and NO clinician-work suggestion.

Dates are never chosen by the caller: the start date and month are the server
date in the active plan's timezone of record. No backdating, no future-dating.
"""

from __future__ import annotations

from dataclasses import dataclass, replace
from typing import List, Optional

from ..audit.events import AuditAction, AuditResult
from ..domain.goals import GoalKind, GoalRef
from ..domain.identity_claims import ClaimKind, IdentityClaim, key_digest
from ..domain.monthly_plan import MonthlyPlanState, validate_timezone
from ..domain.rtm import RTMEpisode, RTMMonitoringPeriod
from ..domain.rtm_startup import (
    RTM_STARTUP_RULE_VERSION,
    RTMStartupAttestation,
    startup_attestation_id,
    startup_episode_id,
)
from ..domain.clinical_period import local_date_in
from ..persistence.document_store import DocumentStoreError
from ..repository.interface import DuplicateRecord
from .errors import (
    EpisodeTransferRefused,
    RTMConflict,
    RTMTimezoneInconsistent,
    RTMValidationError,
)

RESOURCE_STARTUP = "rtm_startup"

#: Readiness states the provider read model reports.
NOT_STARTED = "not_started"
MONTH_NOT_OPEN = "month_not_open"
ACTIVE = "active"


@dataclass(frozen=True)
class Readiness:
    state: str
    blockers: tuple
    plan: Optional[object] = None
    goal_refs: tuple = ()
    today: str = ""
    month: str = ""
    episode: Optional[RTMEpisode] = None
    period: Optional[RTMMonitoringPeriod] = None


@dataclass(frozen=True)
class StartResult:
    episode: RTMEpisode
    period: RTMMonitoringPeriod
    attestation: Optional[RTMStartupAttestation]
    episode_created: bool
    period_created: bool


class RTMStartupService:
    def __init__(self, *, repos, rtm, now) -> None:
        self._repos = repos
        self._rtm = rtm
        self._now = now

    # -- readiness (shared by the read model and the action) ----------------

    def readiness(self, principal, child_id: str) -> Readiness:
        """Managing clinician only. Never writes."""
        self._rtm._authorize(principal, child_id)
        self._rtm._require_managing_clinician(principal, child_id,
                                              "starting RTM monitoring")
        blockers: List[str] = []
        open_episodes = [e for e in self._repos.rtm_episodes.list_for_child(child_id)
                         if e.is_open]
        if len(open_episodes) > 1:
            blockers.append("conflicting_open_episodes")
        episode = open_episodes[0] if len(open_episodes) == 1 else None
        if episode is not None and \
                episode.managing_provider_id != principal.application_id:
            blockers.append("episode_owned_by_previous_clinician")

        active = [p for p in self._repos.focus_plans.list_for_child(child_id)
                  if p.state is MonthlyPlanState.ACTIVE]
        plan = active[0] if len(active) == 1 else None
        if len(active) > 1:
            blockers.append("conflicting_active_plans")
        elif plan is None and episode is None:
            blockers.append("no_active_plan")

        zones = {p.timezone_of_record for p in
                 self._repos.focus_plans.list_for_child(child_id)
                 if p.state is not MonthlyPlanState.DRAFT}
        zone = None
        if len(zones) == 1:
            try:
                zone = validate_timezone(zones.pop())
            except ValueError:
                zone = None
        if zone is None and "no_active_plan" not in blockers:
            blockers.append("timezone_inconsistent")

        goal_refs: tuple = ()
        if plan is not None:
            goal_refs = tuple(
                GoalRef(GoalKind.CLINICAL, s.goal_id)
                for s in sorted(self._repos.goal_snapshots.list_for_plan(
                    plan.focus_plan_id), key=lambda s: s.priority_rank)
                if s.goal_kind is GoalKind.CLINICAL)
            if not goal_refs and episode is None:
                blockers.append("no_clinical_goal")

        today = local_date_in(zone, self._now()) if zone else ""
        month = today[:7]
        period = None
        if episode is not None and month:
            period = next((p for p in self._repos.rtm_periods.list_for_episode(
                episode.episode_id) if p.cycle_month == month), None)
            if period is None and plan is None:
                blockers.append("no_active_plan")
        state = (NOT_STARTED if episode is None
                 else ACTIVE if period is not None else MONTH_NOT_OPEN)
        return Readiness(state=state, blockers=tuple(dict.fromkeys(blockers)),
                         plan=plan, goal_refs=goal_refs, today=today,
                         month=month, episode=episode, period=period)

    # -- the action ---------------------------------------------------------

    def start(self, principal, child_id: str, *, clinically_appropriate=None,
              caregiver_consent_documented=None,
              no_billing_guarantee_acknowledged=None,
              request_id: str = "") -> StartResult:
        ready = self.readiness(principal, child_id)
        if ready.state == ACTIVE and not ready.blockers:
            return StartResult(ready.episode, ready.period,
                               self._repos.rtm_startup_attestations.find_for_episode(
                                   ready.episode.episode_id), False, False)
        if ready.blockers:
            self._refuse(ready.blockers)
        if ready.state == MONTH_NOT_OPEN:
            return self._open_month(principal, ready, request_id)
        confirmations = (clinically_appropriate, caregiver_consent_documented,
                         no_billing_guarantee_acknowledged)
        if any(value is not True for value in confirmations):
            raise RTMValidationError("starting RTM requires all three confirmations")
        return self._start_episode(principal, child_id, ready, request_id)

    @staticmethod
    def _refuse(blockers) -> None:
        if "timezone_inconsistent" in blockers:
            raise RTMTimezoneInconsistent("the child's plans disagree on timezone")
        if "episode_owned_by_previous_clinician" in blockers:
            raise EpisodeTransferRefused(
                "this episode belongs to a previous managing clinician")
        raise RTMConflict(f"RTM cannot start: {blockers[0]}")

    def _period_claim(self, tx, episode_id, month, period, generation, actor):
        claim = IdentityClaim.build(
            ClaimKind.RTM_MONITORING_PERIOD, (episode_id, month), generation,
            holder_ref=period.period_id, child_id=period.child_id,
            actor_id=actor, now=self._now())
        tx.identity_claims.claim(claim)
        return period.activate(claim_id=claim.claim_id, now=self._now())

    def _start_episode(self, principal, child_id, ready, request_id):
        plan = ready.plan
        closed = sum(1 for e in self._repos.rtm_episodes.list_for_child(child_id)
                     if not e.is_open)
        assignment = self._rtm._require_managing_clinician(
            principal, child_id, "starting RTM monitoring")
        episode = replace(
            RTMEpisode.open(child_id, principal.application_id,
                            assignment.practice_id, ready.goal_refs,
                            actor_id=principal.application_id,
                            managing_assignment_id=assignment.assignment_id,
                            now=self._now()),
            episode_id=startup_episode_id(child_id, closed))
        draft = RTMMonitoringPeriod.create(
            episode.episode_id, child_id, plan.focus_plan_id, ready.month,
            plan.timezone_of_record, now=self._now())
        attestation = RTMStartupAttestation(
            attestation_id=startup_attestation_id(episode.episode_id),
            episode_id=episode.episode_id, child_id=child_id,
            provider_id=principal.application_id,
            start_local_date=ready.today,
            timezone_of_record=plan.timezone_of_record,
            focus_plan_id=plan.focus_plan_id, clinically_appropriate=True,
            caregiver_consent_documented=True,
            no_billing_guarantee_acknowledged=True, attested_at=self._now())
        generation = self._repos.identity_claims.next_generation(
            ClaimKind.RTM_MONITORING_PERIOD,
            key_digest(episode.episode_id, ready.month))

        def _write(store):
            tx = self._rtm._repos_factory(store)
            tx.rtm_episodes.create(episode)          # create-only, derived id
            period = self._period_claim(tx, episode.episode_id, ready.month,
                                        draft, generation,
                                        principal.application_id)
            tx.rtm_periods.create(period)
            tx.rtm_startup_attestations.create(attestation)
            return period

        try:
            period = self._repos.store.run_in_transaction(_write)
        except (DuplicateRecord, DocumentStoreError):
            # Another identical start won. Converge on its state; never a
            # second episode, period or attestation.
            again = self.readiness(principal, child_id)
            if again.state == ACTIVE and not again.blockers:
                return StartResult(
                    again.episode, again.period,
                    self._repos.rtm_startup_attestations.find_for_episode(
                        again.episode.episode_id), False, False)
            raise RTMConflict("RTM start conflicted; reload and retry") from None

        self._rtm._audit(
            AuditAction.RTM_MONITORING_STARTED, AuditResult.SUCCESS,
            RESOURCE_STARTUP, principal=principal, child_id=child_id,
            resource_id=episode.episode_id, request_id=request_id,
            episode_id=episode.episode_id, period_id=period.period_id,
            cycle_month=ready.month,
            startup_attestation_id=attestation.attestation_id,
            rule_version=RTM_STARTUP_RULE_VERSION)
        return StartResult(episode, period, attestation, True, True)

    def _open_month(self, principal, ready, request_id):
        """Month rollover: the clinician opens THIS month's period through the
        existing `open_period` (claim-protected); a concurrent loser converges."""
        try:
            period = self._rtm.open_period(
                principal, ready.episode.episode_id, ready.plan.focus_plan_id,
                cycle_month=ready.month, request_id=request_id)
            created = True
        except RTMConflict:
            again = self.readiness(principal, ready.episode.child_id)
            if again.state != ACTIVE:
                raise
            period, created = again.period, False
        return StartResult(
            ready.episode, period,
            self._repos.rtm_startup_attestations.find_for_episode(
                ready.episode.episode_id), False, created)


__all__ = ["ACTIVE", "MONTH_NOT_OPEN", "NOT_STARTED", "Readiness",
           "RTMStartupService", "StartResult"]
