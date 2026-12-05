"""pilot_backend/domain/rtm_startup.py — starting RTM monitoring (Pilot Slice 1).

Starting RTM means ONE thing: the managing clinician enables Genex's RTM
monitoring/documentation workflow for this child. It is NOT a reimbursement
decision, a payer-coverage check, a claim, or a technology-eligibility
statement — `RTMTechnology` stays `UNDER_REVIEW` and nothing here touches it.

What already existed, reused unchanged: `RTMEpisode` (opened by the managing
clinician, clinical goals only, closed only explicitly) and
`RTMMonitoringPeriod` (one calendar month per episode, unique by an identity
claim on (episode, month)).

What is NEW, and only this:

* `RTMStartupAttestation` — the clinician's explicit startup confirmations.
  Caregiver RTM consent was not represented anywhere in the system; for the
  December Pilot it is a CLINICIAN CONFIRMATION that the acknowledgment was
  obtained/documented under the Pilot process — not a consent subsystem, and
  never a caregiver-facing record. One per episode (derived id), create-only.
* `startup_episode_id` — the episode id a START derives from (child,
  generation), generation = how many of the child's episodes are CLOSED. Eight
  concurrent starts therefore race for ONE document and exactly one wins; a
  start after an explicit close gets a fresh id. `RTMService.open_episode`
  (random ids, service-only) is untouched.
"""

from __future__ import annotations

import hashlib
from dataclasses import dataclass, field
from datetime import date, datetime

from .entities import SCHEMA_VERSION, utc_now
from .enums import Visibility
from .ids import RTM_EPISODE_PREFIX, RTM_STARTUP_ATTESTATION_PREFIX
from .monthly_plan import validate_timezone

#: Recorded on every startup attestation and audit event.
RTM_STARTUP_RULE_VERSION = "rtm-startup-2026.12-s1"


class RTMStartupError(ValueError):
    """Invalid startup record. PHI-safe: names the rule, never text."""

    PHI_SAFE_MESSAGE = True


def _digest(*parts: str) -> str:
    return hashlib.sha256("|".join(parts).encode("utf-8")).hexdigest()[:32]


def startup_episode_id(child_id: str, generation: int) -> str:
    """The episode a start creates: one id per (child, closed-episode count)."""
    return f"{RTM_EPISODE_PREFIX}_{_digest('rtm_start', child_id, str(generation))}"


def startup_attestation_id(episode_id: str) -> str:
    return f"{RTM_STARTUP_ATTESTATION_PREFIX}_{_digest('rtm_start_attest', episode_id)}"


@dataclass(frozen=True)
class RTMStartupAttestation:
    """The managing clinician's startup confirmations for ONE episode."""

    attestation_id: str
    episode_id: str
    child_id: str
    provider_id: str
    #: The server date in the plan's timezone when she started. Never chosen
    #: by the caller: no backdating, no future-dating.
    start_local_date: str
    timezone_of_record: str
    focus_plan_id: str
    #: RTM monitoring is clinically appropriate for this child.
    clinically_appropriate: bool
    #: The caregiver's RTM acknowledgment/consent was obtained and documented
    #: according to the Pilot process (outside Genex).
    caregiver_consent_documented: bool
    #: Genex supports RTM workflow/documentation; it does not guarantee
    #: billing or reimbursement.
    no_billing_guarantee_acknowledged: bool
    attested_at: datetime = field(default_factory=utc_now)
    rule_version: str = RTM_STARTUP_RULE_VERSION
    schema_version: str = SCHEMA_VERSION

    VISIBILITY = Visibility.THERAPIST_ONLY

    def __post_init__(self) -> None:
        if self.attestation_id != startup_attestation_id(self.episode_id):
            raise RTMStartupError("attestation id derives from its episode")
        for label in ("clinically_appropriate", "caregiver_consent_documented",
                      "no_billing_guarantee_acknowledged"):
            if getattr(self, label) is not True:
                raise RTMStartupError(f"starting RTM requires {label}")
        for label in ("episode_id", "child_id", "provider_id", "focus_plan_id"):
            if not (getattr(self, label) or "").strip():
                raise RTMStartupError(f"a startup attestation requires {label}")
        try:
            date.fromisoformat(self.start_local_date)
        except (TypeError, ValueError):
            raise RTMStartupError("start_local_date must be an ISO date") from None
        object.__setattr__(self, "timezone_of_record",
                           validate_timezone(self.timezone_of_record))


__all__ = [
    "RTMStartupAttestation",
    "RTMStartupError",
    "RTM_STARTUP_RULE_VERSION",
    "startup_attestation_id",
    "startup_episode_id",
]
