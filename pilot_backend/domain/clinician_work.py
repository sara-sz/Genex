"""pilot_backend/domain/clinician_work.py — Genex suggests, the clinician attests.

RTM clinician work, Pilot Slice 1. Three create-only SIDECAR records around
the existing documentation model (`rtm_documentation.py`), which is reused,
not replaced:

    ClinicianWorkSuggestion   what Genex DETECTED: an active review session or
                              an explicit clinician decision, the observed
                              active seconds, the categories and minutes it
                              suggests. Immutable — Hannah's edits never touch
                              it, so the raw provenance survives.
    ClinicianWorkDisposition  what Hannah did with ONE suggestion: confirmed
                              (-> the time entry) or discarded. Id derived from
                              the suggestion, so a suggestion is decided once.
    ClinicianWorkAttestation  the clinician-ATTESTED facts of ONE time entry:
                              work categories (several allowed), clinical
                              outcome, "already in another billed service",
                              the attestation itself, and the source (manual /
                              genex_suggested / caregiver_interaction).

The AUTHORITATIVE documented record stays `TimeEntry` — clinician-entered
minutes (`TimeEntryMethod.MANUAL`, unchanged and still single-valued: a
confirmed suggestion is minutes the clinician typed or accepted, never a
measurement). Monthly totals keep summing CURRENT time entries only, so a
draft can never move them. A correction supersedes the time entry exactly as
before and gets a NEW attestation; the original entry and attestation remain.

Why sidecars: the codec refuses any key-set mismatch, so adding fields to
`TimeEntry` would make every stored entry undecodable.
"""

from __future__ import annotations

import hashlib
from dataclasses import dataclass, field
from datetime import date, datetime
from enum import Enum
from typing import Optional, Tuple

from .entities import SCHEMA_VERSION, utc_now
from .enums import Visibility
from .ids import new_id

#: Recorded on every suggestion. A new detection rule is a new version.
CLINICIAN_WORK_RULE_VERSION = "clinician-work-rules-2026.12-s1"

#: A review session shorter than this is incidental (a page load, a glance) and
#: never becomes a suggestion.
MIN_ACTIVE_SECONDS = 60
#: One session never suggests more than this; a longer claim is clipped (the
#: raw detected seconds are still recorded) and the clinician decides.
MAX_SUGGESTED_MINUTES = 60


class ClinicianWorkError(ValueError):
    """Invalid clinician work. PHI-safe: names the rule, never text."""

    PHI_SAFE_MESSAGE = True


class WorkCategory(str, Enum):
    REVIEWED_CAREGIVER_MONITORING = "reviewed_caregiver_monitoring"
    REVIEWED_THERAPY_RESPONSE = "reviewed_therapy_response"
    REVIEWED_ADHERENCE = "reviewed_adherence"
    CLINICAL_DECISION_MAKING = "clinical_decision_making"
    MODIFIED_HOME_PROGRAM = "modified_home_program"
    PROVIDED_CAREGIVER_GUIDANCE = "provided_caregiver_guidance"
    CAREGIVER_INTERACTION = "caregiver_interaction"
    RTM_DOCUMENTATION = "rtm_documentation"


class WorkTrigger(str, Enum):
    """What the CLINICIAN did that Genex noticed. Machine actions (P0-B1,
    P0-B2a movement, closing evaluation, summaries) have no member: they
    can never produce a suggestion."""

    ACTIVE_REVIEW = "active_review"          # an active monitoring-review session
    REVIEW_RESOLUTION = "review_resolution"  # resolved a Needs-your-review item
    RENEWAL_DECISION = "renewal_decision"    # activated a successor at renewal


class WorkSource(str, Enum):
    MANUAL = "manual"
    GENEX_SUGGESTED = "genex_suggested"
    CAREGIVER_INTERACTION = "caregiver_interaction"


class WorkDispositionKind(str, Enum):
    CONFIRMED = "confirmed"
    DISCARDED = "discarded"


#: Reviewed data areas the Therapist UI may report for an active session, and
#: the category each one suggests.
REVIEW_AREAS = {
    "caregiver_monitoring": WorkCategory.REVIEWED_CAREGIVER_MONITORING,
    "therapy_response": WorkCategory.REVIEWED_THERAPY_RESPONSE,
    "adherence": WorkCategory.REVIEWED_ADHERENCE,
}


def _categories(values) -> Tuple[WorkCategory, ...]:
    out = []
    for v in values:
        out.append(v if isinstance(v, WorkCategory) else WorkCategory(v))
    return tuple(sorted(set(out), key=lambda c: c.value))


def suggestion_decision_id(trigger: WorkTrigger, ref: str,
                           provider_id: str) -> str:
    """One suggestion per (clinician decision, clinician): a retry of the same
    decision never suggests the same work twice."""
    digest = hashlib.sha256(
        f"clinician_work|{trigger.value}|{ref}|{provider_id}".encode("utf-8"))
    return f"cwsg_{digest.hexdigest()[:32]}"


def disposition_id(suggestion_id: str) -> str:
    digest = hashlib.sha256(f"clinician_work_disposition|{suggestion_id}"
                            .encode("utf-8"))
    return f"cwdp_{digest.hexdigest()[:32]}"


def attestation_id(time_entry_id: str) -> str:
    digest = hashlib.sha256(f"clinician_work_attestation|{time_entry_id}"
                            .encode("utf-8"))
    return f"cwat_{digest.hexdigest()[:32]}"


def suggested_minutes_for(active_seconds: Optional[int]) -> Optional[int]:
    if active_seconds is None:
        return None
    return max(1, min(MAX_SUGGESTED_MINUTES, round(active_seconds / 60)))


@dataclass(frozen=True)
class ClinicianWorkSuggestion:
    """What Genex detected. Immutable; never edited by the clinician."""

    suggestion_id: str
    child_id: str
    provider_id: str
    period_id: str
    local_date: str
    timezone_of_record: str
    trigger: WorkTrigger
    #: The decision's own record (a movement id, a successor plan id); "" for
    #: an active review session.
    trigger_ref: str
    #: Observed ACTIVE seconds (visible, focused, recently interacted). None
    #: when Genex saw a decision but no timed session — the clinician enters
    #: the minutes.
    detected_active_seconds: Optional[int]
    suggested_minutes: Optional[int]
    suggested_categories: Tuple[WorkCategory, ...]
    #: Which data areas the session actively reviewed (provenance).
    reviewed_areas: Tuple[str, ...] = ()
    rule_version: str = CLINICIAN_WORK_RULE_VERSION
    created_at: datetime = field(default_factory=utc_now)
    schema_version: str = SCHEMA_VERSION

    VISIBILITY = Visibility.THERAPIST_ONLY

    def __post_init__(self) -> None:
        object.__setattr__(self, "suggested_categories",
                           _categories(self.suggested_categories))
        object.__setattr__(self, "reviewed_areas",
                           tuple(sorted(set(self.reviewed_areas))))
        if not self.suggested_categories:
            raise ClinicianWorkError("a suggestion names at least one category")
        if not set(self.reviewed_areas) <= set(REVIEW_AREAS):
            raise ClinicianWorkError("unknown reviewed area")
        if self.trigger is WorkTrigger.ACTIVE_REVIEW:
            if self.detected_active_seconds is None or \
                    self.detected_active_seconds < MIN_ACTIVE_SECONDS:
                raise ClinicianWorkError("an incidental session is not work")
            if self.trigger_ref:
                raise ClinicianWorkError("a review session has no decision ref")
        elif not (self.trigger_ref or "").strip():
            raise ClinicianWorkError("a decision suggestion names its decision")
        if self.suggested_minutes != suggested_minutes_for(
                self.detected_active_seconds):
            raise ClinicianWorkError("suggested minutes derive from the session")
        try:
            date.fromisoformat(self.local_date)
        except ValueError:
            raise ClinicianWorkError("local_date must be an ISO date") from None

    @staticmethod
    def create(*, child_id: str, provider_id: str, period_id: str,
               local_date: str, timezone_of_record: str, trigger: WorkTrigger,
               trigger_ref: str = "", active_seconds: Optional[int] = None,
               categories, reviewed_areas=(),
               now: Optional[datetime] = None) -> "ClinicianWorkSuggestion":
        sid = (new_id("cwsg") if trigger is WorkTrigger.ACTIVE_REVIEW
               else suggestion_decision_id(trigger, trigger_ref, provider_id))
        return ClinicianWorkSuggestion(
            suggestion_id=sid, child_id=child_id, provider_id=provider_id,
            period_id=period_id, local_date=local_date,
            timezone_of_record=timezone_of_record, trigger=trigger,
            trigger_ref=trigger_ref, detected_active_seconds=active_seconds,
            suggested_minutes=suggested_minutes_for(active_seconds),
            suggested_categories=tuple(categories),
            reviewed_areas=tuple(reviewed_areas),
            created_at=now or utc_now())


@dataclass(frozen=True)
class ClinicianWorkDisposition:
    """The clinician's decision on ONE suggestion. Immutable, create-only."""

    disposition_id: str
    suggestion_id: str
    child_id: str
    provider_id: str
    kind: WorkDispositionKind
    #: The documented time entry, for a CONFIRMED suggestion ("" otherwise).
    time_entry_id: str = ""
    decided_at: datetime = field(default_factory=utc_now)
    schema_version: str = SCHEMA_VERSION

    VISIBILITY = Visibility.THERAPIST_ONLY

    def __post_init__(self) -> None:
        if self.disposition_id != disposition_id(self.suggestion_id):
            raise ClinicianWorkError("disposition id derives from its suggestion")
        if (self.kind is WorkDispositionKind.CONFIRMED) != bool(self.time_entry_id):
            raise ClinicianWorkError("only a confirmation names a time entry")


@dataclass(frozen=True)
class ClinicianWorkAttestation:
    """The clinician-attested facts of ONE documented time entry."""

    attestation_id: str
    time_entry_id: str
    period_id: str
    child_id: str
    provider_id: str
    source: WorkSource
    categories: Tuple[WorkCategory, ...]
    #: Clinician-authored. Never generated, never in audit metadata.
    clinical_outcome: str
    included_in_other_billed_service: bool
    #: The explicit attestation. Always True: an unattested record is refused.
    attested: bool
    suggestion_id: str = ""
    interaction_id: str = ""
    attested_at: datetime = field(default_factory=utc_now)
    schema_version: str = SCHEMA_VERSION

    VISIBILITY = Visibility.THERAPIST_ONLY

    def __post_init__(self) -> None:
        object.__setattr__(self, "categories", _categories(self.categories))
        if self.attestation_id != attestation_id(self.time_entry_id):
            raise ClinicianWorkError("attestation id derives from its time entry")
        if self.attested is not True:
            raise ClinicianWorkError("the clinician must attest the work")
        if not self.categories:
            raise ClinicianWorkError("at least one work category is required")
        if not (self.clinical_outcome or "").strip():
            raise ClinicianWorkError("a clinical outcome is required")
        if (self.source is WorkSource.GENEX_SUGGESTED) != bool(self.suggestion_id):
            raise ClinicianWorkError("only a confirmed suggestion names one")
        if (self.source is WorkSource.CAREGIVER_INTERACTION) != bool(
                self.interaction_id):
            raise ClinicianWorkError("only a caregiver interaction names one")
        if self.source is WorkSource.CAREGIVER_INTERACTION and \
                WorkCategory.CAREGIVER_INTERACTION not in self.categories:
            raise ClinicianWorkError("an interaction is categorised as one")


__all__ = [
    "CLINICIAN_WORK_RULE_VERSION",
    "ClinicianWorkAttestation",
    "ClinicianWorkDisposition",
    "ClinicianWorkError",
    "ClinicianWorkSuggestion",
    "MAX_SUGGESTED_MINUTES",
    "MIN_ACTIVE_SECONDS",
    "REVIEW_AREAS",
    "WorkCategory",
    "WorkDispositionKind",
    "WorkSource",
    "WorkTrigger",
    "attestation_id",
    "disposition_id",
    "suggested_minutes_for",
    "suggestion_decision_id",
]
