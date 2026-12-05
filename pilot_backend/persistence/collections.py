"""pilot_backend/persistence/collections.py — where each record type lives.

## The pilot store is not the Parent 2.3 store

Every collection name carries the `pilot_` prefix. That is not cosmetic: it is
the structural half of the §6 separation requirement. The Parent 2.3 session
store is a GCS bucket holding `sessions/{uid}/{session_id}.json` objects — a
different service, a different product (object storage, not documents), and a
protected historical baseline. There is no name under this prefix that could
resolve to it, and `pilot_backend` contains no GCS client, no bucket name and
no object path.

The configuration layer enforces the other half: `PilotSettings` refuses to
construct if any configured value names a Parent 2.3 resource, in every
environment.

Structured clinical persistence for the pilot is Firestore. GCS remains
available for later object/file/export/backup work, which is a separate store
with a separate decision — not something this module can reach by accident.
"""

from __future__ import annotations

from typing import Mapping

PILOT_COLLECTION_PREFIX = "pilot_"

#: Logical record type -> collection name. The only names this package writes.
COLLECTIONS: Mapping[str, str] = {
    "practice": "pilot_practices",
    "provider": "pilot_providers",
    "caregiver": "pilot_caregivers",
    "child": "pilot_children",
    "caregiver_child_connection": "pilot_caregiver_child_connections",
    "provider_child_connection": "pilot_provider_child_connections",
    "audit_event": "pilot_audit_events",
    "revision": "pilot_revisions",
    "child_context": "pilot_child_contexts",
    "source_system_link": "pilot_source_system_links",
    "managing_clinician": "pilot_managing_clinicians",
    "identity_claim": "pilot_identity_claims",
    # 0.5A. SUBJECT-scoped uniqueness, deliberately NOT in
    # pilot_identity_claims: that collection is child-scoped and an
    # auth-subject binding is won before any child exists.
    "auth_subject_claim": "pilot_auth_subject_claims",
    # 0.4B goals. Suggestions, versions and the two approved-goal types are
    # four collections, not one with a discriminator field. A query that means
    # "every clinician-approved goal for this child" must not be able to return
    # a caregiver-approved one because a filter was omitted.
    "goal_suggestion": "pilot_goal_suggestions",
    "goal_version": "pilot_goal_versions",
    # 0.5E-A canonical anchors. SIDECAR collections: adding a field to
    # GoalSuggestion or ClinicalGoal would make every already-stored
    # document undecodable, because the codec refuses any key-set
    # mismatch. Absence of an anchor row IS the unmappable state.
    "suggestion_canonical_anchor": PILOT_COLLECTION_PREFIX + "suggestion_anchors",
    "clinical_goal_anchor": PILOT_COLLECTION_PREFIX + "clinical_goal_anchors",
    # 0.5F-A2 Parent -> Pilot baseline projection. Written ONLY by the
    # authenticated Parent service through the internal projection endpoint,
    # and create-only: Parent remains the system of record, so a projection is
    # a copy that may never be edited here.
    "parent_baseline_projection": PILOT_COLLECTION_PREFIX + "parent_baseline_projections",
    # 0.6A-1F A2 v2 skill-level projection. A DEDICATED collection, never a
    # schema-polymorphic document shared with v1.
    #
    # The mechanical reason is that the codec refuses any key-set mismatch in
    # both directions, so one collection holding two shapes would be
    # undecodable. The semantic reason is stronger: a v1 projection evidences at
    # most ONE skill per band and a v2 projection evidences every sibling, so a
    # query that could return either would make band completeness unanswerable
    # unless every caller remembered to check a discriminator first.
    "parent_baseline_projection_v2":
        PILOT_COLLECTION_PREFIX + "parent_baseline_projections_v2",
    # A2 v2.1 derived clinician profile. A SEPARATE collection from the v2
    # projection on purpose, and the separation is the safety property rather
    # than tidiness: the projection is the document goal generation reads, so
    # profile state living in it would hand the generator a legitimate
    # reference to profile state. Keyed by the SAME source identity, so a
    # clinician surface can join the two without the generator being able to.
    "parent_clinician_profile_v21":
        PILOT_COLLECTION_PREFIX + "parent_clinician_profiles_v21",
    # 0.5F-A3 Parent session handoff capability. Written ONLY by the
    # authenticated Parent service through the internal bootstrap endpoint, and
    # create-only: redemption is recorded as an identity claim, never as an edit
    # to the pending record. Holds a token DIGEST and no user identifier at all.
    "parent_session_claim": PILOT_COLLECTION_PREFIX + "parent_session_claims",
    # 0.5F-B deterministic suggestion generation. Create-only: the claim's
    # existence IS the record that one generation happened, written in the same
    # transaction as the suggestion and anchor it authorises. A SEPARATE
    # collection from pilot_identity_claims, which is child-identity scoped —
    # generation is not an identity constraint and must not borrow that meaning.
    "suggestion_generation_claim":
        PILOT_COLLECTION_PREFIX + "suggestion_generation_claims",
    "clinical_goal": "pilot_clinical_goals",
    "caregiver_goal": "pilot_caregiver_goals",
    # 0.4C monthly focus plan.
    "monthly_focus_plan": "pilot_monthly_focus_plans",
    "monthly_goal_allocation": "pilot_monthly_goal_allocations",
    "monthly_goal_snapshot": "pilot_monthly_goal_snapshots",
    # 0.4D weekly layer. These are the MONTHLY LAYER's records of a week, not
    # the Parent weekly plan — and Parent's plan store is a GCS bucket with no
    # Firestore collection at all, so no name here could resolve to it.
    "weekly_cycle": "pilot_weekly_cycles",
    "weekly_plan_link": "pilot_weekly_plan_links",
    "weekly_plan_snapshot": "pilot_weekly_plan_snapshots",
    "activity_goal_alignment": "pilot_activity_goal_alignments",
    "coverage_gap": "pilot_coverage_gaps",
    "capacity_ledger": "pilot_capacity_ledgers",
    # 0.4E evidence and adaptation. Observations and plan customizations are
    # separate collections because they are separate kinds of fact: one is
    # about an attempt, the other about a schedule. A query meaning "what did
    # the child do?" must not be able to return a plan edit.
    "observation_event": "pilot_observation_events",
    "customization_signal": "pilot_customization_signals",
    "defer_record": "pilot_defer_records",
    "therapist_intervention": "pilot_therapist_interventions",
    "adaptation_record": "pilot_adaptation_records",
    # P0-B1. The per-activity decision and the goal/version/anchor proof for
    # one Week N+1. A SIDECAR, not new AdaptationRecord fields: the codec
    # refuses any key-set mismatch, so widening that record would make every
    # stored row undecodable. Create-only, keyed by the cycle it explains.
    "weekly_adaptation_decision": "pilot_weekly_adaptation_decisions",
    # P0-B2a. Bridge-baseline answers (caregiver), the clinician-confirmed
    # starting step per plan, and one movement record per adaptive week.
    # Create-only sidecars; nothing here is a field on an earlier record.
    "bridge_baseline_answers": "pilot_bridge_baseline_answers",
    "developmental_placement": "pilot_developmental_placements",
    "developmental_movement": "pilot_developmental_movements",
    # Therapist exception Slice 1. The clinician's decision on ONE review
    # item, keyed by an id derived from the movement it resolves. A sidecar:
    # the movement itself is never widened or rewritten.
    "developmental_review_resolution":
        "pilot_developmental_review_resolutions",
    # Renewal Slice 1. ONE closing evaluation per placed plan, judging the
    # final released week's feedback for the successor's PROPOSAL only.
    "developmental_closing_evaluation":
        "pilot_developmental_closing_evaluations",
    # RTM clinician work, Slice 1. Genex's draft suggestions (immutable
    # provenance), the clinician's decision on each, and the attested facts of
    # each documented time entry. Sidecars around the RTM documentation model.
    "clinician_work_suggestion": "pilot_clinician_work_suggestions",
    "clinician_work_disposition": "pilot_clinician_work_dispositions",
    "clinician_work_attestation": "pilot_clinician_work_attestations",
    "rtm_startup_attestation": "pilot_rtm_startup_attestations",
    # 0.4F RTM evidence. An episode and a period are separate collections
    # because they have separate lifetimes: a month ending must not be able
    # to reach an episode row at all.
    "rtm_episode": "pilot_rtm_episodes",
    "rtm_period": "pilot_rtm_periods",
    "rtm_technology": "pilot_rtm_technologies",
    "therapist_review": "pilot_therapist_reviews",
    "clinical_action": "pilot_clinical_actions",
    "time_entry": "pilot_time_entries",
    "synchronous_interaction": "pilot_synchronous_interactions",
    # 0.4G derived artefacts. Separate collections so a regenerated summary
    # is a new row rather than an overwrite of one a clinician already read.
    "rtm_evidence_summary": "pilot_rtm_evidence_summaries",
    "coding_assistance_summary": "pilot_coding_assistance_summaries",
    "month_end_report": "pilot_month_end_reports",
}

#: Names this package must never address. Parent 2.3 / Beta infrastructure.
FORBIDDEN_COLLECTION_TARGETS = frozenset({
    "genex-api-dev-sessions-genex-mvp-2026",
    "genex-api-prod-sessions-genex-mvp-2026",
    "sessions",
})


class CollectionError(ValueError):
    """An unknown or unsafe collection was requested."""

    PHI_SAFE_MESSAGE = True


def collection_for(record_type: str) -> str:
    """Resolve a record type to its collection, refusing anything unregistered.

    Deliberately a lookup and not string interpolation: a caller cannot compose
    a collection name, so no request value can ever influence which collection
    is addressed.
    """
    try:
        name = COLLECTIONS[record_type]
    except KeyError:
        raise CollectionError(f"unregistered record type: {record_type}")
    if not name.startswith(PILOT_COLLECTION_PREFIX):
        raise CollectionError(f"collection is outside the pilot namespace: {name}")
    if name in FORBIDDEN_COLLECTION_TARGETS:
        raise CollectionError("refusing to address a protected Parent 2.3 resource")
    return name


def audit_collection() -> str:
    return collection_for("audit_event")
