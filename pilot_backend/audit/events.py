"""pilot_backend/audit/events.py — what happened, who did it, and to which record.

An audit log is the one structure that is read precisely when something has
gone wrong, so it has two hard properties: it must be complete enough to
reconstruct an access decision, and it must never itself become a second copy
of the clinical record.

## Metadata is key-allowlisted, not content-filtered

`metadata` accepts only keys in `ALLOWED_METADATA_KEYS`. This is the structural
choice, and it is the opposite of scanning values for clinical-looking text:

  * a denylist fails open — the day someone adds `note_excerpt`, it is logged
    until a reviewer notices;
  * an allowlist fails closed — a new key raises until someone deliberately
    adds it here, in a file whose whole purpose is to be reviewed.

Values are additionally constrained to short scalars. Free clinical text is
long and contains newlines; a 64-character single-line cap will not stop a
determined caller, but it does stop the realistic accident of passing a whole
note, concern or diagnosis through as "context".

## Identifiers are not content

Recording `child_id` is required — an audit trail that cannot say which child
was accessed is not an audit trail. An opaque `chld_<uuid4>` is a reference,
not clinical information, and resolving it needs authorized access to the
system that issued it.

## The timestamp is server-generated

`occurred_at` is stamped here, never accepted from a caller. A client-supplied
audit timestamp is a client-controlled audit trail.
"""

from __future__ import annotations

from dataclasses import dataclass, field, replace
from datetime import datetime, timezone
from enum import Enum
from typing import Mapping, Optional

from ..domain.ids import new_audit_event_id
from ..domain.roles import ActorRole


class AuditMetadataError(ValueError):
    """Metadata violated the allowlist or the value constraints.

    PHI-safe: the message names the offending KEY, never the value.
    """

    PHI_SAFE_MESSAGE = True


class AuditAction(str, Enum):
    """The actions the pilot can record.

    Most have no business operation behind them in 0.2 — the infrastructure is
    what this phase delivers, not the workflows. They are declared now so that
    0.3 emits an already-reviewed constant instead of inventing a string, and
    so the shape of the eventual audit trail is reviewable today.
    """

    AUTHORIZATION_FAILURE = "authorization_failure"
    AUTHENTICATION_FAILURE = "authentication_failure"
    CHILD_ACCESS_GRANTED = "child_access_granted"
    CHILD_ACCESS_REVOKED = "child_access_revoked"
    CHILD_CREATED = "child_created"
    PROFILE_UPDATED = "profile_updated"
    PROVIDER_CONNECTED = "provider_connected"
    PROVIDER_DISCONNECTED = "provider_disconnected"
    NOTE_CREATED = "note_created"
    NOTE_UPDATED = "note_updated"
    ACTIVITY_CHANGED = "activity_changed"
    EXPORT_CREATED = "export_created"
    ADMIN_CHANGE = "admin_change"
    RECORD_FINALIZED = "record_finalized"
    RECORD_AMENDED = "record_amended"
    # 0.4A longitudinal identity.
    SOURCE_LINK_CREATED = "source_link_created"
    SOURCE_LINK_ENDED = "source_link_ended"
    SOURCE_LINK_REPLACED = "source_link_replaced"
    MANAGING_CLINICIAN_ASSIGNED = "managing_clinician_assigned"
    MANAGING_CLINICIAN_ENDED = "managing_clinician_ended"
    MANAGING_CLINICIAN_TRANSFERRED = "managing_clinician_transferred"
    # 0.4B goals. Suggesting, approving and editing are three DIFFERENT
    # actions, not one "goal changed". Collapsing them would leave the trail
    # unable to answer whether a human ever approved the wording that shipped.
    GOAL_SUGGESTIONS_GENERATED = "goal_suggestions_generated"
    GOAL_SUGGESTION_DECLINED = "goal_suggestion_declined"
    CLINICAL_GOAL_APPROVED = "clinical_goal_approved"
    CAREGIVER_GOAL_APPROVED = "caregiver_goal_approved"
    GOAL_VERSION_ADDED = "goal_version_added"
    GOAL_STATUS_CHANGED = "goal_status_changed"
    # 0.4C monthly focus plan.
    MONTHLY_PLAN_CREATED = "monthly_plan_created"
    MONTHLY_PLAN_ACTIVATED = "monthly_plan_activated"
    MONTHLY_PLAN_CLOSED = "monthly_plan_closed"
    GOAL_ALLOCATED = "goal_allocated"
    GOAL_ALLOCATION_REPRIORITIZED = "goal_allocation_reprioritized"
    # 0.4D weekly layer.
    WEEKLY_CYCLE_CREATED = "weekly_cycle_created"
    WEEKLY_CYCLE_ALLOCATED = "weekly_cycle_allocated"
    WEEKLY_CYCLE_RELEASED = "weekly_cycle_released"
    WEEKLY_PLAN_LINKED = "weekly_plan_linked"
    WEEKLY_PLAN_SNAPSHOT_CAPTURED = "weekly_plan_snapshot_captured"
    # 0.4E evidence and adaptation. An observation, a plan edit and a
    # clinician decision are three DIFFERENT actions. Collapsing them would
    # leave the trail unable to distinguish what a child did from what an
    # adult decided — the distinction the whole slice is built around.
    OBSERVATION_RECORDED = "observation_recorded"
    PLAN_CUSTOMIZATION_RECORDED = "plan_customization_recorded"
    ACTIVITY_DEFERRED = "activity_deferred"
    DEFER_OVERRIDDEN = "defer_overridden"
    THERAPIST_INTERVENTION_CREATED = "therapist_intervention_created"
    ADAPTATION_RECORDED = "adaptation_recorded"
    # 0.4F RTM evidence. Opening and closing an episode are separate
    # actions from opening and finalizing a MONTH, because they are separate
    # clinical events — a trail that conflated them could not answer whether
    # a course of treatment ended or just a calendar page turned.
    RTM_EPISODE_OPENED = "rtm_episode_opened"
    RTM_EPISODE_CLOSED = "rtm_episode_closed"
    RTM_TECHNOLOGY_DECLARED = "rtm_technology_declared"
    RTM_PERIOD_OPENED = "rtm_period_opened"
    RTM_PERIOD_FINALIZED = "rtm_period_finalized"
    THERAPIST_REVIEW_RECORDED = "therapist_review_recorded"
    CLINICAL_ACTION_RECORDED = "clinical_action_recorded"
    TIME_ENTRY_RECORDED = "time_entry_recorded"
    TIME_ENTRY_CORRECTED = "time_entry_corrected"
    SYNCHRONOUS_INTERACTION_RECORDED = "synchronous_interaction_recorded"
    # 0.4G derived artefacts and reporting.
    RTM_EVIDENCE_SUMMARY_GENERATED = "rtm_evidence_summary_generated"
    CODING_ASSISTANCE_GENERATED = "coding_assistance_generated"
    CODING_ASSISTANCE_DECIDED = "coding_assistance_decided"
    MONTH_END_REPORT_FINALIZED = "month_end_report_finalized"
    MONTH_END_REPORT_AMENDED = "month_end_report_amended"
    # 0.5A integration identity. Bootstrapping an identity and LINKING a
    # source session are separate actions: one creates an app identity, the
    # other binds an external id to a canonical child, and a trail that
    # merged them could not answer which happened.
    CAREGIVER_IDENTITY_BOOTSTRAPPED = "caregiver_identity_bootstrapped"
    PARENT_SESSION_LINKED = "parent_session_linked"
    CAREGIVER_CHILD_LINKED = "caregiver_child_linked"

    # 0.5B provider identity and the connection lifecycle.
    #
    # PROVISIONED is deliberately distinct from CAREGIVER_IDENTITY_BOOTSTRAPPED
    # rather than one shared "identity created" action carrying a role in
    # metadata: one is self-service by the person signing in, the other is an
    # ADMINISTRATIVE act performed on someone else's behalf, and an auditor
    # asking who created a clinician's identity must not have to infer that
    # from a metadata field.
    PROVIDER_IDENTITY_PROVISIONED = "provider_identity_provisioned"

    # The lifecycle is audited per TRANSITION rather than as one "connection
    # changed" action. Declining and revoking reach the same terminal place but
    # mean very different things — a family saying no, versus access being
    # taken away from a clinician who had it — and a trail that merged them
    # could not separate them afterwards.
    #
    # PROVIDER_CONNECTED and PROVIDER_DISCONNECTED already exist from 0.1 and
    # are REUSED for the accept and revoke/end transitions, not duplicated.
    PROVIDER_CONNECTION_INVITED = "provider_connection_invited"
    PROVIDER_CONNECTION_DECLINED = "provider_connection_declined"
    PROVIDER_CONNECTION_PAUSED = "provider_connection_paused"
    PROVIDER_CONNECTION_RESUMED = "provider_connection_resumed"

    # P0-B2a. The clinician confirming (or adjusting) a child's starting
    # developmental step for one plan. Written exactly once, in the SAME
    # transaction as the immutable placement, under an id derived from it.
    DEVELOPMENTAL_PLACEMENT_CONFIRMED = "developmental_placement_confirmed"

    # Therapist exception Slice 1. The managing clinician resolving ONE
    # developmental review item. Written exactly once, in the SAME
    # transaction as the immutable resolution, under an id derived from it.
    DEVELOPMENTAL_REVIEW_RESOLVED = "developmental_review_resolved"

    # Renewal Slice 1. The ONE closing evaluation of a placed plan, written in
    # the SAME transaction as the immutable evaluation, under a derived id.
    DEVELOPMENTAL_CLOSING_EVALUATED = "developmental_closing_evaluated"

    # RTM clinician work, Slice 1. Genex drafted a suggestion; the clinician
    # attested documented work (manual, from a suggestion, or a caregiver
    # interaction); the clinician discarded a suggestion.
    CLINICIAN_WORK_SUGGESTED = "clinician_work_suggested"
    CLINICIAN_WORK_ATTESTED = "clinician_work_attested"
    CLINICIAN_WORK_DISCARDED = "clinician_work_discarded"
    # RTM startup Slice 1: the managing clinician started RTM monitoring
    # (episode + current month + startup attestation, one transaction).
    RTM_MONITORING_STARTED = "rtm_monitoring_started"


class AuditResult(str, Enum):
    SUCCESS = "success"
    FAILURE = "failure"


#: The complete set of metadata keys an audit event may carry. Every entry is
#: a non-PHI operational fact. Adding one is a deliberate, reviewable edit.
ALLOWED_METADATA_KEYS = frozenset({
    "denial_reason",      # authz.Denial value
    "http_status",        # 200 / 401 / 403
    "environment",        # dev | test | prod
    "actor_practice_id",  # opaque prac_ id
    "connection_id",      # opaque ccxn_/pcxn_ id
    "revision_id",        # opaque revn_ id
    "record_version",     # integer version
    "schema_version",
    "route",              # path TEMPLATE, never a populated path
    "method",
    "source",             # subsystem name
    # 0.4A. All opaque identifiers or short enum values — never an external
    # system's clinical content, and never the external identifier itself,
    # which could be a Parent session id.
    "source_system",      # parent | therapist
    "link_id",            # opaque sslk_ id
    "assignment_id",      # opaque mcas_ id
    "claim_id",           # deterministic claim document id
    "claim_kind",
    "provider_id",        # opaque prov_ id
    "practice_id",        # opaque prac_ id
    # 0.4B/C. Opaque ids, short enums and small integers only.
    #
    # Deliberately EXCLUDED, and tested: goal text, the family-facing template,
    # a suggestion's rendered wording, an edit reason, a domain observation and
    # a milestone reference. Goal text is clinical content about a child, and
    # an edit reason is free text a clinician typed — the audit trail records
    # THAT a goal was approved and by whom, never what it said. `domain_key` is
    # excluded on the same grounds: which developmental domain a child's goal
    # addresses is a clinical fact, not an operational one.
    "suggestion_id",      # opaque gsug_ id
    "goal_kind",          # clinical | caregiver_approved
    "goal_id",            # opaque clgl_/cagl_ id
    "goal_version_id",    # opaque gver_ id
    "goal_status",        # active | paused | retired
    "edit_type",          # accepted_verbatim | modified | replaced | authored_fresh
    "suggestion_count",   # how many candidates were offered
    "focus_plan_id",      # opaque mfpl_ id
    "cycle_month",        # "YYYY-MM" — a calendar month, not a date of service
    "allocation_id",      # opaque galc_ id
    "priority_rank",      # small integer
    "emphasis_weight",    # small integer
    "policy_version",     # planning-policy-YYYY.MM
    "generator_version",  # goal-suggestion-engine-YYYY.MM
    "rule_version",       # suggestion-rules-YYYY.MM
    "plan_state",         # draft | active | closed
    # 0.4D/E. Opaque ids, short enums, small integers and booleans only.
    #
    # Deliberately EXCLUDED, and tested: observation text (and its reference
    # is excluded too), activity instructions, the activity's own label, a
    # clinician's clinical rationale or guidance text, goal text, a
    # difficulty or enjoyment rating, and a local date.
    #
    # `local_date` is excluded specifically: a date on which a named child
    # attempted a therapy activity is clinical content, and the audit trail
    # only needs the MONTH an event was attributed to in order to explain a
    # count. `attribution_month` carries that and nothing finer.
    "cycle_id",                 # opaque wcyc_ id
    "cycle_sequence",           # small integer, week N of the month
    "is_partial_week",          # boolean
    "engine_version",           # weekly-allocation-engine-YYYY.MM
    "snapshot_id",              # opaque wsnp_ id
    "activity_count",           # how many opportunities were placed
    "coverage_gap_count",       # how many floors could not be met
    "declared_capacity",        # small integer the family declared
    "event_id",                 # opaque obsv_ id
    "attempt_outcome",          # did_it | wasnt_ready_yet | didnt_want_to_try
    "attribution_month",        # "YYYY-MM" from the LOCAL date
    "signal_id",                # opaque csig_ id
    "customization_signal_type",
    "defer_id",                 # opaque dfer_ id
    "suppression_until_cycle",  # small integer
    "intervention_id",          # opaque invn_ id
    "intervention_action",      # endorse | adapt | replace | ...
    "intervention_scope",       # current_plan | future_cycle
    "adaptation_record_id",     # opaque adpt_ id
    "adaptation_origin",        # automatic | therapist_directed | mixed
    # 0.4F/G. Opaque ids, short enums, small integers and a YYYY-MM month.
    #
    # Deliberately EXCLUDED and asserted absent: clinical_interpretation,
    # narrative, activity_description, observation text, goal text, guidance
    # text and interaction notes. The trail records THAT a clinician
    # reviewed, acted, timed and interacted — never what they wrote.
    "episode_id",
    "period_id",
    "review_id",
    "action_id",
    "time_entry_id",
    "supersedes_time_entry_id",
    "interaction_id",
    "technology_id",
    "summary_id",
    "coding_summary_id",
    "report_id",
    "supersedes_report_id",   # opaque mrep_ id; amendment lineage
    "goal_count",
    "minutes",                 # a small integer, never a narrative
    "documented_minutes",
    "entry_method",            # always "manual"
    "interaction_modality",    # phone | video | in_person | other_synchronous
    "participant_type",
    "clinical_action_type",
    "regulatory_status",       # always "under_review" in October
    "period_status",
    "reviewed_event_count",
    "observation_event_count",
    "distinct_observed_local_dates",
    "candidate_count",
    "missing_flag_count",
    "coding_rule_set_id",
    "coding_rule_version",
    "confirmation_status",
    "report_version",
    "report_state",
    # 0.5A. Opaque ids, short enums and a NON-REVERSIBLE fingerprint.
    #
    # `subject_fingerprint` is sha256(auth_subject)[:32]. The raw auth subject
    # is a Firebase account identifier and never enters an audit record, a log
    # line or the claim document — the fingerprint exists so provenance is
    # traceable without storing the account id.
    #
    # Deliberately ABSENT and asserted: auth_subject, email, owner_uid,
    # session contents, child name, diagnosis, concern, notes, plan content.
    "caregiver_id",           # opaque cgvr_ id
    "subject_fingerprint",
    "holder_actor_type",      # caregiver | provider
    "integration_state",      # e.g. SECOND_SESSION_UNRESOLVED
    "signal_count",             # how many signals explained the change
    # 0.5B connection lifecycle. Both are short closed enums, not free text.
    #
    # `initiated_by` is the audit-visible half of the invitation rule: a
    # provider-initiated connection can only exist where a family handed over
    # an invitation token, so WHO started a relationship is the fact an auditor
    # needs to tell a family-invited clinician from a self-asserted one.
    "initiated_by",           # caregiver | provider
    "connection_status",      # pending | active | declined | paused | ...
    # P0-B2a placement provenance. Opaque internal ids, small integers and
    # short closed enums ONLY — no caregiver answers, no bridge wording, no
    # age. `starting_node_ref` is an opaque node1: id, never shown to a family.
    "placement_id",           # opaque dplc_ id
    "ladder_ref",             # opaque ldr1: envelope id
    "starting_node_ref",      # opaque node1: id
    "starting_node_index",    # 0..4
    "proposed_node_ref",      # opaque node1: id, or empty
    "placement_source",       # confirmed_baseline_proposal | ... | clinician_choice
    "proposal_basis",         # baseline | previous_plan
    "baseline_status",        # consistent | needs_clinician_confirmation | absent
    "previous_placement_id",  # opaque dplc_ id, or empty
    # Therapist exception Slice 1 resolution provenance. Opaque ids, small
    # integers and closed enums ONLY. No caregiver text, no observation
    # content: the movement id is the link to the evidence.
    "resolution_id",          # opaque drsl_ id
    "movement_id",            # opaque dmov_ id
    "review_reason",          # wasnt_ready | conflicting_signals | ...
    "attempted_direction",    # up | down | empty
    "resolution_action",      # keep_current_step
    "step_before_ref",        # opaque node1: id
    "step_before_index",      # 0..4
    "step_after_ref",         # opaque node1: id
    "step_after_index",       # 0..4
    # Renewal Slice 1 closing evaluation. Opaque id and closed enums only; the
    # source/proposed steps reuse step_before_*/step_after_*.
    "closing_evaluation_id",  # opaque dcev_ id
    "evaluation_outcome",     # moved | no_move | requires_clinician_review
    "evaluation_reason",      # the movement rule's closed reason code
    # RTM clinician work, Slice 1. Opaque ids, closed enums, small integers.
    # Never the clinical outcome, never a category NAME list (a count only).
    "suggestion_id",          # opaque cwsg_ id
    "work_trigger",           # active_review | review_resolution | renewal_decision
    "work_source",            # manual | genex_suggested | caregiver_interaction
    "work_category_count",    # 1..8
    # RTM startup Slice 1. An opaque id (rule_version carries the version);
    # the start DATE stays in the therapist-only attestation record and
    # cycle_month carries only the month.
    "startup_attestation_id",  # opaque rsta_ id
})

_MAX_METADATA_VALUE_LENGTH = 64


def _validate_metadata(metadata: Mapping[str, object]) -> Mapping[str, str]:
    validated = {}
    for key, value in (metadata or {}).items():
        if key not in ALLOWED_METADATA_KEYS:
            raise AuditMetadataError(f"metadata key not permitted in audit events: {key}")
        if isinstance(value, bool) or isinstance(value, int):
            validated[key] = str(value)
            continue
        if not isinstance(value, str):
            raise AuditMetadataError(f"metadata value for {key} must be a short scalar")
        if len(value) > _MAX_METADATA_VALUE_LENGTH:
            raise AuditMetadataError(f"metadata value for {key} exceeds the scalar length limit")
        if "\n" in value or "\r" in value:
            raise AuditMetadataError(f"metadata value for {key} must be single-line")
        validated[key] = value
    return validated


@dataclass(frozen=True)
class AuditEvent:
    """One recorded action. Immutable once built."""

    event_id: str
    occurred_at: datetime
    action: AuditAction
    result: AuditResult
    resource_type: str
    #: Opaque application id of the thing acted on. None for actions with no
    #: single subject (a failed authentication has no resource).
    resource_id: Optional[str] = None
    child_id: Optional[str] = None
    #: The authenticated actor's APPLICATION id. None only when authentication
    #: itself failed and no principal was ever resolved.
    actor_application_id: Optional[str] = None
    #: Provider-issued subject. Retained because an audit reader investigating
    #: a compromised credential needs the credential, not just the record.
    actor_auth_subject: Optional[str] = None
    actor_role: Optional[ActorRole] = None
    request_id: str = ""
    metadata: Mapping[str, str] = field(default_factory=dict)
    schema_version: str = "october-pilot-0.2"

    def __post_init__(self) -> None:
        object.__setattr__(self, "metadata", _validate_metadata(self.metadata))
        if self.occurred_at.tzinfo is None:
            raise AuditMetadataError("audit timestamps must be timezone-aware")
        if not (self.resource_type or "").strip():
            raise AuditMetadataError("audit events must name a resource type")

    @staticmethod
    def build(action: AuditAction, result: AuditResult, resource_type: str, *,
              resource_id: Optional[str] = None,
              child_id: Optional[str] = None,
              actor_application_id: Optional[str] = None,
              actor_auth_subject: Optional[str] = None,
              actor_role: Optional[ActorRole] = None,
              request_id: str = "",
              metadata: Optional[Mapping[str, object]] = None,
              now: Optional[datetime] = None) -> "AuditEvent":
        """Construct an event with a SERVER-generated id and timestamp.

        `now` is injectable for deterministic tests only; there is no parameter
        by which a request could supply either value.
        """
        return AuditEvent(
            event_id=new_audit_event_id(),
            occurred_at=now or datetime.now(timezone.utc),
            action=action,
            result=result,
            resource_type=resource_type,
            resource_id=resource_id,
            child_id=child_id,
            actor_application_id=actor_application_id,
            actor_auth_subject=actor_auth_subject,
            actor_role=actor_role,
            request_id=request_id,
            metadata=dict(metadata or {}),
        )

    def with_metadata(self, **extra: object) -> "AuditEvent":
        merged = dict(self.metadata)
        merged.update(extra)
        return replace(self, metadata=merged)
