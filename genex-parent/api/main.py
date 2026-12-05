"""
api/main.py — Genex FastAPI application

Current endpoints:
  GET  /health                              — public health check
  POST /api/v1/session/start                — create session, run stages 1-3
  POST /api/v1/session/{id}/answer          — record answer, return next question
  POST /api/v1/session/{id}/plan            — run stages 5-11, return weekly plan
  POST /api/v1/session/{id}/feedback        — save activity feedback
  POST /api/v1/session/{id}/report          — generate care team report
  GET  /api/v1/session/{id}                 — reload saved session
  GET  /api/v1/_auth_check                  — auth smoke test (ADMIN_DEBUG=1 only)

Coming in later steps:
  POST /api/v1/session/{id}/weekly-refresh  — generate next-week plan

Do NOT touch genex_core/, app.py, tests/, requirements.txt, or Dockerfile.
"""

import os
import uuid
from datetime import datetime, timezone
from typing import Annotated, Any, Dict, List, Optional, Tuple

from fastapi import Depends, FastAPI, HTTPException
from fastapi.concurrency import run_in_threadpool
from fastapi.middleware.cors import CORSMiddleware

from api.adapters import (
    DOMAIN_LABELS,
    adapt_weekly_plan,
    apply_addon_provenance,
    apply_completion_state,
    apply_display_overlays,
    apply_integrated_provenance,
    build_balanced_current_week,
    build_plan_internal,
    normalize_diagnosis_for_brain,
    sanitize_concern,
)
from api.auth import AuthUser, require_auth, verify_beta_code
from api.focus_selector import FOCUS_LABELS, focus_view
from api.customization import (
    add_suggestions,
    build_card_from_bank,
    choose_add_day,
    empty_overlay,
    ensure_overlay,
    find_bank_activity_by_suggestion_id,
    find_overlay_internal,
    get_overlay,
    match_plan_day,
    overlay_summary,
    plan_day_labels,
    plan_has_activity,
    resolve_customization_target,
    resolve_plan_response,
    swap_suggestions,
    _add_unique,
)
from api.pipeline import (
    get_current_question,
    get_expected_question_id,
    reconstruct_addon_week1_schedule,
    rebalance_week1_across_domains,
    run_focus_intake_start,
    run_integrated_next_week,
    run_plan_pipeline,
    run_record_answer,
    run_refresh_pipeline,
    run_session_start,
    translate_feedback_to_activity_feedback,
)
from api.planning_period import (
    _local_date,
    activity_date_for_day,
    compute_next_week_period,
    compute_plan_period,
    next_week_available_from,
)
from api.report_generator import REPORT_TITLES, generate_report_body
from api.schemas import (
    AddActivityRequest,
    AddonActivityRequest,
    AddonAddActivityRequest,
    AddonSwapRequest,
    AnswerRequest,
    BaselineAnswerRequest,
    BaselineStartRequest,
    BaselineV2AnswerRequest,
    BaselineV2StartRequest,
    FeedbackRequest,
    PilotDeliveryConfirmRequest,
    PilotFeedbackRequest,
    InterviewCompleteResponse,
    MilestoneCheckinResponseRequest,
    NextQuestionResponse,
    ReportRequest,
    SessionStartRequest,
    SessionStartResponse,
    SwapRequest,
)
from api import functional_baseline_api as baseline_api
from api import baseline_projection_gate as projection_gate
from api import functional_baseline_v2_api as baseline_v2_api
from api import parent_baseline_projection_client as projection_client
from api import parent_baseline_projection_v2_client as projection_v2_client
from api import parent_session_handoff_client as handoff_client
from api.session_store import (
    SessionContentionError,
    SessionLoadError,
    SessionSaveError,
    find_latest_for_uid as store_find_latest_for_uid,
    load as store_load,
    mutate_session as store_mutate_session,
    new_session_doc,
    save as store_save,
)
from api import progress as progress_lib

# ── App ────────────────────────────────────────────────────────────────────

app = FastAPI(
    title="Genex API",
    version="v22",
    docs_url="/docs",
    redoc_url="/redoc",
)

_ADMIN_DEBUG = os.environ.get("ADMIN_DEBUG", "0").strip() == "1"

# Primary /plan in-flight guard (freeze-blocker fix): a synchronous generation runs
# ~80–126s. If a retry arrives while one is in flight, do NOT start a second
# run_plan_pipeline. A marker older than this threshold is treated as stale (crashed
# request) and regeneration is allowed. Chosen > Cloud Run's 600s request timeout so a
# still-running request is never mistaken for stale (mirrors the add-on /generate rule).
PLAN_GENERATION_STALE_SECONDS = 900  # 15 minutes

# ── CORS ───────────────────────────────────────────────────────────────────

_raw_origins = os.environ.get("ALLOWED_ORIGINS", "http://localhost:3000").strip()
_origins = [o.strip() for o in _raw_origins.split(",") if o.strip()]

app.add_middleware(
    CORSMiddleware,
    allow_origins=_origins,
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)


# ── Shared session helper ──────────────────────────────────────────────────

def _require_session(uid: str, session_id: str, force_remote: bool = False) -> Dict[str, Any]:
    """
    Load a session document and enforce ownership.
    Used by every endpoint that operates on an existing session.

    force_remote=True reads authoritative durable state (bypassing the per-instance
    memory cache) — used only by the primary /plan in-flight guard. Default False
    keeps existing behavior for all other endpoints.

    Raises:
      404 if the session does not exist in memory/GCS.
      403 if the session exists but belongs to a different uid.
      500 if GCS returns an error (SessionLoadError).
    """
    try:
        doc = store_load(uid, session_id, force_remote=force_remote)
    except SessionLoadError as exc:
        raise HTTPException(status_code=500, detail=f"Session storage error: {exc}")

    if doc is None:
        raise HTTPException(status_code=404, detail="session_not_found")

    if doc.get("owner_uid") != uid:
        raise HTTPException(status_code=403, detail="session_not_owned_by_user")

    return doc


# ── Public endpoints ───────────────────────────────────────────────────────

@app.get("/health", tags=["public"])
async def health():
    """Public health check. No auth required. Used by Cloud Run probes."""
    return {"ok": True, "service": "genex-api", "version": "v22"}


# ── App config (Beta 2.3 dev/prod release-pipeline test) ───────────────────────
# Static, read-only client config. No storage, session, plan, generation, feedback,
# genex_core, or auth/beta-code involvement. app_version is the promotion marker.
_APP_CONFIG: Dict[str, Any] = {
    "app_version": "beta-2.3-devprod-test",
    "progress_rewards_preview": {
        "enabled": True,
        "title": "Rewards are coming soon",
        "message": "Earn stars, badges, milestone wins, and celebration cups as you complete activities together.",
        "items": [
            {"icon": "⭐", "label": "Stars"},
            {"icon": "🏅", "label": "Badges"},
            {"icon": "🎯", "label": "Milestones"},
            {"icon": "🏆", "label": "Cups"},
        ],
    },
}


@app.get("/api/v1/app/config", tags=["app"])
async def app_config(auth: Annotated[AuthUser, Depends(require_auth)]):
    """Return static client app config (read-only). Auth-gated like the rest of the
    /api/v1 surface; identical for every user. No storage or session access."""
    return _APP_CONFIG


# ── Auth smoke-test stub — ADMIN_DEBUG=1 only ──────────────────────────────

if _ADMIN_DEBUG:
    @app.get("/api/v1/_auth_check", tags=["internal"])
    async def auth_check(auth: AuthUser = Depends(require_auth)):
        """
        Protected stub for verifying auth wiring. Only available when ADMIN_DEBUG=1.
        Expected test outcomes:
          No Authorization header        → 401
          Invalid / expired token        → 401
          Valid token, email not in list → 403
          Valid token, in list           → 200 {"ok": true, "uid": "...", "email": "..."}
        """
        return {"ok": True, "uid": auth.uid, "email": auth.email}


# ── Session endpoints ──────────────────────────────────────────────────────

@app.post(
    "/api/v1/session/start",
    response_model=SessionStartResponse,
    tags=["session"],
)
async def session_start(
    body: SessionStartRequest,
    auth: Annotated[AuthUser, Depends(require_auth)],
):
    """
    Create a new session and return the first interview question.

    Runs pipeline stages 1-3:
      1. init_state_from_profile() — profile init + concern routing
      2. choose_focus_domains()    — 1-2 domains selected from concern signal
      3. build_domain_questions()  — adaptive question bank built per domain

    Privacy rules:
      - child_name is sanitised out of parent_concern before any storage or OpenAI use.
      - The brain receives name="your child" — never the actual child name.
      - GCS session document contains no child name.

    Beta access:
      When REQUIRE_BETA_CODE is enabled, body.beta_access_code must match the
      configured BETA_ACCESS_CODE (case-insensitive, space-trimmed) or this
      returns 403. The code is never stored; the session records only a
      beta_authorized flag. Subsequent endpoints do not re-check the code —
      they rely on the Firebase token and session ownership.

    Saves session to GCS before returning. Raises 500 if the save fails.
    """
    # Beta gate — reject before doing any pipeline work.
    verify_beta_code(body.beta_access_code)

    diagnosis_for_brain = normalize_diagnosis_for_brain(body.diagnosis_or_condition)
    sanitized_concern_text = sanitize_concern(body.parent_concern, body.child_name)

    try:
        brain_state, interview = run_session_start(
            age_in_months=body.age_in_months,
            diagnosis_for_brain=diagnosis_for_brain,
            sanitized_concern=sanitized_concern_text,
            daily_time_minutes=body.daily_time_minutes,
        )
    except Exception as exc:
        raise HTTPException(status_code=500, detail=f"Pipeline error: {exc}")

    session_id = str(uuid.uuid4())
    doc = new_session_doc(
        session_id=session_id,
        owner_uid=auth.uid,
        age_in_months=body.age_in_months,
        daily_time_minutes=body.daily_time_minutes,
        diagnosis_or_condition=body.diagnosis_or_condition,
        brain_state=brain_state,
        interview=interview,
        timezone=body.timezone,
        beta_authorized=True,  # passed the beta gate above; code itself is never stored
    )
    # Beta 2.2: surface the primary-focus metadata at the top level for the frontend.
    doc["focus"] = brain_state.get("focus") or {}

    try:
        store_save(auth.uid, session_id, doc)
    except SessionSaveError as exc:
        raise HTTPException(status_code=500, detail=f"Failed to save session: {exc}")

    current_q = get_current_question(interview)
    if current_q is None:
        raise HTTPException(
            status_code=500,
            detail="No questions generated for this profile. Please try again.",
        )

    return SessionStartResponse(
        session_id=session_id,
        status="questions",
        domains=interview["domain_keys"],
        total_questions_estimate=interview["total_questions_estimate"],
        current_question=current_q,
    )


@app.post(
    "/api/v1/session/{session_id}/answer",
    tags=["session"],
)
async def session_answer(
    session_id: str,
    body: AnswerRequest,
    auth: Annotated[AuthUser, Depends(require_auth)],
):
    """
    Record one answer and return the next question or interview_complete.

    Rules:
      - Session must exist and belong to the authenticated user.
      - Answer must be one of: yes | sometimes | with_help | no | not_sure
      - No follow-up questions. record_answer() is called with 4 args only.
      - Band-based adaptive stopping mirrors app.py exactly:
          score >= 0.5 → band passes, continue to next band
          2 consecutive band failures → domain done, advance to next domain
      - Session is saved to GCS before returning.
      - If the interview is already complete, returns 409 (idempotency guard).
    """
    doc = _require_session(auth.uid, session_id)

    interview = doc["interview"]
    brain_state = doc["brain_state"]

    # Guard: interview already finished
    if interview.get("status") == "complete":
        raise HTTPException(
            status_code=409,
            detail="Interview is already complete. Call /plan to generate the weekly plan.",
        )

    # Validate that the incoming question_id matches what we expect next
    expected_qid = get_expected_question_id(interview)
    if expected_qid is None:
        raise HTTPException(
            status_code=409,
            detail="No pending question found. Interview may already be complete.",
        )
    if body.question_id != expected_qid:
        raise HTTPException(
            status_code=422,
            detail=(
                f"Unexpected question_id {body.question_id!r}. "
                f"Expected {expected_qid!r}. "
                "Answers must be submitted in order."
            ),
        )

    # Record the answer — updates brain_state["qna"] and advances interview state
    try:
        brain_state, interview, interview_complete = run_record_answer(
            brain_state=brain_state,
            interview=interview,
            question_id=body.question_id,
            norm_answer=body.answer,  # already validated by Pydantic Literal
        )
    except Exception as exc:
        raise HTTPException(status_code=500, detail=f"Answer recording error: {exc}")

    # Write back to the session document
    doc["brain_state"] = brain_state
    doc["interview"] = interview
    if interview_complete:
        doc["status"] = "interview_complete"

    # Save to GCS before responding
    try:
        store_save(auth.uid, session_id, doc)
    except SessionSaveError as exc:
        raise HTTPException(status_code=500, detail=f"Failed to save session: {exc}")

    # Return next question or completion
    if interview_complete:
        return InterviewCompleteResponse(
            status="interview_complete",
            ready_for_plan=True,
            questions_answered=interview["questions_answered_total"],
        )

    next_q = get_current_question(interview)
    if next_q is None:
        # Should not happen — run_record_answer would have set interview_complete
        raise HTTPException(status_code=500, detail="No next question available.")

    return NextQuestionResponse(
        status="next_question",
        current_question=next_q,
    )


@app.post(
    "/api/v1/session/{session_id}/plan",
    tags=["session"],
)
async def session_plan(
    session_id: str,
    auth: Annotated[AuthUser, Depends(require_auth)],
):
    """
    Run stages 5–11 and return the frontend-ready weekly plan.

    Stages called (exact mirror of app.py):
      5  finalize_domain_dev_age()          — scoring
      6  build_v22_plan_for_category()      — bridge planning
      7  generate_category_activity_bank()  — activity generation
      8  (safety filtering inside stage 7)
      9  determine_family_guidance_floor()  — support tier
      10 allocate_weekly_slots() + build_weekly_schedule()
      11 validate_and_repair_final_plan()   — final gate

    Planning period:
      The plan is anchored to Monday–Sunday in the parent's local timezone
      (stored as doc["timezone"] from session/start).
      If the parent starts mid-week, the response only includes days from
      today through Sunday — past days of the current week are omitted.
      If the scheduler has no activities for a given day (e.g. Saturday when
      only weekdays were generated), that day is silently excluded.

    Storage:
      plan_response and plan_internal are stored inside doc["plans"][plan_id]
      together with the plan_period. doc["current_plan_id"] points to the
      latest plan. This structure supports future weekly refresh without
      overwriting previous plan history.

    Privacy: child name is never in brain_state (passed as "your child" at
    session start) so no name will appear in the plan response or GCS doc.

    gate_report is stored in brain_state only when ADMIN_DEBUG=1.
    It is never included in the parent-facing response regardless of ADMIN_DEBUG.

    Raises:
      409 if the interview is not yet complete.
      409 if the plan has already been generated (idempotency guard).
      500 if plan generation or GCS save fails.
    """
    # Read authoritative durable state (not the per-instance cache) so the
    # idempotency + in-flight guard decisions are correct across Cloud Run instances.
    doc = _require_session(auth.uid, session_id, force_remote=True)

    # Guard: interview must be complete
    if doc.get("status") not in ("interview_complete", "plan_ready"):
        raise HTTPException(
            status_code=409,
            detail=(
                "Interview is not complete. "
                "Answer all questions before generating the plan."
            ),
        )

    # Idempotency: return cached plan if already generated for this session
    current_plan_id = doc.get("current_plan_id")
    if current_plan_id and current_plan_id in (doc.get("plans") or {}):
        return doc["plans"][current_plan_id]["plan_response"]

    # ── In-flight guard ────────────────────────────────────────────────────
    # If a generation is already running for this session and is not stale, do NOT
    # start a second run_plan_pipeline — return 409 so the frontend polls instead.
    started_at = doc.get("plan_generation_started_at")
    if started_at:
        started_dt = _parse_iso(started_at)
        is_stale = (
            started_dt is None
            or (datetime.now(timezone.utc) - started_dt).total_seconds()
            > PLAN_GENERATION_STALE_SECONDS
        )
        if not is_stale:
            raise HTTPException(
                status_code=409,
                detail={
                    "code": "plan_generating",
                    "message": "Your plan is being generated. Keep this screen open — it can take a couple of minutes.",
                    "started_at": started_at,
                    "poll": "GET /api/v1/session/current",
                },
            )
        # else: stale marker (crashed request) → fall through and regenerate.

    # Mark generation in-flight + persist FIRST, so concurrent retries see it and do
    # not duplicate work. Status stays "interview_complete"; the marker drives polling.
    doc["plan_generation_started_at"] = datetime.now(timezone.utc).isoformat()
    try:
        store_save(auth.uid, session_id, doc)
    except SessionSaveError as exc:
        raise HTTPException(status_code=500, detail=f"Failed to save session: {exc}")

    brain_state = doc["brain_state"]

    # Compute planning period in the parent's local timezone
    timezone_str: str = doc.get("timezone") or "UTC"
    plan_period = compute_plan_period(timezone_str)

    # Run pipeline stages 5–11 in a worker thread so the ~80–126s blocking generation
    # does NOT block the event loop — concurrent /session/current polls and /plan
    # retries on this instance are served immediately during generation.
    try:
        brain_state, gate_report = await run_in_threadpool(
            run_plan_pipeline,
            brain_state=brain_state,
            admin_debug=_ADMIN_DEBUG,
        )
    except Exception as exc:
        # Clear the in-flight marker so the parent can retry.
        doc.pop("plan_generation_started_at", None)
        try:
            store_save(auth.uid, session_id, doc)
        except SessionSaveError:
            pass
        raise HTTPException(
            status_code=500,
            detail=f"Plan generation failed: {exc}",
        )

    weekly_schedule = brain_state.get("weekly_schedule", {})

    # Adapt to frontend JSON (parent-facing, filtered to planning period, no internals)
    plan_response = adapt_weekly_plan(
        session_id=session_id,
        age_in_months=doc["age_in_months"],
        daily_time_minutes=doc["daily_time_minutes"],
        weekly_schedule=weekly_schedule,
        plan_period=plan_period,
    )

    # Capture rich internal metadata for GCS (never returned to frontend)
    plan_internal = build_plan_internal(
        session_id=session_id,
        brain_state=brain_state,
        weekly_schedule=weekly_schedule,
        plan_period=plan_period,
        daily_time_minutes=doc["daily_time_minutes"],
    )

    # Attach gate_report to brain_state when ADMIN_DEBUG=1 (never in response)
    if _ADMIN_DEBUG and gate_report:
        brain_state["_gate_report"] = gate_report

    # Store plan in history keyed by plan_id; update current pointer
    plan_id = plan_period["plan_id"]
    doc["brain_state"] = brain_state
    doc["status"] = "plan_ready"
    doc["plan_generated"] = True          # kept for backwards-compat checks
    doc["current_plan_id"] = plan_id
    doc.pop("plan_generation_started_at", None)   # clear the in-flight marker
    doc.setdefault("plans", {})[plan_id] = {
        "plan_period": plan_period,
        "plan_response": plan_response,
        "plan_internal": plan_internal,
    }

    # Save to GCS before responding
    try:
        store_save(auth.uid, session_id, doc)
    except SessionSaveError as exc:
        raise HTTPException(
            status_code=500,
            detail=f"Plan generated but failed to save: {exc}",
        )

    return plan_response


# ── Weekly refresh endpoint (Step 5B) — Week-2 repeat-adapt ─────────────────

@app.post(
    "/api/v1/session/{session_id}/plan/next-week",
    tags=["session"],
)
async def session_plan_next_week(
    session_id: str,
    auth: Annotated[AuthUser, Depends(require_auth)],
):
    """
    Create the next week's plan (Week 2) from the current Week-1 plan using the
    brain's repeat-adapt engine. Parent-triggered; no background job.

    Behavior:
      - Same Firebase auth + session ownership as other session routes.
      - Requires a current plan to advance from (else 409).
      - Builds Week 2 via cycle_week=2 repeat-adapt — reuses Week-1 activities with
        harder/easier/repeat cues from feedback. No new OpenAI calls.
      - Stores the new plan under a NEW plan_id in doc["plans"]; Week 1 is left
        untouched. current_plan_id is updated only after the new plan is saved.
      - Idempotent: if the current plan is already a Week-2 refresh, or a Week-2
        was already built from the current base plan, the existing plan is
        returned instead of creating a duplicate.

    Returns the same response shape as POST /plan (Lovable reuses the renderer).
    plan_period additionally carries cycle_week=2, plan_type="next_week",
    base_plan_id.
    """
    doc = _require_session(auth.uid, session_id)

    plans: Dict[str, Any] = doc.get("plans") or {}
    base_plan_id = doc.get("current_plan_id")
    if not base_plan_id or base_plan_id not in plans:
        raise HTTPException(
            status_code=409,
            detail="No current plan to advance from. Generate the first plan first.",
        )

    base_entry = plans[base_plan_id]
    base_period = base_entry.get("plan_period") or {}

    # ── Idempotency / duplicate-prevention guards ──────────────────────────
    # 1. If the current plan is already a Week-2 refresh, return it unchanged
    #    (Beta 2.0 MVP advances at most one week — no Week 3).
    if int(base_period.get("cycle_week", 1) or 1) >= 2:
        return base_entry["plan_response"]
    # 2. If a Week-2 plan was already built from this base, return that one.
    for entry in plans.values():
        if (entry.get("plan_period") or {}).get("base_plan_id") == base_plan_id:
            return entry["plan_response"]

    # ── Eligibility guard: Week 2 only becomes available after Week 1 ends ──
    # Available from the Monday after the base plan's plan_end_date (Week 1's
    # Sunday). Before that, do not create Week 2 — return a clear 409 (consistent
    # with the API's other "not in the right state" responses) and no plan.
    available_from = next_week_available_from(base_period)
    today_local = _local_date(
        doc.get("timezone") or "UTC", datetime.now(timezone.utc)
    ).isoformat()
    if today_local < available_from:  # ISO date strings compare chronologically
        raise HTTPException(
            status_code=409,
            detail={
                "code": "next_week_not_ready",
                "message": "Week 2 will be available after your current week ends.",
                "available_from": available_from,
                "current_plan_end_date": base_period.get("plan_end_date", ""),
            },
        )

    # ── Require a complete stored Week-1 brain_state ───────────────────────
    brain_state = doc.get("brain_state") or {}
    if not (brain_state.get("weekly_schedule") or {}).get("days"):
        raise HTTPException(
            status_code=409,
            detail="Stored plan state is incomplete; cannot build the next week.",
        )

    # ── Beta 2.2 Slice 2e-2: active focus areas = primary + ready add-ons ─────
    primary_focus_key = (doc.get("focus") or {}).get("primary_focus_key", "") or (
        (brain_state.get("selected_domain_keys") or [""])[0]
    )
    ready_addons = [
        (fk, e) for fk, e in (doc.get("added_focus") or {}).items()
        if (e or {}).get("status") == "ready"
    ]

    # Default markers for the primary-only path (no integration).
    active_focus_areas: List[str] = [primary_focus_key] if primary_focus_key else []
    skipped_focus_areas: List[str] = []

    try:
        if not ready_addons:
            # ── Primary-only: unchanged Beta 2.1 behaviour (byte-identical) ──
            activity_feedback = translate_feedback_to_activity_feedback(
                doc.get("feedback") or [],
                base_entry.get("plan_response") or {},
                base_plan_id,
            )
            refresh_state = run_refresh_pipeline(brain_state, activity_feedback)
            integrated = False
        else:
            # ── Integrated: one weekly plan across all active focus areas ────
            addon_schedules: List[Dict[str, Any]] = []
            addon_brain_states: List[Dict[str, Any]] = []
            extra_plans: List[Dict[str, Any]] = []
            included_focus: List[str] = []
            for fk, e in ready_addons:
                addon_bs = e.get("brain_state") or {}
                sched = reconstruct_addon_week1_schedule(addon_bs, fk)
                if sched is None or not (sched.get("days") or {}):
                    skipped_focus_areas.append(fk)  # old add-on w/o retained bank → skip
                    continue
                addon_schedules.append(sched)
                addon_brain_states.append(addon_bs)  # for the bank union (2e-3)
                included_focus.append(fk)
                extra_plans.append({
                    "plan_id": e.get("module_id"),
                    "plan_response": resolve_plan_response(
                        e.get("plan_response") or {}, e.get("customizations")
                    ),
                })
            active_focus_areas = ([primary_focus_key] if primary_focus_key else []) + included_focus

            # 2e-2b: budget-balanced fill (not concatenation) — keep the primary's
            # baseline daily slot count, distribute slots across all active focuses.
            merged_week1 = rebalance_week1_across_domains(
                brain_state.get("weekly_schedule") or {}, addon_schedules, active_focus_areas
            )
            activity_feedback = translate_feedback_to_activity_feedback(
                doc.get("feedback") or [],
                base_entry.get("plan_response") or {},
                base_plan_id,
                extra_plans=extra_plans,
            )
            # 2e-3: union add-on banks so swap/add work on add-on-domain cards.
            refresh_state = run_integrated_next_week(
                brain_state, merged_week1, activity_feedback, active_focus_areas,
                addon_brain_states=addon_brain_states,
            )
            integrated = True
    except Exception as exc:
        raise HTTPException(
            status_code=500,
            detail=f"Next-week plan generation failed: {exc}",
        )

    weekly_schedule = refresh_state.get("weekly_schedule", {})

    # New plan period anchored to the Monday after Week 1 ends (full Mon–Sun week,
    # is_partial_week=False) with additive markers (cycle_week=2, plan_type,
    # base_plan_id, available_from).
    plan_period = compute_next_week_period(base_period, doc.get("timezone") or "UTC")
    if integrated:
        # Additive metadata so Lovable can see the integration (does not change shape).
        plan_period["active_focus_areas"] = active_focus_areas
        plan_period["skipped_focus_areas"] = skipped_focus_areas
        plan_period["is_integrated"] = True

    plan_response = adapt_weekly_plan(
        session_id=session_id,
        age_in_months=doc["age_in_months"],
        daily_time_minutes=doc["daily_time_minutes"],
        weekly_schedule=weekly_schedule,
        plan_period=plan_period,
    )
    if integrated:
        # Per-activity focus/domain provenance on the integrated plan (additive).
        apply_integrated_provenance(plan_response, primary_focus_key)
    plan_internal = build_plan_internal(
        session_id=session_id,
        brain_state=refresh_state,
        weekly_schedule=weekly_schedule,
        plan_period=plan_period,
        daily_time_minutes=doc["daily_time_minutes"],
    )

    # Persist only after the new plan is fully built. Week 1 stays as-is in history.
    new_plan_id = plan_period["plan_id"]
    doc["brain_state"] = refresh_state
    doc["current_plan_id"] = new_plan_id
    doc.setdefault("plans", {})[new_plan_id] = {
        "plan_period": plan_period,
        "plan_response": plan_response,
        "plan_internal": plan_internal,
    }

    try:
        store_save(auth.uid, session_id, doc)
    except SessionSaveError as exc:
        raise HTTPException(
            status_code=500,
            detail=f"Next-week plan built but failed to save: {exc}",
        )

    return plan_response


# ── Plan acceptance endpoint (Beta 2.1 Step 2B) ─────────────────────────────

@app.post(
    "/api/v1/session/{session_id}/plan/{plan_id}/accept",
    tags=["session"],
)
async def session_plan_accept(
    session_id: str,
    plan_id: str,
    auth: Annotated[AuthUser, Depends(require_auth)],
):
    """
    Mark the current weekly plan as accepted by the parent.

    Acceptance is per session_id + plan_id, stored OUTSIDE the generated plan
    (doc["plans"][plan_id]["accepted_at"] / ["accepted_by_uid"]). The
    plan_response and plan_internal are never mutated. Each week has its own
    plan_id, so accepting Week 1 does not accept Week 2.

    Rules:
      - Same Firebase auth + session ownership as other session routes.
      - 404 if plan_id is not in this session's plans.
      - 409 (only_current_plan_can_be_accepted) if plan_id is not the current plan.
      - Idempotent: re-accepting returns the same accepted_at (never overwritten).
    """
    doc = _require_session(auth.uid, session_id)

    plans: Dict[str, Any] = doc.get("plans") or {}
    if plan_id not in plans:
        raise HTTPException(status_code=404, detail="plan_not_found")

    # Only the current plan can be accepted; previous weeks are read-only.
    if plan_id != doc.get("current_plan_id"):
        raise HTTPException(
            status_code=409,
            detail={
                "code": "only_current_plan_can_be_accepted",
                "message": "Only the current weekly plan can be accepted.",
            },
        )

    plan_entry = plans[plan_id]
    existing = plan_entry.get("accepted_at")

    if existing:
        # Idempotent: already accepted — do not overwrite or re-save.
        return {
            "session_id": session_id,
            "plan_id": plan_id,
            "accepted": True,
            "accepted_at": existing,
        }

    accepted_at = datetime.now(timezone.utc).isoformat()
    plan_entry["accepted_at"] = accepted_at
    plan_entry["accepted_by_uid"] = auth.uid

    try:
        store_save(auth.uid, session_id, doc)
    except SessionSaveError as exc:
        raise HTTPException(status_code=500, detail=f"Failed to save acceptance: {exc}")

    return {
        "session_id": session_id,
        "plan_id": plan_id,
        "accepted": True,
        "accepted_at": accepted_at,
    }


# ── Current-week customization endpoints (Beta 2.1 Step 2C) ─────────────────

def _require_current_plan(doc: Dict[str, Any], plan_id: str) -> Dict[str, Any]:
    """Guard: plan must exist (404) and be the current plan (409). Returns the entry."""
    plans: Dict[str, Any] = doc.get("plans") or {}
    if plan_id not in plans:
        raise HTTPException(status_code=404, detail="plan_not_found")
    if plan_id != doc.get("current_plan_id"):
        raise HTTPException(
            status_code=409,
            detail={
                "code": "only_current_plan_can_be_customized",
                "message": "Only the current weekly plan can be customized.",
            },
        )
    return plans[plan_id]


def _require_customizable_activity(
    doc: Dict[str, Any], plan_id: str, activity_id: str
) -> str:
    """Current-plan guard + map the visible activity_id to its canonical overlay
    key. Any activity visible in the resolved plan (original, added, or a swapped
    replacement) is actionable. Returns the canonical key; 404 if not actionable.
    """
    _require_current_plan(doc, plan_id)
    target = resolve_customization_target(doc, plan_id, activity_id)
    if target is None:
        raise HTTPException(status_code=404, detail="activity_not_found")
    return target


@app.post(
    "/api/v1/session/{session_id}/plan/{plan_id}/activity/{activity_id}/remove",
    tags=["session"],
)
async def session_activity_remove(
    session_id: str,
    plan_id: str,
    activity_id: str,
    auth: Annotated[AuthUser, Depends(require_auth)],
):
    """
    Hide an activity from the current week. Overlay-only and LLM-free.

    Adds activity_id to the overlay's removed_activity_ids. Never mutates the
    stored plan_response/plan_internal or the activity bank; existing feedback is
    untouched. Idempotent (no duplicate ids). Only the current plan is editable.
    """
    doc = _require_session(auth.uid, session_id)
    target = _require_customizable_activity(doc, plan_id, activity_id)

    overlay = ensure_overlay(doc, plan_id)
    changed = _add_unique(overlay.setdefault("removed_activity_ids", []), target)

    if changed:
        try:
            store_save(auth.uid, session_id, doc)
        except SessionSaveError as exc:
            raise HTTPException(status_code=500, detail=f"Failed to save customization: {exc}")

    return {
        "session_id": session_id,
        "plan_id": plan_id,
        "activity_id": activity_id,
        "removed": True,
        "saved_for_later": target in (overlay.get("saved_for_later_activity_ids") or []),
    }


@app.post(
    "/api/v1/session/{session_id}/plan/{plan_id}/activity/{activity_id}/save-for-later",
    tags=["session"],
)
async def session_activity_save_for_later(
    session_id: str,
    plan_id: str,
    activity_id: str,
    auth: Annotated[AuthUser, Depends(require_auth)],
):
    """
    Save an activity for later ("I like this, but not this week").

    Adds activity_id to saved_for_later_activity_ids AND hides it from the current
    week via removed_activity_ids. Overlay-only, LLM-free, idempotent (no duplicate
    ids in either list). Never mutates the generated plan or the activity bank.
    Only the current plan is editable.
    """
    doc = _require_session(auth.uid, session_id)
    target = _require_customizable_activity(doc, plan_id, activity_id)

    overlay = ensure_overlay(doc, plan_id)
    a1 = _add_unique(overlay.setdefault("saved_for_later_activity_ids", []), target)
    a2 = _add_unique(overlay.setdefault("removed_activity_ids", []), target)

    if a1 or a2:
        try:
            store_save(auth.uid, session_id, doc)
        except SessionSaveError as exc:
            raise HTTPException(status_code=500, detail=f"Failed to save customization: {exc}")

    return {
        "session_id": session_id,
        "plan_id": plan_id,
        "activity_id": activity_id,
        "removed": True,
        "saved_for_later": True,
    }


# ── Swap activity (Beta 2.1 Step 2D) — bank alternatives, LLM-free ──────────

@app.get(
    "/api/v1/session/{session_id}/plan/{plan_id}/activity/{activity_id}/swap-suggestions",
    tags=["session"],
)
async def session_activity_swap_suggestions(
    session_id: str,
    plan_id: str,
    activity_id: str,
    auth: Annotated[AuthUser, Depends(require_auth)],
):
    """Return 1–3 safe replacement suggestions for an activity, from the existing
    activity bank (no OpenAI). Current plan only."""
    doc = _require_session(auth.uid, session_id)
    _require_customizable_activity(doc, plan_id, activity_id)
    return {
        "session_id": session_id,
        "plan_id": plan_id,
        "activity_id": activity_id,
        "suggestions": swap_suggestions(doc, plan_id, activity_id),
    }


@app.post(
    "/api/v1/session/{session_id}/plan/{plan_id}/activity/{activity_id}/swap",
    tags=["session"],
)
async def session_activity_swap(
    session_id: str,
    plan_id: str,
    activity_id: str,
    body: SwapRequest,
    auth: Annotated[AuthUser, Depends(require_auth)],
):
    """Replace an activity with a chosen bank suggestion (overlay-only, LLM-free).

    Stores an activity_overrides entry with the replacement card (new stable id)
    and its replacement_internal. Idempotent for the same suggestion; a different
    suggestion replaces the prior override for that activity.
    """
    doc = _require_session(auth.uid, session_id)
    target = _require_customizable_activity(doc, plan_id, activity_id)

    match = find_bank_activity_by_suggestion_id(doc.get("brain_state") or {}, body.suggestion_id)
    if match is None:
        raise HTTPException(status_code=404, detail="suggestion_not_found")
    domain, bank_activity = match

    card, internal = build_card_from_bank(
        session_id, plan_id, key=target, domain=domain,
        bank_activity=bank_activity, source_bank_type="swap",
    )

    overlay = ensure_overlay(doc, plan_id)
    overrides = overlay.setdefault("activity_overrides", {})
    prev = overrides.get(target) or {}
    prev_repl_id = (prev.get("replacement_activity") or {}).get("id")

    if prev_repl_id != card["id"]:
        overrides[target] = {
            "mode": "swapped",
            "replacement_activity": card,
            "replacement_internal": internal,
            "created_at": datetime.now(timezone.utc).isoformat(),
            "reason": "parent_request",
        }
        try:
            store_save(auth.uid, session_id, doc)
        except SessionSaveError as exc:
            raise HTTPException(status_code=500, detail=f"Failed to save swap: {exc}")
        replacement_id = card["id"]
    else:
        replacement_id = prev_repl_id  # idempotent — same suggestion already applied

    return {
        "session_id": session_id,
        "plan_id": plan_id,
        "activity_id": activity_id,
        "swapped": True,
        "replacement_activity_id": replacement_id,
        "plan_customization_summary": overlay_summary(overlay, plan_id),
    }


# ── Add recommended activity (Beta 2.1 Step 2D) — bank add-ons, LLM-free ────

@app.get(
    "/api/v1/session/{session_id}/plan/{plan_id}/activity-suggestions",
    tags=["session"],
)
async def session_activity_add_suggestions(
    session_id: str,
    plan_id: str,
    auth: Annotated[AuthUser, Depends(require_auth)],
    domain: Optional[str] = None,
):
    """Return 1–5 add-on suggestions from the existing bank (optionally filtered by
    domain), excluding activities already in the resolved plan. Current plan only."""
    doc = _require_session(auth.uid, session_id)
    _require_current_plan(doc, plan_id)
    return {
        "session_id": session_id,
        "plan_id": plan_id,
        "domain": domain,
        "suggestions": add_suggestions(doc, plan_id, domain_filter=domain),
    }


@app.post(
    "/api/v1/session/{session_id}/plan/{plan_id}/activities/add",
    tags=["session"],
)
async def session_activity_add(
    session_id: str,
    plan_id: str,
    body: AddActivityRequest,
    auth: Annotated[AuthUser, Depends(require_auth)],
):
    """Add a recommended bank activity to a day of the current week (overlay-only,
    LLM-free). Day-specific and day-stable:

      - The canonical day is resolved FIRST (validate an explicit day → 400
        invalid_day on no match; auto-pick only when omitted/blank).
      - The added card id is deterministic on session+plan+suggestion+canonical_day,
        so the SAME suggestion on DIFFERENT days are distinct entries (no cross-day
        collision), and the SAME suggestion on the SAME day is idempotent.
      - Adding a new activity never relocates existing added activities; each renders
        on its own stored day.
    """
    doc = _require_session(auth.uid, session_id)
    _require_current_plan(doc, plan_id)

    match = find_bank_activity_by_suggestion_id(doc.get("brain_state") or {}, body.suggestion_id)
    if match is None:
        raise HTTPException(status_code=404, detail="suggestion_not_found")
    domain, bank_activity = match

    # ── Resolve the canonical day FIRST (before building the id) ──────────────
    requested = (body.day or "").strip()
    if requested:
        day = match_plan_day(requested, plan_day_labels(doc, plan_id))
        if day is None:
            raise HTTPException(
                status_code=400,
                detail={
                    "code": "invalid_day",
                    "message": "The selected day is not part of the current plan.",
                    "valid_days": plan_day_labels(doc, plan_id),
                },
            )
    else:
        day = choose_add_day(doc, plan_id)

    # ── Day-specific deterministic id → no cross-day collisions ───────────────
    card, internal = build_card_from_bank(
        session_id, plan_id, key=f"add:{body.suggestion_id}:{day}", domain=domain,
        bank_activity=bank_activity, source_bank_type="parent_added",
    )

    overlay = ensure_overlay(doc, plan_id)
    added = overlay.setdefault("added_activities", [])
    existing = next((it for it in added if (it.get("activity") or {}).get("id") == card["id"]), None)

    if existing is None:
        added.append({
            "activity": card,
            "internal": internal,
            "day": day,
            "created_at": datetime.now(timezone.utc).isoformat(),
        })
        try:
            store_save(auth.uid, session_id, doc)
        except SessionSaveError as exc:
            raise HTTPException(status_code=500, detail=f"Failed to save added activity: {exc}")
    # else: same suggestion + same day already added → idempotent, no change.

    return {
        "session_id": session_id,
        "plan_id": plan_id,
        "added": True,
        "activity_id": card["id"],
        "day": day,
        "plan_customization_summary": overlay_summary(overlay, plan_id),
    }


# ── Feedback helpers ───────────────────────────────────────────────────────

def _find_activity_internal(
    doc: Dict[str, Any],
    plan_id: str,
    activity_id: str,
    day: str,
) -> Optional[Dict[str, Any]]:
    """
    Look up a plan_internal activity record by (plan_id, activity_id, day).

    activity_id must be the UUID `id` from the plan_response card, which is
    stored as `frontend_id` in plan_internal. The day parameter is used to
    break ties when multiple slots share the same source activity_id.

    Returns the matching dict or None if not found.
    """
    plan_entry = (doc.get("plans") or {}).get(plan_id, {})
    plan_internal = plan_entry.get("plan_internal") or {}
    for day_entry in plan_internal.get("week", []):
        if day_entry.get("day") != day:
            continue
        for act in day_entry.get("activities", []):
            if act.get("frontend_id") == activity_id:
                return act
    return None


_INTERNAL_METADATA_FIELDS = (
    "domain", "subdomain", "milestone_age_months", "milestone_text",
    "bridge_step_index", "bridge_step_text", "activity_family", "theme",
    "difficulty_level", "source_bank_type", "weekend_mode", "support_tier",
)


def _resolve_activity_snapshot(
    doc: Dict[str, Any], body: "FeedbackRequest", source: str, module_id_val: Optional[str],
    internal_act: Optional[Dict[str, Any]],
) -> Dict[str, Any]:
    """Best-effort snapshot of the completed activity card (title/instructions/domain/…)
    so history stays readable after plans change. Missing fields stay empty (never
    fabricated). Resolves against the current resolved plan / add-on module."""
    card: Dict[str, Any] = {}
    if source == "addon":
        entry = next((e for e in (doc.get("added_focus") or {}).values()
                      if e.get("module_id") == module_id_val), None) or {}
        resolved = resolve_plan_response(entry.get("plan_response") or {}, entry.get("customizations"))
    else:
        entry = (doc.get("plans") or {}).get(body.plan_id, {})
        resolved = resolve_plan_response(entry.get("plan_response") or {}, get_overlay(doc, body.plan_id))
    for d in resolved.get("week", []):
        for a in d.get("activities", []):
            if a.get("id") == body.activity_id:
                card = a
                break
        if card:
            break
    internal = internal_act or {}
    domain = (card.get("domain") or internal.get("domain") or "")
    return {
        "title": card.get("title", ""),
        "instructions": card.get("instructions", ""),
        "domain": domain,
        "domain_label": card.get("domain_label") or DOMAIN_LABELS.get(domain, ""),
        "focus_key": card.get("focus_key") or domain,
        "focus_label": card.get("focus_label") or FOCUS_LABELS.get(domain, ""),
        "difficulty_level": internal.get("difficulty_level", ""),
        "age_band": internal.get("milestone_age_months"),
        "materials": card.get("materials", ""),
        "duration": card.get("duration_label", ""),
        "source_bank_type": internal.get("source_bank_type", ""),
    }


def _activity_provenance(
    doc: Dict[str, Any], body: "FeedbackRequest", source: str, module_id_val: Optional[str],
    orig_key: Optional[str], internal_act: Optional[Dict[str, Any]],
) -> Dict[str, Any]:
    """Classify original|swapped|parent_added + generated|manual + template/source ids."""
    if source == "addon":
        entry = next((e for e in (doc.get("added_focus") or {}).values()
                      if e.get("module_id") == module_id_val), None) or {}
        overlay = entry.get("customizations") or {}
    else:
        overlay = get_overlay(doc, body.plan_id) or {}
    added_ids = {(it.get("activity") or {}).get("id") for it in (overlay.get("added_activities") or [])}
    swap_repl_ids = {(o or {}).get("replacement_activity", {}).get("id")
                     for o in (overlay.get("activity_overrides") or {}).values()}
    if body.activity_id in added_ids:
        provenance = "parent_added"
    elif body.activity_id in swap_repl_ids:
        provenance = "swapped"
    else:
        provenance = "original"
    return {
        "provenance": provenance,
        "source_activity_id": orig_key if provenance == "swapped" else None,
        "generated_or_manual": "manual" if provenance in ("swapped", "parent_added") else "generated",
        "activity_template_id": (internal_act or {}).get("activity_id"),  # v22_… bank id when present
    }


# ── Feedback endpoint ──────────────────────────────────────────────────────

@app.post(
    "/api/v1/session/{session_id}/feedback",
    tags=["session"],
)
async def session_feedback(
    session_id: str,
    body: FeedbackRequest,
    auth: Annotated[AuthUser, Depends(require_auth)],
):
    """
    Record one activity feedback entry and save it to the GCS session document.

    The feedback record is enriched with internal activity metadata from
    plan_internal when the activity_id (UUID from plan_response) is found.
    If no match is found, feedback is still saved with metadata_found=False.

    activities_done_today counts all feedback entries for the same activity_date
    where completion="did_it", including the record just saved.

    Raises:
      409 if no plan has been generated yet (no plan to give feedback on).
    """
    doc = _require_session(auth.uid, session_id)

    if not doc.get("current_plan_id"):
        raise HTTPException(
            status_code=409,
            detail="No plan has been generated for this session. Call /plan first.",
        )

    # Resolve internal metadata for enrichment + provenance. Beta 2.2 Slice 2e-1:
    # body.plan_id may be a PRIMARY plan_id (doc["plans"]) or a ready ADD-ON module_id
    # (doc["added_focus"][*].module_id). Detect which, then resolve from the right
    # source. Original cards resolve via plan_internal; swapped/added cards via the
    # overlay's internal block — for primary AND add-on alike.
    addon_entry = next(
        (e for e in (doc.get("added_focus") or {}).values()
         if e.get("module_id") == body.plan_id),
        None,
    )

    if addon_entry is not None:
        source = "addon"
        addon_doc, _module_id = _addon_overlay_doc(addon_entry)
        internal_act = _find_activity_internal(addon_doc, _module_id, body.activity_id, body.day)
        if internal_act is None:
            internal_act = find_overlay_internal(get_overlay(addon_doc, _module_id), body.activity_id)
        plan_period = addon_entry.get("plan_period") or {}
        module_id_val: Optional[str] = addon_entry.get("module_id")
        focus_key_fallback = addon_entry.get("focus_key", "")
        focus_label_fallback = addon_entry.get("focus_label", "")
        orig_key = resolve_customization_target(addon_doc, _module_id, body.activity_id)
    else:
        source = "primary"
        internal_act = _find_activity_internal(doc, body.plan_id, body.activity_id, body.day)
        if internal_act is None:
            internal_act = find_overlay_internal(get_overlay(doc, body.plan_id), body.activity_id)
        plan_period = ((doc.get("plans") or {}).get(body.plan_id) or {}).get("plan_period") or {}
        module_id_val = None
        focus_key_fallback = ""
        focus_label_fallback = ""
        orig_key = (
            resolve_customization_target(doc, body.plan_id, body.activity_id)
            if body.plan_id in (doc.get("plans") or {}) else None
        )

    metadata_found = internal_act is not None

    now_dt = datetime.now(timezone.utc)
    now_iso = now_dt.isoformat()

    # Beta 2.3 Phase 1: timezone-safe local dates + idempotency keys (computed once;
    # static given the request + plan, which concurrent feedback writes never change).
    tz, tz_source = progress_lib.validate_timezone(doc.get("timezone"))
    local_date = progress_lib.local_date_for(now_dt, tz)   # local submission == local completion date
    date_confidence = "high" if tz_source == "session" else "low"
    fb_key = progress_lib.feedback_req_key(
        session_id, body.activity_id, local_date, body.completion, body.enjoyment,
        body.difficulty, body.discuss_with_care_team, body.care_team_member,
        body.care_team_tags, body.note,
    )
    att_key = progress_lib.attempt_idem_key(session_id, body.activity_id, local_date)
    comp_key = progress_lib.completion_idem_key(session_id, body.activity_id, local_date)
    snapshot = _resolve_activity_snapshot(doc, body, source, module_id_val, internal_act)
    prov = _activity_provenance(doc, body, source, module_id_val, orig_key, internal_act)
    milestone = progress_lib.derive_milestone(internal_act, snapshot.get("domain", ""))

    # Base feedback record fields (backward-compatible superset). ids are minted inside
    # the mutator so a lost compare-and-swap re-mints on the fresh doc.
    base_record: Dict[str, Any] = {
        "feedback_schema_version": 1,
        "created_at":            now_iso,
        "completed_at_utc":      now_iso,
        "completion_tz":         tz,
        "tz_source":             tz_source,
        "local_submission_date": local_date,
        "feedback_req_key":      fb_key,
        "owner_uid":             auth.uid,
        "plan_id":               body.plan_id,
        "activity_id":           body.activity_id,
        "day":                   body.day,
        "activity_date":         body.activity_date,
        "enjoyment":             body.enjoyment,
        "difficulty":            body.difficulty,
        "completion":            body.completion,
        "discuss_with_care_team": body.discuss_with_care_team,
        "care_team_member":      body.care_team_member,   # legacy single-select (kept)
        "care_team_tags":        body.care_team_tags,      # Beta 2.0 provider tags
        "note":                  body.note,
        "metadata_found":        metadata_found,
        # P0-A2: this record's shape, declared rather than inferred. It is what
        # stops a standalone record and a Pilot-linked one from ever being
        # considered revisions of each other — see `find_prior_feedback`.
        "feedback_mode":         progress_lib.FEEDBACK_MODE_STANDALONE,
    }
    if metadata_found and internal_act:
        for field in _INTERNAL_METADATA_FIELDS:
            base_record[field] = internal_act.get(field)
    # Beta 2.2 provenance fields (unchanged)
    _domain = base_record.get("domain") or ""
    base_record["source"] = source
    base_record["focus_key"] = _domain or focus_key_fallback
    base_record["focus_label"] = FOCUS_LABELS.get(_domain, "") or focus_label_fallback
    base_record["domain_label"] = DOMAIN_LABELS.get(_domain, "") if _domain else ""
    base_record["module_id"] = module_id_val
    base_record["original_activity_id"] = orig_key if (orig_key and orig_key != body.activity_id) else None
    base_record["plan_period_id"] = plan_period.get("plan_id", "")
    base_record["cycle_week"] = int(plan_period.get("cycle_week", 1) or 1)

    def _mutator(d: Dict[str, Any]):
        feedback = d.setdefault("feedback", [])
        fb_index = d.setdefault("feedback_index", {})
        attempts = d.setdefault("attempts", [])
        attempt_index = d.setdefault("attempt_index", {})
        completions = d.setdefault("completions", [])
        comp_index = d.setdefault("completion_index", {})
        events = d.setdefault("events", [])

        def _done_today():
            return sum(1 for f in feedback
                       if f.get("activity_date") == body.activity_date and f.get("completion") == "did_it")

        # Exact-retry dedupe (incl. non-did_it): identical fingerprint → replay, no writes.
        if fb_key in fb_index:
            replayed_id = fb_index[fb_key]
            prior_record = next(
                (f for f in feedback if f.get("feedback_id") == replayed_id),
                None) or {}
            return False, {
                "ok": True, "feedback_id": replayed_id,
                "completion_id": comp_index.get(comp_key), "attempt_id": attempt_index.get(att_key),
                "star_awarded": False, "idempotent_replay": True,
                "activities_done_today": _done_today(), "metadata_found": metadata_found,
                "flagged_for_care_team": body.discuss_with_care_team,
                # P0-A2: `supersedes_feedback_id` was always STORED and simply
                # never returned. Additive, and the same on a replay as on the
                # original — a client that lost the first response recovers the
                # lineage by retrying.
                "supersedes_feedback_id": prior_record.get(
                    "supersedes_feedback_id"),
            }

        # Revision detection: a prior feedback for the SAME activity + local date but a
        # different fingerprint → append-only revision (earlier record is preserved).
        #
        # P0-A2: the rule is unchanged, but it now lives in ONE place that both
        # request shapes call, so "the same practice" cannot come to mean two
        # different things. The mode argument is what keeps a Pilot-linked
        # record from being superseded by a standalone one.
        prior = progress_lib.find_prior_feedback(
            feedback, mode=progress_lib.FEEDBACK_MODE_STANDALONE,
            activity_id=body.activity_id, local_date=local_date,
            activity_date=body.activity_date)
        is_revision = prior is not None

        feedback_id = progress_lib.new_id("fb")
        record = dict(base_record)
        record["feedback_id"] = feedback_id
        record["supersedes_feedback_id"] = prior.get("feedback_id") if is_revision else None
        feedback.append(record)
        fb_index[fb_key] = feedback_id

        events.append(progress_lib.build_event(
            session_id=session_id, owner_uid=auth.uid,
            event_type=("feedback_updated" if is_revision else "feedback_recorded"),
            source_record_id=feedback_id, created_at_utc=now_iso, local_event_date=local_date,
            idempotency_key=fb_key, actor_type="parent", provenance="parent_reported",
            metadata={"revision": is_revision, "supersedes": record["supersedes_feedback_id"]},
        ))

        # ── Effort STAR: any eligible attempt (did_it / not_ready / did_not_want),
        #    at most one per activity instance per local date. Records the ATTEMPT so
        #    the model never implies a non-did_it activity was completed.
        star_awarded = False
        attempt_id = attempt_index.get(att_key)
        if body.completion in progress_lib.ELIGIBLE_STAR_STATUSES and att_key not in attempt_index:
            star_event_id = progress_lib.new_id("evt")
            attempt = progress_lib.build_attempt_record(
                session_id=session_id, owner_uid=auth.uid, feedback_id=feedback_id,
                idempotency_key=att_key, status=body.completion, completed_at_utc=now_iso,
                completion_tz=tz, tz_source=tz_source, local_date=local_date,
                date_confidence=date_confidence, plan_id=body.plan_id, scheduled_day=body.day,
                activity_instance_id=body.activity_id, source=source, module_id=module_id_val,
                provenance=prov["provenance"], snapshot=snapshot, star_event_id=star_event_id,
            )
            attempt_id = attempt["attempt_id"]
            attempts.append(attempt)
            attempt_index[att_key] = attempt_id
            events.append(progress_lib.build_event(
                event_id=star_event_id, session_id=session_id, owner_uid=auth.uid,
                event_type="star_awarded", source_record_id=attempt_id, created_at_utc=now_iso,
                local_event_date=local_date, idempotency_key=att_key, actor_type="system",
                provenance="system_calculated", rule_version=progress_lib.STAR_RULE_VERSION,
                metadata={"stars_delta": 1, "awarded_for": "attempt", "status": body.completion,
                          "outcome": progress_lib.OUTCOME_BY_STATUS.get(body.completion)},
            ))
            star_awarded = True

        # ── COMPLETION (did_it only): the milestone-practice unit. Non-did_it never
        #    creates a completion. At most one per activity instance per local date.
        completion_id: Optional[str] = comp_index.get(comp_key)
        if body.completion == "did_it" and comp_key not in comp_index:
            completion = progress_lib.build_completion_record(
                session_id=session_id, owner_uid=auth.uid, feedback_id=feedback_id,
                idempotency_key=comp_key, completed_at_utc=now_iso, completion_tz=tz,
                tz_source=tz_source, local_completion_date=local_date,
                scheduled_date=body.activity_date, date_confidence=date_confidence,
                data_completeness=("complete" if (metadata_found and snapshot.get("title")) else "partial"),
                plan_id=body.plan_id, plan_period_id=plan_period.get("plan_id", ""),
                cycle_week=int(plan_period.get("cycle_week", 1) or 1), scheduled_day=body.day,
                activity_instance_id=body.activity_id,
                activity_template_id=prov["activity_template_id"], source=source,
                module_id=module_id_val, provenance=prov["provenance"],
                source_activity_id=prov["source_activity_id"],
                generated_or_manual=prov["generated_or_manual"], snapshot=snapshot,
                milestone=milestone, attempt_id=attempt_id,
            )
            completion_id = completion["completion_id"]
            completions.append(completion)
            comp_index[comp_key] = completion_id
            events.append(progress_lib.build_event(
                session_id=session_id, owner_uid=auth.uid, event_type="activity_completed",
                source_record_id=completion_id, created_at_utc=now_iso, local_event_date=local_date,
                idempotency_key=comp_key, actor_type="parent", provenance="app_recorded",
                metadata={"milestone_practice": bool(milestone.get("milestone_id"))},
            ))

        return True, {
            "ok": True, "feedback_id": feedback_id, "completion_id": completion_id,
            "attempt_id": attempt_id, "star_awarded": star_awarded, "idempotent_replay": False,
            "activities_done_today": _done_today(), "metadata_found": metadata_found,
            "flagged_for_care_team": body.discuss_with_care_team,
            # P0-A2: additive. Always stored, now returned.
            "supersedes_feedback_id": record["supersedes_feedback_id"],
        }

    try:
        _doc, _changed, result = store_mutate_session(auth.uid, session_id, _mutator)
    except SessionContentionError as exc:
        raise HTTPException(status_code=503, detail=f"write_contention_retry: {exc}")
    except SessionSaveError as exc:
        raise HTTPException(status_code=500, detail=f"Failed to save feedback: {exc}")
    if result is None:
        raise HTTPException(status_code=404, detail="Session not found")
    return result


# ── P0-A2: Pilot observation delivery ──────────────────────────────────────
#
# WHY THIS SERVICE DOES NOT MAKE THE PILOT CALL
#
# The Pilot resolves the caregiver from its OWN verified bearer token, and the
# two Firebase directories are deliberately unfederated. Parent holds no
# credential that the Pilot would accept as that caregiver, and the three ways
# to manufacture one — federating the directories, backend impersonation, or
# sending a caregiver id in a body — are each a worse trade than letting the
# already-authenticated browser make its own call.
#
# So the browser posts the observation and reports back. These two endpoints
# exist to make that handoff DURABLE: the feedback is recorded and queued in
# one write, the queue survives a lost response or a closed tab, and the retry
# is exact. Nothing here is a queue worker, and nothing here ever retries on
# the client's behalf — Parent cannot, for the reason above.


@app.post(
    "/api/v1/session/{session_id}/pilot-feedback",
    tags=["session"],
)
async def session_pilot_feedback(
    session_id: str,
    body: PilotFeedbackRequest,
    auth: Annotated[AuthUser, Depends(require_auth)],
):
    """Record feedback on an activity from a PILOT released week.

    A SEPARATE route from `/feedback`, not a mode of it. The activity came from
    `GET /pilot/children/{child_id}/this-week` and has a cycle, an opaque
    handle and a practice date — no Parent plan, activity UUID or weekday,
    because the two planning systems are unrelated. A client must not have to
    invent Parent plan identity to report that a child practised.

    WHAT THIS ROUTE DELIBERATELY DOES NOT DO

      no plan guard        - `/feedback` 409s when the session has no plan.
                             This activity did not come from a Parent plan, so
                             requiring one would be requiring the wrong thing.
      no enrichment        - `plan_internal` has nothing to say about an
                             activity it never planned. `metadata_found` is
                             False and the snapshot, template, provenance and
                             focus fields are ABSENT rather than empty-stringed
                             into existence.
      no milestone         - a milestone identity would have to be invented.
      no star, attempt or
      completion           - every one of those records requires plan identity
                             and a milestone to mean anything. Awarding them
                             from fabricated provenance would corrupt the
                             Parent completion history and the progress
                             denominators that read it. A provider-connected
                             family's rewards are a product question this slice
                             deliberately leaves open rather than answering
                             with manufactured data.

    WHAT IT SHARES WITH `/feedback`

    The session CAS, the record list and index, the exact-retry fingerprint,
    the ONE revision matcher, the event ledger, and the delivery ledger — i.e.
    everything that is actually the feedback engine. Only the plan-resolution
    and reward halves are absent, and those are absent because they have no
    subject here.
    """
    doc = _require_session(auth.uid, session_id)

    now_dt = datetime.now(timezone.utc)
    now_iso = now_dt.isoformat()
    tz, tz_source = progress_lib.validate_timezone(doc.get("timezone"))
    # The submission date. Recorded for audit and NEVER used to identify the
    # practice: the Pilot attributes the attempt to the released day, so a
    # parent recording Tuesday's practice on Wednesday must not move it.
    local_date = progress_lib.local_date_for(now_dt, tz)

    pilot_cycle_id = body.pilot_cycle_id.strip()
    pilot_activity_ref = body.pilot_activity_ref.strip()
    # The Parent-side activity identity, derived from the real Pilot-facing
    # triple. Opaque, deterministic, and never a reinterpretation of the
    # handle as a Parent UUID.
    identity = progress_lib.pilot_feedback_identity(
        pilot_cycle_id, pilot_activity_ref, body.activity_date)

    # The exact-retry fingerprint, over the PRACTICE date rather than the
    # submission date: identical feedback about one practice is one record even
    # when the parent sends it again a day later.
    fb_key = progress_lib.feedback_req_key(
        session_id, identity, body.activity_date, body.completion,
        body.enjoyment, body.difficulty, body.discuss_with_care_team,
        body.care_team_member, body.care_team_tags, body.note,
        pilot_cycle_id=pilot_cycle_id,
        pilot_activity_ref=pilot_activity_ref,
    )

    base_record: Dict[str, Any] = {
        "feedback_schema_version": 1,
        "created_at":            now_iso,
        "completed_at_utc":      now_iso,
        "completion_tz":         tz,
        "tz_source":             tz_source,
        "local_submission_date": local_date,
        "feedback_req_key":      fb_key,
        "owner_uid":             auth.uid,
        "feedback_mode":         progress_lib.FEEDBACK_MODE_PILOT,
        # The Pilot-facing identity, stored explicitly so the revision rule
        # compares the real triple and not a digest of it.
        "pilot_cycle_id":        pilot_cycle_id,
        "pilot_activity_ref":    pilot_activity_ref,
        "pilot_feedback_identity": identity,
        # Parent plan identity is absent, not blank: there is none, and a blank
        # `plan_id` would read as a plan whose id was lost.
        "activity_id":           identity,
        "activity_date":         body.activity_date,
        "enjoyment":             body.enjoyment,
        "difficulty":            body.difficulty,
        "completion":            body.completion,
        "discuss_with_care_team": body.discuss_with_care_team,
        "care_team_member":      body.care_team_member,
        "care_team_tags":        body.care_team_tags,
        "note":                  body.note,
        "metadata_found":        False,
    }

    def _mutator(d: Dict[str, Any]):
        feedback = d.setdefault("feedback", [])
        fb_index = d.setdefault("feedback_index", {})
        events = d.setdefault("events", [])
        deliveries = d.setdefault("pilot_deliveries", [])
        delivery_index = d.setdefault("pilot_delivery_index", {})

        def _view(fid: str) -> Optional[Dict[str, Any]]:
            row_id = delivery_index.get(fid)
            row = next((r for r in deliveries
                        if r.get("delivery_id") == row_id), None)
            rec = next((f for f in feedback
                        if f.get("feedback_id") == fid), None)
            if row is None or rec is None:
                return None
            try:
                return progress_lib.pilot_delivery_view(rec, row)
            except progress_lib.PilotPayloadError:
                return None

        if fb_key in fb_index:
            replayed_id = fb_index[fb_key]
            prior_record = next(
                (f for f in feedback if f.get("feedback_id") == replayed_id),
                None) or {}
            # The same lineage and the SAME delivery row. A client that lost
            # the first response recovers the whole handoff by retrying, and in
            # particular does not get a second row for one observation.
            return False, {
                "ok": True, "feedback_id": replayed_id,
                "supersedes_feedback_id": prior_record.get(
                    "supersedes_feedback_id"),
                "idempotent_replay": True,
                "flagged_for_care_team": body.discuss_with_care_team,
                "pilot_delivery": _view(replayed_id),
            }

        # Revision identity is the SAME source context — same cycle, same
        # handle, same practice date — and nothing else. A standalone Parent
        # record can never be the prior here, and neither can the same handle
        # from a different cycle.
        prior = progress_lib.find_prior_feedback(
            feedback, mode=progress_lib.FEEDBACK_MODE_PILOT,
            pilot_cycle_id=pilot_cycle_id,
            pilot_activity_ref=pilot_activity_ref,
            activity_date=body.activity_date)
        is_revision = prior is not None

        feedback_id = progress_lib.new_id("fb")
        record = dict(base_record)
        record["feedback_id"] = feedback_id
        record["supersedes_feedback_id"] = (
            prior.get("feedback_id") if is_revision else None)
        feedback.append(record)
        fb_index[fb_key] = feedback_id

        # The delivery row is minted in the SAME compare-and-swap as the
        # record. A Pilot-linked record without its row is therefore
        # impossible, which is exactly what lets the confirmation endpoint
        # treat that combination as a corruption rather than repair it.
        delivery = progress_lib.build_pilot_delivery(
            feedback_id=feedback_id, created_at_utc=now_iso)
        deliveries.append(delivery)
        delivery_index[feedback_id] = delivery["delivery_id"]

        # DISTINCT event types, not the `/feedback` ones: an auditor reading
        # the ledger can tell which planning system a reading came from, and
        # anything counting `feedback_recorded` keeps meaning what it meant.
        events.append(progress_lib.build_event(
            session_id=session_id, owner_uid=auth.uid,
            event_type=("pilot_feedback_updated" if is_revision
                        else "pilot_feedback_recorded"),
            source_record_id=feedback_id, created_at_utc=now_iso,
            local_event_date=body.activity_date, idempotency_key=fb_key,
            actor_type="parent", provenance="parent_reported",
            metadata={"revision": is_revision,
                      "supersedes": record["supersedes_feedback_id"],
                      "pilot_cycle_id": pilot_cycle_id},
        ))
        events.append(progress_lib.build_event(
            session_id=session_id, owner_uid=auth.uid,
            event_type="pilot_delivery_pending",
            source_record_id=delivery["delivery_id"],
            created_at_utc=now_iso, local_event_date=body.activity_date,
            idempotency_key=fb_key, actor_type="system",
            provenance="system_calculated",
            # References, never clinical values and never the note.
            metadata={"feedback_id": feedback_id,
                      "pilot_cycle_id": pilot_cycle_id,
                      "supersedes_feedback_id": record[
                          "supersedes_feedback_id"]},
        ))

        return True, {
            "ok": True, "feedback_id": feedback_id,
            "supersedes_feedback_id": record["supersedes_feedback_id"],
            "idempotent_replay": False,
            "flagged_for_care_team": body.discuss_with_care_team,
            "pilot_delivery": progress_lib.pilot_delivery_view(
                record, delivery),
        }

    try:
        _doc, _changed, result = store_mutate_session(
            auth.uid, session_id, _mutator)
    except SessionContentionError as exc:
        raise HTTPException(status_code=503,
                            detail=f"write_contention_retry: {exc}")
    except SessionSaveError as exc:
        raise HTTPException(status_code=500,
                            detail=f"Failed to save feedback: {exc}")
    if result is None:
        raise HTTPException(status_code=404, detail="Session not found")
    return result


def _pilot_delivery_view_for(doc: Dict[str, Any],
                             feedback_id: str) -> Optional[Dict[str, Any]]:
    """Join one feedback record to its delivery row. None if not deliverable."""
    rec = next((f for f in (doc.get("feedback") or [])
                if f.get("feedback_id") == feedback_id), None)
    row_id = (doc.get("pilot_delivery_index") or {}).get(feedback_id)
    # A record whose row is missing is NOT synthesised here either. The read
    # surface reports what the ledger holds; the confirmation endpoint is where
    # that combination is reported as the conflict it is.
    row = next((r for r in (doc.get("pilot_deliveries") or [])
                if r.get("delivery_id") == row_id), None)
    if rec is None or row is None:
        return None
    try:
        return progress_lib.pilot_delivery_view(rec, row)
    except progress_lib.PilotPayloadError:
        return None


@app.get(
    "/api/v1/session/{session_id}/pilot-feedback-deliveries",
    tags=["session"],
)
async def session_pilot_deliveries(
    session_id: str,
    auth: Annotated[AuthUser, Depends(require_auth)],
    status: str = "pending",
):
    """Feedback recorded by this session that the Pilot has not been told about.

    The client reads this on load and after a reconnect, and completes each row
    by posting the observation to the Pilot and then confirming here. That is
    the whole durability story: a tab closed between the two calls loses
    nothing, because the row is still here on the next read.

    WHAT THIS DELIBERATELY DOES NOT RETURN

      the free-text note      - not structured evidence, never travels to the
                                Pilot, and so has no business on a surface
                                whose only purpose is feeding that call
      Pilot internal identity - no `activity_instance_ref`; the opaque
                                `pilot_activity_ref` is what the Pilot resolves
      Parent internals        - no plan ids, module ids, provenance, care-team
                                flags, stars, completions or snapshots

    The returned `observation_body` is built by the one authoritative mapping
    function, so the client posts exactly what Parent would have posted and the
    mapping cannot be reimplemented differently in a browser.
    """
    doc = _require_session(auth.uid, session_id)
    wanted = (status or "pending").strip().lower()
    if wanted not in ("pending", "delivered", "all"):
        raise HTTPException(status_code=422, detail="invalid_status_filter")

    out: List[Dict[str, Any]] = []
    for row in (doc.get("pilot_deliveries") or []):
        if wanted != "all" and row.get("status") != wanted:
            continue
        view = _pilot_delivery_view_for(doc, row.get("feedback_id") or "")
        if view is not None:
            out.append(view)
    return {"ok": True, "status": wanted, "count": len(out),
             "deliveries": out}


@app.post(
    "/api/v1/session/{session_id}/pilot-feedback-deliveries/{feedback_id}/confirm",
    tags=["session"],
)
async def session_pilot_delivery_confirm(
    session_id: str,
    feedback_id: str,
    body: PilotDeliveryConfirmRequest,
    auth: Annotated[AuthUser, Depends(require_auth)],
):
    """Mark one recorded feedback as delivered to the Pilot.

    AUTHORIZATION is `_require_session`, exactly as for `/pilot-claim`: the
    session comes from the path and is verified against the authenticated
    caregiver in Parent's own directory, where the uid is meaningful. There is
    no second notion of identity on this path and no caregiver id in the body.

    IT CANNOT CHANGE CLINICAL DATA. The body allowlist is one optional opaque
    receipt; `PilotDeliveryConfirmRequest` forbids extra fields, so an attempt
    to correct an outcome or a date here is refused rather than ignored. A
    correction is a new feedback submission, which is a revision, which gets
    its own delivery row.

    IT CANNOT ERASE HISTORY. Delivery rows are append-only and confirmation
    only ever moves one row pending -> delivered. The row for a superseded
    record stays exactly as it was: the Pilot was told about that observation,
    and later superseding it does not make that untrue.

    IT FAILS CLOSED ON A MISSING ROW. A Pilot-linked record and its delivery
    row are written in the SAME session compare-and-swap, so a linked record
    with no row cannot arise from any path this service has. Minting one and
    marking it delivered would be repairing state we do not understand, and
    would hide the only evidence that something wrote this document wrongly.
    It is an invariant conflict and it is reported as one.

    THE RECEIPT IS REQUIRED AND IMMUTABLE. The first one stands. A second
    confirmation quoting the SAME receipt is a replay; one quoting a DIFFERENT
    receipt is a conflict, because two receipts for one observation means
    either a double POST to the Pilot or a client confirming something it did
    not do — and in both cases the right move is to refuse and be noticed.

    Guards:
      404 session_not_found / 403            - from `_require_session`
      404 feedback_not_found                 - not a record of THIS session
      409 feedback_not_pilot_linked          - the record carries no Pilot context
      409 pilot_delivery_row_missing         - invariant conflict, see above
      409 pilot_delivery_receipt_conflict    - a different receipt was quoted
      422 (Pydantic)                         - no receipt, or a forbidden field
    """
    _require_session(auth.uid, session_id)
    now_iso = datetime.now(timezone.utc).isoformat()
    receipt = body.pilot_observation_event_id.strip()
    if not receipt:
        # `min_length=1` admits whitespace; a blank receipt is no receipt.
        raise HTTPException(status_code=422,
                            detail="pilot_observation_event_id_required")

    def _mutator(d: Dict[str, Any]):
        feedback = d.setdefault("feedback", [])
        deliveries = d.setdefault("pilot_deliveries", [])
        delivery_index = d.setdefault("pilot_delivery_index", {})
        events = d.setdefault("events", [])

        record = next((f for f in feedback
                       if f.get("feedback_id") == feedback_id), None)
        if record is None:
            # Scoped to this session's own records by construction: `d` IS the
            # session document. A valid feedback id from another session is
            # therefore indistinguishable from one that never existed, which is
            # the correct answer to give.
            return False, {"error": "feedback_not_found"}
        if not (record.get("pilot_cycle_id")
                and record.get("pilot_activity_ref")):
            return False, {"error": "feedback_not_pilot_linked"}

        row_id = delivery_index.get(feedback_id)
        row = next((r for r in deliveries
                    if r.get("delivery_id") == row_id), None)
        if row is None:
            # FAIL CLOSED. Both records are written in one CAS, so this
            # combination is not a state any path here produces. Nothing is
            # written and nothing is repaired.
            return False, {"error": "pilot_delivery_row_missing"}

        if row.get("status") == progress_lib.PILOT_DELIVERY_DELIVERED:
            stored_receipt = str(row.get("pilot_observation_event_id") or "")
            if stored_receipt and stored_receipt != receipt:
                # Two receipts for one observation. Refused, and the first one
                # is left exactly as it was.
                return False, {"error": "pilot_delivery_receipt_conflict",
                               "stored": stored_receipt}
            # Idempotent. The first delivery time and the first receipt stand:
            # a later confirmation quoting the same receipt is the client being
            # unsure, not new information, and overwriting a recorded fact
            # would move it.
            return False, {
                "ok": True, "feedback_id": feedback_id,
                "delivery_id": row.get("delivery_id"),
                "status": row.get("status"),
                "delivered_at_utc": row.get("delivered_at_utc"),
                "pilot_observation_event_id": stored_receipt,
                "idempotent_replay": True,
            }

        row["status"] = progress_lib.PILOT_DELIVERY_DELIVERED
        row["delivered_at_utc"] = now_iso
        row["pilot_observation_event_id"] = receipt

        events.append(progress_lib.build_event(
            session_id=session_id, owner_uid=auth.uid,
            event_type="pilot_delivery_confirmed",
            source_record_id=row["delivery_id"], created_at_utc=now_iso,
            local_event_date=record.get("local_submission_date") or "",
            idempotency_key=progress_lib.pilot_delivery_idem_key(
                session_id, feedback_id),
            actor_type="parent", provenance="app_recorded",
            # References only. No clinical value, no note, no caregiver id.
            metadata={"feedback_id": feedback_id,
                      "pilot_cycle_id": record.get("pilot_cycle_id"),
                      "pilot_observation_event_id": receipt},
        ))
        return True, {
            "ok": True, "feedback_id": feedback_id,
            "delivery_id": row["delivery_id"], "status": row["status"],
            "delivered_at_utc": row["delivered_at_utc"],
            "pilot_observation_event_id": row.get(
                "pilot_observation_event_id"),
            "idempotent_replay": False,
        }

    try:
        _doc, _changed, result = store_mutate_session(
            auth.uid, session_id, _mutator)
    except SessionContentionError as exc:
        raise HTTPException(status_code=503,
                            detail=f"write_contention_retry: {exc}")
    except SessionSaveError as exc:
        raise HTTPException(status_code=500,
                            detail=f"Failed to confirm delivery: {exc}")
    if result is None:
        raise HTTPException(status_code=404, detail="Session not found")
    if result.get("error") == "feedback_not_found":
        raise HTTPException(status_code=404, detail="feedback_not_found")
    if result.get("error") == "feedback_not_pilot_linked":
        raise HTTPException(status_code=409, detail="feedback_not_pilot_linked")
    if result.get("error") == "pilot_delivery_row_missing":
        # 409, not 500: the request was well formed and the service is
        # working. The STATE is wrong, and an operator needs to know that
        # rather than read a generic fault.
        raise HTTPException(status_code=409,
                            detail="pilot_delivery_row_missing")
    if result.get("error") == "pilot_delivery_receipt_conflict":
        raise HTTPException(status_code=409,
                            detail="pilot_delivery_receipt_conflict")
    return result


# ── Progress endpoint (Beta 2.3 Phase 1) ───────────────────────────────────

@app.get(
    "/api/v1/session/{session_id}/progress",
    tags=["session"],
)
async def session_progress(
    session_id: str,
    auth: Annotated[AuthUser, Depends(require_auth)],
):
    """Progress screen data (read-only): timezone-safe Monday–Sunday practice
    statuses (no_practice|practiced in Phase 1) + weekly and all-time stars.
    Future arrays (badges/milestones_in_practice/checkins_ready/cups_by_domain)
    are present but empty until later phases. Computed from doc["completions"]."""
    doc = _require_session(auth.uid, session_id)
    return progress_lib.build_progress_response(
        session_id=session_id,
        timezone_str=doc.get("timezone"),
        attempts=doc.get("attempts") or [],          # stars + circles = effort
        completions=doc.get("completions") or [],    # milestone practice = did_it only
        active_plan_milestones=_active_plan_milestones(doc),
        checkin_responses=doc.get("checkin_responses") or [],   # Phase 5 (re-check baseline)
        cups=doc.get("cups") or [],                             # Phase 5 (parent-confirmed cups)
    )


# ── Phase 5: parent milestone check-in RESPONSE (+ cup on yes_usually) ─────────

@app.post(
    "/api/v1/session/{session_id}/milestone-checkins/{checkin_id}/response",
    tags=["session"],
)
async def session_milestone_checkin_response(
    session_id: str,
    checkin_id: str,
    body: MilestoneCheckinResponseRequest,
    auth: Annotated[AuthUser, Depends(require_auth)],
):
    """Record a parent's milestone check-in answer. `yes_usually` awards exactly one
    cup for that session+milestone (parent-confirmed — NOT clinical/mastered); the
    other answers record the response with no cup and defer the milestone until the
    re-check rule is met. Idempotent (GCS compare-and-swap + response/cup indexes);
    append-only responses + event ledger; never removes an awarded cup."""
    doc = _require_session(auth.uid, session_id)
    now_dt = datetime.now(timezone.utc)
    now_iso = now_dt.isoformat()
    tz, tz_source = progress_lib.validate_timezone(doc.get("timezone"))
    local_date = progress_lib.local_date_for(now_dt, tz)
    response_value = body.response

    def _mutator(d: Dict[str, Any]):
        completions = d.get("completions") or []
        responses = d.setdefault("checkin_responses", [])
        resp_index = d.setdefault("checkin_response_index", {})
        cups = d.setdefault("cups", [])
        cup_index = d.setdefault("cup_index", {})
        events = d.setdefault("events", [])

        states = progress_lib.milestone_states(session_id, completions, responses, cups)
        st = next((s for s in states.values() if s["checkin_id"] == checkin_id), None)
        if st is None:
            return False, {"__error__": (404, "unknown_or_inactive_checkin")}
        mid = st["milestone_id"]
        prompt = progress_lib.build_checkin_prompt(st["short_label"])

        # Exact-retry idempotency: same checkin + response + current practice snapshot.
        resp_key = progress_lib._sha256(
            "resp1", session_id, checkin_id, response_value, st["count"], st["distinct_days"])
        already_cup = cup_index.get(mid)
        if resp_key in resp_index:
            if already_cup:
                cup = next(c for c in cups if c["cup_id"] == already_cup)
                return False, {"ok": True, "checkin_id": checkin_id, "response": response_value,
                               "cup_awarded": True, "cup": progress_lib.cup_public(cup, "collection"),
                               "idempotent_replay": True}
            return False, {"ok": True, "checkin_id": checkin_id, "response": response_value,
                           "cup_awarded": False, "supportive_message": progress_lib.SUPPORTIVE_MESSAGE,
                           "idempotent_replay": True}

        # yes_usually requires a currently-ready milestone (unless already cupped → replay).
        if response_value == "yes_usually" and not already_cup and not st["ready"]:
            return False, {"__error__": (409, "milestone_not_ready_for_cup")}

        # Append-only parent response (prior responses never mutated).
        prior = st["last_response"]
        response_id = progress_lib.new_id("resp")
        responses.append({
            "schema_version": 1, "response_id": response_id, "checkin_id": checkin_id,
            "milestone_id": mid, "owner_uid": auth.uid, "response": response_value,
            "response_label": progress_lib.RESPONSE_LABELS.get(response_value, response_value),
            "domain_key": st["domain"], "short_label": st["short_label"],
            "observable_text": st["observable_text"], "prompt_snapshot": prompt,
            "practices_completed_at": st["count"], "distinct_days_at": st["distinct_days"],
            "source_completion_ids": st["source_completion_ids"], "created_at_utc": now_iso,
            "local_date": local_date, "tz": tz, "rule_version": progress_lib.CHECKIN_RULE_VERSION,
            "supersedes_response_id": (prior or {}).get("response_id"),
        })
        resp_index[resp_key] = response_id
        events.append(progress_lib.build_event(
            session_id=session_id, owner_uid=auth.uid, event_type="milestone_checkin_answered",
            source_record_id=response_id, created_at_utc=now_iso, local_event_date=local_date,
            idempotency_key=resp_key, actor_type="parent", provenance="parent_confirmed",
            rule_version=progress_lib.CHECKIN_RULE_VERSION,
            metadata={"milestone_id": mid, "response": response_value, "checkin_id": checkin_id}))

        if response_value == "yes_usually":
            if already_cup:                                   # never award a second cup
                cup = next(c for c in cups if c["cup_id"] == already_cup)
                return True, {"ok": True, "checkin_id": checkin_id, "response": response_value,
                              "cup_awarded": True, "cup": progress_lib.cup_public(cup, "collection"),
                              "already_confirmed": True}
            cup = {
                "schema_version": progress_lib.CUP_SCHEMA_VERSION, "cup_id": progress_lib.new_id("cup"),
                "session_id": session_id, "owner_uid": auth.uid, "milestone_id": mid,
                "domain_key": st["domain"], "domain_label": progress_lib.PROGRESS_DOMAIN_LABELS.get(st["domain"], st["domain"]),
                "short_label": st["short_label"], "title": progress_lib.cup_title_for(st["short_label"]),
                "observable_text": st["observable_text"], "prompt_snapshot": prompt,
                "parent_response": response_value, "source": "parent_confirmed",
                "earned_at_utc": now_iso, "local_earned_date": local_date,
                "practices_completed_at_confirmation": st["count"],
                "distinct_practice_days_at_confirmation": st["distinct_days"],
                "source_completion_ids": st["source_completion_ids"], "checkin_id": checkin_id,
                "response_id": response_id, "rule_version": progress_lib.CUP_RULE_VERSION,
            }
            cups.append(cup)
            cup_index[mid] = cup["cup_id"]
            events.append(progress_lib.build_event(
                session_id=session_id, owner_uid=auth.uid, event_type="cup_awarded",
                source_record_id=cup["cup_id"], created_at_utc=now_iso, local_event_date=local_date,
                idempotency_key="cup|" + mid, actor_type="system", provenance="parent_confirmed_reward",
                rule_version=progress_lib.CUP_RULE_VERSION,
                metadata={"milestone_id": mid, "checkin_id": checkin_id, "response_id": response_id}))
            return True, {"ok": True, "checkin_id": checkin_id, "response": response_value,
                          "cup_awarded": True, "cup": progress_lib.cup_public(cup, "collection")}

        return True, {"ok": True, "checkin_id": checkin_id, "response": response_value,
                      "cup_awarded": False, "supportive_message": progress_lib.SUPPORTIVE_MESSAGE}

    try:
        _doc, _changed, result = store_mutate_session(auth.uid, session_id, _mutator)
    except SessionContentionError as exc:
        raise HTTPException(status_code=503, detail=f"write_contention_retry: {exc}")
    except SessionSaveError as exc:
        raise HTTPException(status_code=500, detail=f"Failed to save response: {exc}")
    if result is None:
        raise HTTPException(status_code=404, detail="Session not found")
    if "__error__" in result:
        code, msg = result["__error__"]
        raise HTTPException(status_code=code, detail=msg)
    return result


def _active_plan_milestones(doc: Dict[str, Any]) -> List[Dict[str, Any]]:
    """Reliable canonical milestones from the CURRENT plan (primary + ready add-ons) so
    the Progress screen can show what the family is working on even at 0 practices.
    Read-only; derives milestone identity from plan_internal, never fabricated."""
    out: List[Dict[str, Any]] = []
    seen: set = set()

    def _from_internal(plan_internal: Optional[Dict[str, Any]]):
        for day in (plan_internal or {}).get("week", []):
            for act in day.get("activities", []):
                domain = act.get("domain", "")
                ms = progress_lib.derive_milestone(act, domain)
                mid = ms.get("milestone_id")
                if mid and ms.get("milestone_source") == "cdc" and mid not in seen:
                    seen.add(mid)
                    out.append({
                        "milestone_id": mid, "milestone_source": "cdc",
                        "short_label": ms.get("short_label", ""), "domain": domain,
                        "canonical_age_months": ms.get("canonical_age_months"),
                        "cup_eligible": ms.get("cup_eligible"),
                    })

    pid = doc.get("current_plan_id")
    if pid:
        _from_internal(((doc.get("plans") or {}).get(pid) or {}).get("plan_internal"))
    for entry in (doc.get("added_focus") or {}).values():
        if (entry or {}).get("status") == "ready":
            _from_internal(entry.get("plan_internal"))
    return out


# ── Report endpoint ────────────────────────────────────────────────────────

@app.post(
    "/api/v1/session/{session_id}/report",
    tags=["session"],
)
async def session_report(
    session_id: str,
    body: ReportRequest,
    auth: Annotated[AuthUser, Depends(require_auth)],
):
    """
    Generate a plain-text care team report.

    Phase 1 reports are template-based (no LLM calls). All four report types
    use the same core summary with different title and opening framing.

    Privacy: "your child" is used throughout. The child's real name is never
    in the session document, so it cannot appear in the report. brain_state,
    plan_internal, gate_report, and debug fields are never included.

    Raises:
      409 if no plan has been generated yet.
    """
    doc = _require_session(auth.uid, session_id)

    if not doc.get("current_plan_id"):
        raise HTTPException(
            status_code=409,
            detail="No plan has been generated for this session. Call /plan first.",
        )

    try:
        body_text = generate_report_body(
            session_doc=doc,
            report_type=body.report_type,
        )
    except Exception as exc:
        raise HTTPException(status_code=500, detail=f"Report generation failed: {exc}")

    return {
        "session_id": session_id,
        "report_type": body.report_type,
        "title": REPORT_TITLES.get(body.report_type, "Care Team Report"),
        "body": body_text,
    }


# ── GET session endpoint ───────────────────────────────────────────────────

def _build_session_view(doc: Dict[str, Any], session_id: str) -> Dict[str, Any]:
    """Build the frontend-safe session payload (shared by GET /session/{id} and
    GET /session/current). Read-only — never mutates the doc or starts work.

    Never returns: child name, brain_state, plan_internal, or debug fields
    (gate_report only when ADMIN_DEBUG=1).
    """
    status = doc.get("status", "questions")

    # ── Interview in progress ─────────────────────────────────────────────
    if status in ("questions", "interview_complete"):
        interview = doc.get("interview") or {}
        current_q = get_current_question(interview) if status == "questions" else None
        return {
            "session_id": session_id,
            "status": status,
            "current_question": current_q,
            # Additive: True while a primary /plan generation is in flight, so the
            # frontend can poll this endpoint until status flips to "plan_ready".
            "plan_generating": bool(doc.get("plan_generation_started_at")),
            # Beta 2.2 focus metadata; added/remaining recomputed from added_focus.
            "focus": focus_view(doc.get("focus") or {}, doc.get("added_focus") or {}),
        }

    # ── Plan ready ────────────────────────────────────────────────────────
    current_plan_id = doc.get("current_plan_id")
    plans = doc.get("plans") or {}
    plan_entry = plans.get(current_plan_id, {}) if current_plan_id else {}

    original_plan_response = plan_entry.get("plan_response") or {}
    # Beta 2.1: resolve the current plan through its customization overlay (if any).
    # Identity-safe; the stored plan_response is never mutated.
    plan_response = resolve_plan_response(
        original_plan_response, get_overlay(doc, current_plan_id)
    )
    progress_summary = plan_response.get("progress_summary") or {}

    feedback_list: List[Dict[str, Any]] = doc.get("feedback") or []
    feedback_summary = {
        "total":               len(feedback_list),
        "completed":           sum(1 for f in feedback_list if f.get("completion") == "did_it"),
        "flagged_for_care_team": sum(1 for f in feedback_list if f.get("discuss_with_care_team")),
        "domains_practised":   list({f.get("domain", "") for f in feedback_list if f.get("domain")}),
    }

    accepted_at = plan_entry.get("accepted_at")
    plan_acceptance = {
        "plan_id":     current_plan_id,
        "accepted":    bool(accepted_at),
        "accepted_at": accepted_at,
    }

    response: Dict[str, Any] = {
        "session_id":        session_id,
        "status":            status,
        "age_in_months":     doc.get("age_in_months"),
        "daily_time_minutes": doc.get("daily_time_minutes"),
        "current_plan_id":   current_plan_id,
        "plan":              plan_response,
        "progress_summary":  progress_summary,
        "feedback_summary":  feedback_summary,
        "plan_acceptance":   plan_acceptance,
        "plan_customization_summary": overlay_summary(
            get_overlay(doc, current_plan_id), current_plan_id
        ),
        # Beta 2.2 focus metadata; added/remaining recomputed from added_focus.
        "focus": focus_view(doc.get("focus") or {}, doc.get("added_focus") or {}),
    }

    # Beta 2.2: additive read-only balanced current-week view (primary + ready add-ons,
    # budget-balanced today→Sunday). Stored primary plan + add-on modules are untouched.
    plan_period = plan_response.get("plan_period") or {}
    is_integrated = (
        bool(plan_period.get("is_integrated"))
        or int(plan_period.get("cycle_week", 1) or 1) >= 2
    )
    if is_integrated:
        # The integrated next-week plan already contains every active focus (primary +
        # added), balanced across the week. Re-merging the current-week add-on modules
        # would double-count them, so the balanced view IS the integrated plan as-is.
        current_week_plan = plan_response
    else:
        # Beta 2.2 customization fix: balance the UN-customized BASE plans first, then
        # apply overlays on top of the balanced display (see apply_display_overlays).
        # This prevents remove/save from refilling the freed slot with a hidden
        # same-domain card, and keeps parent-added cards visible past the daily budget.
        ready_addons = [
            (fk, e) for fk, e in (doc.get("added_focus") or {}).items()
            if (e or {}).get("status") == "ready"
        ]
        addon_modules = [
            {
                "focus_key": fk,
                "focus_label": (e or {}).get("focus_label", ""),
                "module_id": (e or {}).get("module_id", ""),
                "plan_response": (e or {}).get("plan_response") or {},   # BASE (un-resolved)
            }
            for fk, e in ready_addons
        ]
        today_iso = _local_date(
            doc.get("timezone") or "UTC", datetime.now(timezone.utc)
        ).isoformat()
        current_week_plan = build_balanced_current_week(
            session_id=session_id,
            primary_plan_response=original_plan_response,               # BASE (un-resolved)
            primary_plan_id=current_plan_id,
            primary_focus_key=(doc.get("focus") or {}).get("primary_focus_key", ""),
            addon_modules=addon_modules,
            today_iso=today_iso,
            daily_time_minutes=doc.get("daily_time_minutes"),
            age_in_months=doc.get("age_in_months"),
        )
        # Overlays applied AFTER balancing — primary + each ready add-on. focus_key /
        # focus_label are None for primary → derived per card's own domain.
        overlay_specs = [{
            "overlay": get_overlay(doc, current_plan_id),
            "stamp": {"source": "primary", "focus_origin": "primary",
                      "focus_key": None, "focus_label": None,
                      "plan_id": current_plan_id, "module_id": None},
        }]
        overlay_specs += [{
            "overlay": (e or {}).get("customizations"),
            "stamp": {"source": "addon", "focus_origin": "added",
                      "focus_key": fk, "focus_label": (e or {}).get("focus_label", ""),
                      "plan_id": None, "module_id": (e or {}).get("module_id", "")},
        } for fk, e in ready_addons]
        current_week_plan = apply_display_overlays(current_week_plan, overlay_specs)
    response["current_week_plan"] = current_week_plan

    # Compatibility shim (Beta 2.2 freeze): the legacy `plan` field MIRRORS the balanced
    # display plan, so clients that render `plan` show the correct current-week result
    # (primary + ready add-ons, budget-balanced) even when they don't read
    # current_week_plan. This is response-only — the stored primary plan
    # (doc["plans"]), add-on modules (doc["added_focus"]), and overlays are never
    # mutated, and current_week_plan is still returned. Cards keep routing provenance
    # (source "primary"|"addon" + plan_id|module_id) so customization routes by card.
    # No add-ons (or an integrated week) → this is effectively the primary plan.
    response["plan"] = current_week_plan

    # Beta 2.2: additive read-only completion state. Stamp `completed` (+ feedback
    # metadata) onto the visible cards in `plan`/`current_week_plan` and expose
    # `feedback_summary.completed_activities`, so the frontend restores exact done
    # cards + Progress from the backend (source of truth) after refresh/sign-in.
    # Response-only — stored plans, add-on modules, and feedback are never mutated.
    feedback_summary["completed_activities"] = apply_completion_state(
        [response.get("plan"), response.get("current_week_plan")], feedback_list
    )

    if _ADMIN_DEBUG:
        brain_state = doc.get("brain_state") or {}
        gate_report = brain_state.get("_gate_report")
        if gate_report:
            response["_gate_report"] = gate_report

    return response


# NOTE: /session/current MUST be declared before /session/{session_id} so FastAPI
# does not treat "current" as a session_id path parameter.
@app.get(
    "/api/v1/session/current",
    tags=["session"],
)
async def session_current(
    auth: Annotated[AuthUser, Depends(require_auth)],
):
    """
    Resume the authenticated user's latest session (after sign-out/in, localStorage
    loss, or a new device) — without knowing the session_id.

    Read-only: finds the latest session owned by auth.uid (by created_at) and
    returns the SAME payload as GET /session/{session_id}. Never creates, mutates,
    or starts plan generation. 404 (no_existing_session) if the user has none.
    """
    try:
        result = store_find_latest_for_uid(auth.uid)
    except SessionLoadError as exc:
        raise HTTPException(status_code=500, detail=f"Session storage error: {exc}")

    if result is None:
        raise HTTPException(
            status_code=404,
            detail={
                "code": "no_existing_session",
                "message": "No existing session found for this user.",
            },
        )

    session_id, doc = result
    return _build_session_view(doc, session_id)


@app.get(
    "/api/v1/session/{session_id}",
    tags=["session"],
)
async def session_get(
    session_id: str,
    auth: Annotated[AuthUser, Depends(require_auth)],
):
    """
    Reload a saved session in frontend-safe form (same payload as /session/current).
    """
    doc = _require_session(auth.uid, session_id)
    return _build_session_view(doc, session_id)


@app.get(
    "/api/v1/session/{session_id}/focus-areas",
    tags=["session"],
)
async def session_focus_areas(
    session_id: str,
    auth: Annotated[AuthUser, Depends(require_auth)],
):
    """
    List the parent's focus areas (Beta 2.2): the primary, any added focus modules,
    and the remaining/addable areas. Read-only — never creates, mutates, or generates.

    remaining = all 4 focus areas − primary − any focus already occupied (status
    interviewing/generating/ready). `recommended` comes from the original concern
    detection (Slice 1). Returns the parent-friendly labels.
    """
    doc = _require_session(auth.uid, session_id)
    return _focus_areas_payload(session_id, doc)


def _focus_areas_payload(session_id: str, doc: Dict[str, Any]) -> Dict[str, Any]:
    """Build the primary / added / remaining focus-areas payload from the session doc.
    Shared by GET /focus-areas and the cancel endpoint so both return an identical
    shape (the frontend can refresh the picker from either)."""
    fb = doc.get("focus") or {}
    view = focus_view(fb, doc.get("added_focus") or {})
    return {
        "session_id": session_id,
        "primary": {
            "focus_key": fb.get("primary_focus_key", ""),
            "label": fb.get("primary_focus_label", ""),
        },
        "added": view["added_focus_areas"],   # [{focus_key, label, status}]
        "remaining": [
            {"focus_key": r["key"], "label": r["label"], "recommended": r["recommended"]}
            for r in view["remaining_focus_areas"]
        ],
    }


# ── Beta 2.2 Slice 2b: add-on focused intake ────────────────────────────────

def _addon_intake_view(session_id: str, focus_key: str, entry: Dict[str, Any]) -> Dict[str, Any]:
    """Frontend-safe view of one add-on intake module (never returns brain_state)."""
    status = entry.get("status", "")
    complete = status == "interview_complete"
    return {
        "session_id": session_id,
        "focus_key": focus_key,
        "focus_label": entry.get("focus_label", FOCUS_LABELS.get(focus_key, focus_key)),
        "module_id": entry.get("module_id", ""),
        "status": status,
        "total_questions_estimate": (entry.get("interview") or {}).get(
            "total_questions_estimate", 0
        ),
        "current_question": (
            None if complete else get_current_question(entry.get("interview") or {})
        ),
        "ready_for_generate": complete,
    }


@app.post(
    "/api/v1/session/{session_id}/focus/{focus_key}/start",
    tags=["session"],
)
async def session_focus_start(
    session_id: str,
    focus_key: str,
    auth: Annotated[AuthUser, Depends(require_auth)],
):
    """
    Start a focused add-on intake for one of the 3 non-primary focus areas (Beta 2.2).

    This is a full mini-onboarding for the chosen domain: it asks that domain's normal
    focused questions (≤7), because the app has not evaluated that area yet. Intake
    state is stored separately under doc["added_focus"][focus_key] — the primary plan,
    primary interview, and doc["plans"] are never touched. No activities are generated
    here and no LLM is called.

    Guards:
      404 unknown_focus      — focus_key is not one of the 4 supported areas
      409 focus_is_primary   — focus_key is the parent's primary focus
      409 focus_already_added— focus is already generating/ready
    Idempotent: if the focus is already interviewing (or intake complete), returns the
    CURRENT intake state without restarting.
    """
    doc = _require_session(auth.uid, session_id)

    if focus_key not in FOCUS_LABELS:
        raise HTTPException(status_code=404, detail="unknown_focus")

    fb = doc.get("focus") or {}
    if focus_key == fb.get("primary_focus_key"):
        raise HTTPException(status_code=409, detail="focus_is_primary")

    added = doc.get("added_focus") or {}
    existing = added.get(focus_key)
    if existing:
        status = existing.get("status")
        if status in ("generating", "ready"):
            raise HTTPException(status_code=409, detail="focus_already_added")
        if status in ("interviewing", "interview_complete"):
            # Idempotent — return the in-progress intake, do NOT restart.
            return _addon_intake_view(session_id, focus_key, existing)
        # status == "error" (or anything else) → fall through and start fresh.

    try:
        addon_brain, addon_interview = run_focus_intake_start(
            doc.get("brain_state") or {}, focus_key
        )
    except Exception as exc:
        raise HTTPException(status_code=500, detail=f"Focus intake error: {exc}")

    current_q = get_current_question(addon_interview)
    if current_q is None:
        raise HTTPException(
            status_code=500,
            detail="No questions generated for this focus. Please try again.",
        )

    now_iso = datetime.now(timezone.utc).isoformat()
    entry = {
        "focus_key": focus_key,
        "focus_label": FOCUS_LABELS[focus_key],
        "status": "interviewing",
        "module_id": str(uuid.uuid4()),
        "brain_state": addon_brain,       # separate add-on brain_state (never the primary)
        "interview": addon_interview,     # separate add-on interview state
        "created_at": now_iso,
        "updated_at": now_iso,
    }
    doc.setdefault("added_focus", {})[focus_key] = entry

    try:
        store_save(auth.uid, session_id, doc)
    except SessionSaveError as exc:
        raise HTTPException(status_code=500, detail=f"Failed to save session: {exc}")

    return _addon_intake_view(session_id, focus_key, entry)


@app.post(
    "/api/v1/session/{session_id}/focus/{focus_key}/answer",
    tags=["session"],
)
async def session_focus_answer(
    session_id: str,
    focus_key: str,
    body: AnswerRequest,
    auth: Annotated[AuthUser, Depends(require_auth)],
):
    """
    Record one answer for an add-on focus intake (Beta 2.2 Slice 2b).

    Uses the SAME domain-question / band / adaptive-stop logic as primary onboarding,
    scoped to this focus's separate interview state only. Writes only under
    doc["added_focus"][focus_key]; the primary interview, primary plan, and
    doc["plans"] are never touched. No activities generated, no LLM call.

    Returns either status "interviewing" + current_question, or status
    "interview_complete" + ready_for_generate=true.

    Guards:
      404 unknown_focus          — focus_key is not one of the 4 supported areas
      404 focus_not_started      — no add-on intake exists for this focus
      409 focus_not_interviewing — intake is complete/generating/ready/errored
      422 — question_id does not match the expected next question
    """
    doc = _require_session(auth.uid, session_id)

    if focus_key not in FOCUS_LABELS:
        raise HTTPException(status_code=404, detail="unknown_focus")

    entry = (doc.get("added_focus") or {}).get(focus_key)
    if not entry:
        raise HTTPException(status_code=404, detail="focus_not_started")
    if entry.get("status") != "interviewing":
        raise HTTPException(status_code=409, detail="focus_not_interviewing")

    addon_interview = entry["interview"]
    addon_brain = entry["brain_state"]

    expected_qid = get_expected_question_id(addon_interview)
    if expected_qid is None:
        raise HTTPException(status_code=409, detail="focus_not_interviewing")
    if body.question_id != expected_qid:
        raise HTTPException(
            status_code=422,
            detail=(
                f"Unexpected question_id {body.question_id!r}. "
                f"Expected {expected_qid!r}. Answers must be submitted in order."
            ),
        )

    try:
        addon_brain, addon_interview, interview_complete = run_record_answer(
            brain_state=addon_brain,
            interview=addon_interview,
            question_id=body.question_id,
            norm_answer=body.answer,  # already validated by Pydantic Literal
        )
    except Exception as exc:
        raise HTTPException(status_code=500, detail=f"Answer recording error: {exc}")

    entry["brain_state"] = addon_brain
    entry["interview"] = addon_interview
    entry["updated_at"] = datetime.now(timezone.utc).isoformat()
    if interview_complete:
        entry["status"] = "interview_complete"

    try:
        store_save(auth.uid, session_id, doc)
    except SessionSaveError as exc:
        raise HTTPException(status_code=500, detail=f"Failed to save session: {exc}")

    if interview_complete:
        return {
            "session_id": session_id,
            "focus_key": focus_key,
            "status": "interview_complete",
            "ready_for_generate": True,
            "questions_answered": addon_interview["questions_answered_total"],
        }

    next_q = get_current_question(addon_interview)
    if next_q is None:
        raise HTTPException(status_code=500, detail="No next question available.")

    return {
        "session_id": session_id,
        "focus_key": focus_key,
        "status": "interviewing",
        "current_question": next_q,
    }


# ── Beta 2.2 Slice 2d: add-on hardening (stale recovery + size trim) ─────────

# A "generating" add-on is considered stale (crashed / timed-out / interrupted) once
# this many seconds have elapsed since generation_started_at. Chosen > Cloud Run's
# 600s request timeout so an in-flight synchronous /generate is never mistaken for
# stale; after this window a parent can safely re-call /generate to recover.
ADDON_GENERATION_STALE_SECONDS = 900  # 15 minutes


def _parse_iso(ts: str) -> Optional[datetime]:
    """Parse an ISO-8601 timestamp; return None (never raise) on bad/empty input."""
    try:
        dt = datetime.fromisoformat(ts)
    except (TypeError, ValueError):
        return None
    return dt.replace(tzinfo=timezone.utc) if dt.tzinfo is None else dt


def _is_generation_stale(entry: Dict[str, Any], now: Optional[datetime] = None) -> bool:
    """True if a 'generating' add-on has exceeded the stale threshold (recoverable).

    Uses generation_started_at (set when generation began), falling back to
    updated_at. A missing/unparseable timestamp is treated as stale so a parent is
    never permanently blocked.
    """
    now = now or datetime.now(timezone.utc)
    started = _parse_iso(entry.get("generation_started_at") or entry.get("updated_at") or "")
    if started is None:
        return True
    return (now - started).total_seconds() > ADDON_GENERATION_STALE_SECONDS


# Bulky, fully-regenerable add-on brain_state keys dropped after a module is ready.
# Each is rebuilt by run_plan_pipeline from the retained lean context and/or is already
# captured in plan_response / plan_internal.
#
# Slice 2f-2 (Option A): activity_banks is RETAINED so add-on swap can draw safe
# replacements from the already-generated, already-safety-filtered bank — LLM-free,
# exactly like primary swap. The scheduling artifacts below are still dropped. Net
# stored brain_state ≈ 59 KB (vs ~7 KB at 2d, ~137 KB raw) — still well below raw and
# regeneration-capable for Slice 2e.
ADDON_BULKY_BRAIN_KEYS = (
    "weekly_schedule",         # scheduled week — captured in plan_response
    "week1_schedule",          # duplicate of weekly_schedule
    "bridge_plans",            # bridge steps — rebuilt from dev_age/scoring
    "weekly_slot_allocation",  # scheduling intermediate
    "_gate_report",            # admin-debug only
)


def _trim_ready_addon(entry: Dict[str, Any], focus_key: str) -> None:
    """Slice 2d size optimization — after a module is READY, slim the stored add-on to
    a lean, regeneration-capable context. Mutates `entry` in place.

    Strategy: KEEP brain_state but drop only the bulky, regenerable keys
    (ADDON_BULKY_BRAIN_KEYS). The retained brain_state (child, qna, dev_age,
    concern_profile, safety_profile, selected_domain_keys, family_guidance_floor,
    activity_banks) powers both Slice-2e regeneration and Slice-2f-2 LLM-free swap.
    The interview's heavy per-band question dicts (interview.band_state) are replaced
    with a lean summary.

    Preserved: brain_state (incl. activity_banks for swap), plan_response,
    plan_internal, dev_age_summary, plan_period, focus_key, focus_label, module_id,
    source, status, generated_at, created_at, updated_at, lean interview summary.
    Removed: weekly_schedule, week1_schedule, bridge_plans, weekly_slot_allocation,
    _gate_report; interview.band_state.
    """
    bs = entry.get("brain_state")
    if isinstance(bs, dict):
        for k in ADDON_BULKY_BRAIN_KEYS:
            bs.pop(k, None)
    iv = entry.get("interview") or {}
    entry["interview"] = {
        "status": "complete",
        "domain_keys": iv.get("domain_keys") or [focus_key],
        "questions_answered_total": iv.get("questions_answered_total", 0),
        "total_questions_estimate": iv.get("total_questions_estimate", 0),
    }


# ── Beta 2.2 Slice 2c: current-week date-aware add-on generation ─────────────

def _addon_module_view(session_id: str, focus_key: str, entry: Dict[str, Any]) -> Dict[str, Any]:
    """Frontend-safe view of one add-on focus module across all states.

    Used by GET /focus/{focus_key} (poll/resume) and as the success payload of
    /generate. NEVER returns brain_state, the raw interview, or plan_internal. The
    full add-on plan (plan_response, with provenance) is returned ONLY here — not in
    the /session views, which carry just {focus_key, label, status}.
    """
    status = entry.get("status", "")
    view: Dict[str, Any] = {
        "session_id": session_id,
        "focus_key": focus_key,
        "focus_label": entry.get("focus_label", FOCUS_LABELS.get(focus_key, focus_key)),
        "module_id": entry.get("module_id", ""),
        "source": "addon",
        "status": status,
    }
    if status == "interviewing":
        view["current_question"] = get_current_question(entry.get("interview") or {})
        view["total_questions_estimate"] = (entry.get("interview") or {}).get(
            "total_questions_estimate", 0
        )
        view["ready_for_generate"] = False
    elif status == "interview_complete":
        view["current_question"] = None
        view["total_questions_estimate"] = (entry.get("interview") or {}).get(
            "total_questions_estimate", 0
        )
        view["ready_for_generate"] = True
    elif status == "generating":
        view["ready_for_generate"] = False
    elif status == "ready":
        # Resolve the stored plan_response through the add-on customization overlay
        # (Slice 2f-1). Identity-safe: an uncustomized module returns the stored
        # plan_response unchanged. The stored plan_response is never mutated.
        overlay = entry.get("customizations")
        view["plan_period"] = entry.get("plan_period") or {}
        view["plan"] = resolve_plan_response(entry.get("plan_response") or {}, overlay)
        view["dev_age_summary"] = entry.get("dev_age_summary") or {}
        view["generated_at"] = entry.get("generated_at", "")
        view["plan_customization_summary"] = overlay_summary(overlay, entry.get("module_id"))
        # Genex Brain enrichment signals (additive): on-track ⇒ age-appropriate practice.
        view["on_track"] = bool(entry.get("on_track"))
        view["enrichment_mode"] = bool(entry.get("enrichment_mode"))
        if entry.get("enrichment_message"):
            view["message"] = entry["enrichment_message"]
        view["ready_for_generate"] = False
    elif status == "error":
        view["error"] = entry.get("error", "")
        view["ready_for_generate"] = True  # retryable — re-call /generate
    return view


@app.post(
    "/api/v1/session/{session_id}/focus/{focus_key}/generate",
    tags=["session"],
)
async def session_focus_generate(
    session_id: str,
    focus_key: str,
    auth: Annotated[AuthUser, Depends(require_auth)],
):
    """
    Generate the date-aware add-on activity module for a completed focus intake.

    Builds a single-domain plan for `focus_key` from that focus's separate, completed
    add-on brain_state, anchored to the CURRENT week and exposing today→Sunday only.
    The module is stored under doc["added_focus"][focus_key] (status "ready") and is
    the ONLY place this writes — doc["plans"], current_plan_id, and the primary
    plan_response/plan_internal are never touched. Every add-on card carries additive
    provenance (source="addon", focus_key, focus_label, module_id, plan_period_id).

    Idempotency / state (Slice 2d hardened):
      ready                       → returns the cached module, no regeneration.
      interviewing                → 409 focus_intake_not_complete.
      generating (fresh)          → 409 focus_already_generating (no duplicate work).
      generating (stale > 15 min) → recovers: re-generates safely.
      interview_complete | error  → generates (error is retryable).

    Guards: 404 unknown_focus / focus_not_started · 409 focus_is_primary.
    On generation failure the module is marked status="error" (retry by re-calling).
    """
    doc = _require_session(auth.uid, session_id)

    if focus_key not in FOCUS_LABELS:
        raise HTTPException(status_code=404, detail="unknown_focus")

    fb = doc.get("focus") or {}
    if focus_key == fb.get("primary_focus_key"):
        raise HTTPException(status_code=409, detail="focus_is_primary")

    entry = (doc.get("added_focus") or {}).get(focus_key)
    if not entry:
        raise HTTPException(status_code=404, detail="focus_not_started")

    status = entry.get("status")
    if status == "ready":
        return _addon_module_view(session_id, focus_key, entry)  # cached, idempotent
    if status == "interviewing":
        raise HTTPException(status_code=409, detail="focus_intake_not_complete")
    if status == "generating" and not _is_generation_stale(entry):
        # A generation is genuinely in flight — do not duplicate work.
        raise HTTPException(status_code=409, detail="focus_already_generating")
    # Proceed for: interview_complete, error (retry), or a STALE generating (recover).

    # Mark generating + persist first, so concurrent polls/calls see it and do not
    # duplicate generation. generation_started_at anchors stale detection.
    now_start = datetime.now(timezone.utc).isoformat()
    entry["status"] = "generating"
    entry["generation_started_at"] = now_start
    entry["updated_at"] = now_start
    entry.pop("error", None)
    entry.pop("error_at", None)
    try:
        store_save(auth.uid, session_id, doc)
    except SessionSaveError as exc:
        raise HTTPException(status_code=500, detail=f"Failed to save session: {exc}")

    try:
        addon_brain = entry["brain_state"]
        timezone_str = doc.get("timezone") or "UTC"
        plan_period = compute_plan_period(timezone_str)  # today→Sunday, current week

        # enrichment_focus: if this added focus is on-track (no gap), still produce
        # age-appropriate practice activities from its bank (Genex Brain rule).
        addon_brain, _ = run_plan_pipeline(
            brain_state=addon_brain, admin_debug=False, enrichment_focus=focus_key,
        )
        weekly_schedule = addon_brain.get("weekly_schedule", {})

        plan_response = adapt_weekly_plan(
            session_id=session_id,
            age_in_months=doc["age_in_months"],
            daily_time_minutes=doc["daily_time_minutes"],
            weekly_schedule=weekly_schedule,
            plan_period=plan_period,
        )
        apply_addon_provenance(
            plan_response,
            focus_key=focus_key,
            focus_label=entry.get("focus_label", FOCUS_LABELS[focus_key]),
            module_id=entry["module_id"],
            plan_period=plan_period,
        )
        plan_internal = build_plan_internal(
            session_id=session_id,
            brain_state=addon_brain,
            weekly_schedule=weekly_schedule,
            plan_period=plan_period,
            daily_time_minutes=doc["daily_time_minutes"],
        )
        dev_age = addon_brain.get("dev_age") or {}
        dev_age_months = dev_age.get(focus_key)
        chrono = (addon_brain.get("child") or {}).get("chronological_months")
        dev_age_summary = {
            "focus_key": focus_key,
            "dev_age_months": dev_age_months,
            "chronological_months": chrono,
            "by_domain": dev_age,
        }
        # On-track ⇒ the module is age-appropriate practice/enrichment (no gap).
        on_track = (
            dev_age_months is not None and chrono is not None
            and dev_age_months >= chrono
        )
        focus_label = entry.get("focus_label", FOCUS_LABELS[focus_key])
        enrichment_message = (
            f"Great news — based on your answers, {focus_label} looks on track right now. "
            "We'll still add age-appropriate activities so you can keep supporting this area at home."
        ) if on_track else ""
    except Exception as exc:
        entry["status"] = "error"
        entry["error"] = str(exc)
        entry["error_at"] = datetime.now(timezone.utc).isoformat()
        try:
            store_save(auth.uid, session_id, doc)
        except SessionSaveError:
            pass
        raise HTTPException(status_code=500, detail=f"Add-on generation failed: {exc}")

    now_iso = datetime.now(timezone.utc).isoformat()
    entry["brain_state"] = addon_brain
    entry["status"] = "ready"
    entry["source"] = "addon"
    entry["plan_period"] = plan_period
    entry["plan_response"] = plan_response
    entry["plan_internal"] = plan_internal
    entry["dev_age_summary"] = dev_age_summary
    entry["on_track"] = on_track
    entry["enrichment_mode"] = on_track   # on-track add-on ⇒ enrichment activities
    entry["enrichment_message"] = enrichment_message
    entry["generated_at"] = now_iso
    entry["updated_at"] = now_iso
    entry.pop("generation_started_at", None)
    # Slice 2d: slim to a lean, regeneration-capable context — drop only the bulky,
    # regenerable brain_state keys + question bands. Everything GET /focus, the cached
    # ready response, reports, and Slice-2e future-week generation need is retained.
    _trim_ready_addon(entry, focus_key)

    try:
        store_save(auth.uid, session_id, doc)
    except SessionSaveError as exc:
        raise HTTPException(status_code=500, detail=f"Module generated but failed to save: {exc}")

    return _addon_module_view(session_id, focus_key, entry)


@app.get(
    "/api/v1/session/{session_id}/focus/{focus_key}",
    tags=["session"],
)
async def session_focus_get(
    session_id: str,
    focus_key: str,
    auth: Annotated[AuthUser, Depends(require_auth)],
):
    """
    Read one add-on focus module (poll / resume). Returns the current status and, when
    ready, the full date-aware add-on plan (with provenance). Read-only — never starts
    or duplicates generation. States: interviewing | interview_complete | generating |
    ready | error. Guards: 404 unknown_focus / focus_not_started.
    """
    doc = _require_session(auth.uid, session_id)
    if focus_key not in FOCUS_LABELS:
        raise HTTPException(status_code=404, detail="unknown_focus")
    entry = (doc.get("added_focus") or {}).get(focus_key)
    if not entry:
        raise HTTPException(status_code=404, detail="focus_not_started")
    return _addon_module_view(session_id, focus_key, entry)


@app.post(
    "/api/v1/session/{session_id}/focus/{focus_key}/cancel",
    tags=["session"],
)
async def session_focus_cancel(
    session_id: str,
    focus_key: str,
    auth: Annotated[AuthUser, Depends(require_auth)],
):
    """
    Cancel/abandon an UNFINISHED add-on focus before generation, returning it to
    remaining_focus_areas (e.g. the parent closes the intake modal without finishing).

    Removes doc["added_focus"][focus_key] entirely, so the focus is no longer added/
    occupied and reappears in remaining. Never touches the primary plan, doc["plans"],
    or current_plan_id; never generates.

    Cancellable statuses: interviewing, interview_complete, error, and a STALE
    'generating' (> 15 min — an abandoned/crashed generation, same staleness rule as
    /generate recovery).

    Guards / non-cancellable:
      404 unknown_focus            — focus_key is not one of the 4 supported areas
      409 focus_is_primary         — the primary focus cannot be canceled
      409 focus_already_ready      — a generated module exists (removal is a later feature)
      409 focus_already_generating — a generation is genuinely in flight (not stale)
    Idempotent: if no add-on exists for this focus, returns 200 status="canceled"
    (closing a modal twice must not error).
    """
    doc = _require_session(auth.uid, session_id)

    if focus_key not in FOCUS_LABELS:
        raise HTTPException(status_code=404, detail="unknown_focus")

    fb = doc.get("focus") or {}
    if focus_key == fb.get("primary_focus_key"):
        raise HTTPException(status_code=409, detail="focus_is_primary")

    added = doc.get("added_focus") or {}
    entry = added.get(focus_key)

    if entry is not None:
        status = entry.get("status")
        if status == "ready":
            raise HTTPException(status_code=409, detail="focus_already_ready")
        if status == "generating" and not _is_generation_stale(entry):
            raise HTTPException(status_code=409, detail="focus_already_generating")
        # interviewing | interview_complete | error | stale-generating → cancel.
        added.pop(focus_key, None)
        try:
            store_save(auth.uid, session_id, doc)
        except SessionSaveError as exc:
            raise HTTPException(status_code=500, detail=f"Failed to save session: {exc}")
    # else: already absent → idempotent success (no write needed).

    payload = _focus_areas_payload(session_id, doc)
    payload["focus_key"] = focus_key
    payload["status"] = "canceled"
    return payload


# ── Beta 2.2 Slice 2f-1: add-on activity customization (remove / save) ───────

def _require_ready_addon(
    doc: Dict[str, Any], focus_key: str, body: Optional[AddonActivityRequest]
) -> Dict[str, Any]:
    """Guard for add-on activity customization. Returns the ready add-on entry.

    404 unknown_focus      — focus_key is not one of the 4 supported areas
    404 focus_not_started  — no add-on exists for this focus
    409 focus_not_ready    — the add-on has not been generated yet
    409 stale_module       — body.module_id is given and != entry["module_id"]
    """
    if focus_key not in FOCUS_LABELS:
        raise HTTPException(status_code=404, detail="unknown_focus")
    entry = (doc.get("added_focus") or {}).get(focus_key)
    if not entry:
        raise HTTPException(status_code=404, detail="focus_not_started")
    if entry.get("status") != "ready":
        raise HTTPException(status_code=409, detail="focus_not_ready")
    if body is not None and body.module_id and body.module_id != entry.get("module_id"):
        raise HTTPException(status_code=409, detail="stale_module")
    return entry


def _addon_overlay_doc(entry: Dict[str, Any]) -> Tuple[Dict[str, Any], str]:
    """Build a synthetic single-plan (doc, plan_id) view of one ready add-on so the
    existing primary customization helpers (resolve_customization_target,
    swap_suggestions, …) can be reused UNCHANGED. plan_id == the add-on module_id.

    The overlay is the SAME object as entry["customizations"] (by reference) when it
    exists, so reads see live state; mutations go through _ensure_addon_overlay(entry).
    The brain_state carries the retained activity_banks (Slice 2f-2) used for swaps.
    """
    module_id = entry.get("module_id", "")
    return {
        "brain_state": entry.get("brain_state") or {},
        "plans": {module_id: {
            "plan_response": entry.get("plan_response") or {},
            "plan_internal": entry.get("plan_internal") or {},
        }},
        "plan_customizations": {module_id: entry.get("customizations") or empty_overlay()},
        "current_plan_id": module_id,
        # plan_period carries the add-on's timezone; choose_add_day uses it for "today".
        "timezone": (entry.get("plan_period") or {}).get("timezone") or "UTC",
    }, module_id


def _require_addon_target(entry: Dict[str, Any], activity_id: str) -> str:
    """Map a VISIBLE add-on activity id to its canonical overlay key (original id, or
    the source key of a swapped replacement). 404 activity_not_found if it is not a
    current actionable add-on activity. Mirrors the primary _require_customizable_activity.
    """
    addon_doc, module_id = _addon_overlay_doc(entry)
    target = resolve_customization_target(addon_doc, module_id, activity_id)
    if target is None:
        raise HTTPException(status_code=404, detail="activity_not_found")
    return target


def _stamp_addon_card(card: Dict[str, Any], entry: Dict[str, Any], activity_date: str = "") -> Dict[str, Any]:
    """Stamp add-on provenance onto a bank-built card so a swapped/added add-on card
    stays labeled like the rest of the module (source=addon, focus_key, …)."""
    pp = entry.get("plan_period") or {}
    card["source"] = "addon"
    card["focus_key"] = entry.get("focus_key", "")
    card["focus_label"] = entry.get("focus_label", "")
    card["module_id"] = entry.get("module_id", "")
    card["plan_period_id"] = pp.get("plan_id", "")
    card["week_start_date"] = pp.get("week_start_date", "")
    if activity_date:
        card["activity_date"] = activity_date
    return card


def _ensure_addon_overlay(entry: Dict[str, Any]) -> Dict[str, Any]:
    """Return the (mutable) add-on customization overlay, creating an empty one if
    absent. Stored under doc["added_focus"][focus_key]["customizations"] — fully
    separate from the primary doc["plan_customizations"]."""
    cz = entry.get("customizations")
    if not isinstance(cz, dict):
        cz = empty_overlay()
        entry["customizations"] = cz
    else:
        for k, v in empty_overlay().items():
            cz.setdefault(k, v)
    return cz


def _addon_customize_response(
    session_id: str, focus_key: str, entry: Dict[str, Any],
    activity_id: str, target: str, overlay: Dict[str, Any],
) -> Dict[str, Any]:
    return {
        "session_id": session_id,
        "focus_key": focus_key,
        "module_id": entry.get("module_id", ""),
        "activity_id": activity_id,
        "removed": target in (overlay.get("removed_activity_ids") or []),
        "saved_for_later": target in (overlay.get("saved_for_later_activity_ids") or []),
        "plan_customization_summary": overlay_summary(overlay, entry.get("module_id")),
    }


@app.post(
    "/api/v1/session/{session_id}/focus/{focus_key}/activity/{activity_id}/remove",
    tags=["session"],
)
async def session_addon_activity_remove(
    session_id: str,
    focus_key: str,
    activity_id: str,
    auth: Annotated[AuthUser, Depends(require_auth)],
    body: Optional[AddonActivityRequest] = None,
):
    """
    Hide an activity from a READY add-on module's resolved plan (Beta 2.2 Slice 2f-1).

    Overlay-only and LLM-free: adds activity_id to the add-on overlay's
    removed_activity_ids under doc["added_focus"][focus_key]["customizations"]. Never
    mutates entry["plan_response"], doc["plans"], current_plan_id, or the primary
    plan_customizations. Idempotent (no duplicate ids). Only a ready add-on is editable.
    """
    doc = _require_session(auth.uid, session_id)
    entry = _require_ready_addon(doc, focus_key, body)
    target = _require_addon_target(entry, activity_id)

    overlay = _ensure_addon_overlay(entry)
    changed = _add_unique(overlay.setdefault("removed_activity_ids", []), target)

    if changed:
        try:
            store_save(auth.uid, session_id, doc)
        except SessionSaveError as exc:
            raise HTTPException(status_code=500, detail=f"Failed to save customization: {exc}")

    return _addon_customize_response(session_id, focus_key, entry, activity_id, target, overlay)


@app.post(
    "/api/v1/session/{session_id}/focus/{focus_key}/activity/{activity_id}/save-for-later",
    tags=["session"],
)
async def session_addon_activity_save_for_later(
    session_id: str,
    focus_key: str,
    activity_id: str,
    auth: Annotated[AuthUser, Depends(require_auth)],
    body: Optional[AddonActivityRequest] = None,
):
    """
    Save a READY add-on activity for later ("I like this, but not this week").

    Adds activity_id to saved_for_later_activity_ids AND hides it from the current week
    via removed_activity_ids, in the add-on overlay. Overlay-only, LLM-free, idempotent.
    Never mutates entry["plan_response"], doc["plans"], or the primary customizations.
    """
    doc = _require_session(auth.uid, session_id)
    entry = _require_ready_addon(doc, focus_key, body)
    target = _require_addon_target(entry, activity_id)

    overlay = _ensure_addon_overlay(entry)
    a1 = _add_unique(overlay.setdefault("saved_for_later_activity_ids", []), target)
    a2 = _add_unique(overlay.setdefault("removed_activity_ids", []), target)

    if a1 or a2:
        try:
            store_save(auth.uid, session_id, doc)
        except SessionSaveError as exc:
            raise HTTPException(status_code=500, detail=f"Failed to save customization: {exc}")

    return _addon_customize_response(session_id, focus_key, entry, activity_id, target, overlay)


# ── Beta 2.2 Slice 2f-2: add-on activity swap (LLM-free, bank-based) ─────────

@app.get(
    "/api/v1/session/{session_id}/focus/{focus_key}/activity/{activity_id}/swap-suggestions",
    tags=["session"],
)
async def session_addon_activity_swap_suggestions(
    session_id: str,
    focus_key: str,
    activity_id: str,
    auth: Annotated[AuthUser, Depends(require_auth)],
):
    """Return safe replacement suggestions for a READY add-on activity, drawn from the
    add-on's retained per-focus activity bank (no OpenAI). Reuses the primary
    swap_suggestions logic via a synthetic single-plan view of the add-on module."""
    doc = _require_session(auth.uid, session_id)
    entry = _require_ready_addon(doc, focus_key, None)
    _require_addon_target(entry, activity_id)  # 404 if not a visible add-on activity
    addon_doc, module_id = _addon_overlay_doc(entry)
    return {
        "session_id": session_id,
        "focus_key": focus_key,
        "module_id": module_id,
        "activity_id": activity_id,
        "suggestions": swap_suggestions(addon_doc, module_id, activity_id),
    }


@app.post(
    "/api/v1/session/{session_id}/focus/{focus_key}/activity/{activity_id}/swap",
    tags=["session"],
)
async def session_addon_activity_swap(
    session_id: str,
    focus_key: str,
    activity_id: str,
    body: AddonSwapRequest,
    auth: Annotated[AuthUser, Depends(require_auth)],
):
    """Replace a READY add-on activity with a chosen bank suggestion (overlay-only,
    LLM-free). Writes only to the add-on overlay's activity_overrides under
    doc["added_focus"][focus_key]["customizations"]; the stored plan_response,
    doc["plans"], current_plan_id, and the primary customizations are never touched.
    The replacement card keeps add-on provenance (source=addon, focus_key, module_id,
    activity_date). Idempotent for the same suggestion_id; a different suggestion
    replaces the prior override for that activity.
    """
    doc = _require_session(auth.uid, session_id)
    entry = _require_ready_addon(doc, focus_key, body)
    target = _require_addon_target(entry, activity_id)

    match = find_bank_activity_by_suggestion_id(entry.get("brain_state") or {}, body.suggestion_id)
    if match is None:
        raise HTTPException(status_code=404, detail="suggestion_not_found")
    domain, bank_activity = match

    module_id = entry.get("module_id", "")
    card, internal = build_card_from_bank(
        session_id, module_id, key=target, domain=domain,
        bank_activity=bank_activity, source_bank_type="swap",
    )
    # Preserve the day of the activity the parent is looking at, then stamp provenance.
    resolved = resolve_plan_response(entry.get("plan_response") or {}, entry.get("customizations"))
    visible = next(
        (c for d in resolved.get("week", []) for c in d.get("activities", [])
         if c.get("id") == activity_id), {}
    )
    _stamp_addon_card(card, entry, activity_date=visible.get("activity_date", ""))

    overlay = _ensure_addon_overlay(entry)
    overrides = overlay.setdefault("activity_overrides", {})
    prev = overrides.get(target) or {}
    prev_repl_id = (prev.get("replacement_activity") or {}).get("id")

    if prev_repl_id != card["id"]:
        overrides[target] = {
            "mode": "swapped",
            "replacement_activity": card,
            "replacement_internal": internal,
            "created_at": datetime.now(timezone.utc).isoformat(),
            "reason": "parent_request",
        }
        try:
            store_save(auth.uid, session_id, doc)
        except SessionSaveError as exc:
            raise HTTPException(status_code=500, detail=f"Failed to save swap: {exc}")
        replacement_id = card["id"]
    else:
        replacement_id = prev_repl_id  # idempotent — same suggestion already applied

    return {
        "session_id": session_id,
        "focus_key": focus_key,
        "module_id": module_id,
        "activity_id": activity_id,
        "swapped": True,
        "replacement_activity_id": replacement_id,
        "plan_customization_summary": overlay_summary(overlay, module_id),
    }


# ── Beta 2.2 Slice 2f-3: add another activity to an add-on day ───────────────

def _addon_plan_period_days(entry: Dict[str, Any]) -> Dict[str, str]:
    """Map {day_name: activity_date} for the add-on's current plan_period (today→Sunday)."""
    pp = entry.get("plan_period") or {}
    week_start = pp.get("week_start_date", "")
    return {d: activity_date_for_day(week_start, d) for d in pp.get("days_included", [])}


@app.get(
    "/api/v1/session/{session_id}/focus/{focus_key}/activity-suggestions",
    tags=["session"],
)
async def session_addon_activity_add_suggestions(
    session_id: str,
    focus_key: str,
    auth: Annotated[AuthUser, Depends(require_auth)],
    domain: Optional[str] = None,
):
    """Return add-on bank activities not already in the resolved add-on module
    (optionally filtered by domain). Bank-only, no OpenAI. Ready add-on only."""
    doc = _require_session(auth.uid, session_id)
    entry = _require_ready_addon(doc, focus_key, None)
    addon_doc, module_id = _addon_overlay_doc(entry)
    return {
        "session_id": session_id,
        "focus_key": focus_key,
        "module_id": module_id,
        "domain": domain,
        "suggestions": add_suggestions(addon_doc, module_id, domain_filter=domain),
    }


@app.post(
    "/api/v1/session/{session_id}/focus/{focus_key}/activities/add",
    tags=["session"],
)
async def session_addon_activity_add(
    session_id: str,
    focus_key: str,
    body: AddonAddActivityRequest,
    auth: Annotated[AuthUser, Depends(require_auth)],
):
    """Add a recommended bank activity to a day of a READY add-on module (overlay-only,
    LLM-free). Writes only to the add-on overlay's added_activities under
    doc["added_focus"][focus_key]["customizations"]; the stored plan_response,
    doc["plans"], current_plan_id, and the primary customizations are never touched.

    Day/date is constrained to the add-on plan_period (today→Sunday). Provide `day`
    or `activity_date`; both omitted → a day is auto-picked. The added card keeps
    add-on provenance. Day-specific deterministic id → same suggestion on the same day
    is idempotent; the same suggestion on a different day is a separate card.
    """
    doc = _require_session(auth.uid, session_id)
    entry = _require_ready_addon(doc, focus_key, body)

    match = find_bank_activity_by_suggestion_id(entry.get("brain_state") or {}, body.suggestion_id)
    if match is None:
        raise HTTPException(status_code=404, detail="suggestion_not_found")
    domain, bank_activity = match

    # ── Resolve the day within the add-on plan_period (today→Sunday) ──────────
    valid = _addon_plan_period_days(entry)  # {day_name: date}
    req_date = (body.activity_date or "").strip()
    req_day = (body.day or "").strip()
    if req_date:
        day = next((d for d, dt in valid.items() if dt == req_date), None)
        if day is None:
            raise HTTPException(status_code=400, detail={
                "code": "invalid_date",
                "message": "The selected date is not within this add-on's current week.",
                "valid_dates": list(valid.values())})
    elif req_day:
        day = match_plan_day(req_day, list(valid.keys()))
        if day is None:
            raise HTTPException(status_code=400, detail={
                "code": "invalid_day",
                "message": "The selected day is not within this add-on's current week.",
                "valid_days": list(valid.keys())})
    else:
        addon_doc, module_id_ = _addon_overlay_doc(entry)
        day = choose_add_day(addon_doc, module_id_)
        if day not in valid:
            day = next(iter(valid), "")
    activity_date = valid.get(day, "")

    module_id = entry.get("module_id", "")
    card, internal = build_card_from_bank(
        session_id, module_id, key=f"add:{body.suggestion_id}:{day}", domain=domain,
        bank_activity=bank_activity, source_bank_type="parent_added",
    )
    _stamp_addon_card(card, entry, activity_date=activity_date)

    overlay = _ensure_addon_overlay(entry)
    added = overlay.setdefault("added_activities", [])
    existing = next((it for it in added if (it.get("activity") or {}).get("id") == card["id"]), None)

    if existing is None:
        added.append({
            "activity": card,
            "internal": internal,
            "day": day,
            "date": activity_date,
            "created_at": datetime.now(timezone.utc).isoformat(),
        })
        try:
            store_save(auth.uid, session_id, doc)
        except SessionSaveError as exc:
            raise HTTPException(status_code=500, detail=f"Failed to save added activity: {exc}")
    # else: same suggestion + same day already added → idempotent, no change.

    return {
        "session_id": session_id,
        "focus_key": focus_key,
        "module_id": module_id,
        "added": True,
        "activity_id": card["id"],
        "day": day,
        "activity_date": activity_date,
        "plan_customization_summary": overlay_summary(overlay, module_id),
    }


# ===========================================================================
# Parent 2.4 functional baseline (0.5F-A1)
#
# Four routes that make the frozen functional-baseline engine a real product
# path. Before this slice the engine was imported by nothing but its own test,
# so no session ever carried a baseline.
#
# Shape follows the Beta 2.2 add-on focus flow — `/focus/{key}/start`,
# `/answer`, `/cancel` and a GET — because this is the same kind of
# interaction: a short structured intake scoped to one domain, stored under its
# own key, touching neither the primary interview nor `doc["plans"]`.
#
# There is no `/cancel`. The engine's `asked` list is append-only and offers no
# removal, so a cancel would have to delete a parent's answers outright. That
# is a product decision, not a persistence one, and it is out of this slice.
#
# Guards, shared by all four:
#   404 session_not_found / 403 — from `_require_session`, unchanged
#   404 unsupported_baseline_domain — only talking_and_communicating is wired
#   404 baseline_not_started
#   409 baseline_already_finalized
#   409 baseline_not_in_progress
#   422 — Pydantic (unknown field, bad answer) or question-id mismatch
#
# No LLM call, no diagnosis read, no free-text read, and `doc["qna"]` is
# neither read nor written by any of them.
# ===========================================================================


def _baseline_http(exc: Exception) -> HTTPException:
    """Translate a baseline-layer refusal into this API's conventions.

    Kept in one place so the four routes cannot drift into giving the same
    condition two different status codes.
    """
    if isinstance(exc, baseline_api.BaselineDomainUnsupported):
        return HTTPException(status_code=404,
                             detail="unsupported_baseline_domain")
    if isinstance(exc, baseline_api.BaselineNotStarted):
        return HTTPException(status_code=404, detail="baseline_not_started")
    if isinstance(exc, baseline_api.BaselineAlreadyFinalized):
        return HTTPException(status_code=409,
                             detail="baseline_already_finalized")
    if isinstance(exc, baseline_api.BaselineNotInProgress):
        return HTTPException(status_code=409,
                             detail="baseline_not_in_progress")
    if isinstance(exc, baseline_api.BaselineEntryChoiceUnknown):
        return HTTPException(status_code=422, detail="unknown_entry_choice")
    if isinstance(exc, baseline_api.BaselineQuestionMismatch):
        return HTTPException(
            status_code=422,
            detail=(
                f"Unexpected question_id {exc.received!r}. "
                f"Expected {exc.expected!r}. Answers must be submitted "
                f"in order."
            ),
        )
    # A BaselineError from the engine means the engine refused the input.
    # Its message names the field and the allowed vocabulary, never a child.
    if isinstance(exc, baseline_api.BaselineError):
        return HTTPException(status_code=422, detail=str(exc))
    raise exc


@app.get(
    "/api/v1/session/{session_id}/baseline/{domain}/entry-screen",
    tags=["session"],
)
async def session_baseline_entry_screen(
    session_id: str,
    domain: str,
    auth: Annotated[AuthUser, Depends(require_auth)],
):
    """The area's reviewed entry descriptors for the start screen.

    A read, and a pure pass-through of the engine's own `entry_screen`, so a
    client never hard-codes descriptor ids the engine owns. Session ownership
    is still enforced: the descriptor list is not secret, but an endpoint that
    answered for an unowned session would be an existence oracle.
    """
    _require_session(auth.uid, session_id)
    try:
        return baseline_api.entry_screen_for(domain)
    except Exception as exc:
        raise _baseline_http(exc)


@app.post(
    "/api/v1/session/{session_id}/baseline/{domain}/start",
    tags=["session"],
)
async def session_baseline_start(
    session_id: str,
    domain: str,
    body: BaselineStartRequest,
    auth: Annotated[AuthUser, Depends(require_auth)],
):
    """Begin the functional baseline for one domain.

    The entry descriptor says where to START ASKING. It is not an ability
    claim and not an age; the engine moves rung by rung from there on observed
    answers only.

    Idempotent while in progress: calling again returns the current state and
    does NOT restart, because restarting would discard answers the parent
    already gave and `asked` has no partial undo. A finalized baseline is
    refused with 409.
    """
    doc = _require_session(auth.uid, session_id)
    try:
        result, mutated = baseline_api.start(doc, domain, body.entry_choice_id)
    except Exception as exc:
        raise _baseline_http(exc)

    if mutated:
        try:
            store_save(auth.uid, session_id, doc)
        except SessionSaveError as exc:
            raise HTTPException(status_code=500,
                                detail=f"Failed to save session: {exc}")
    return result


@app.post(
    "/api/v1/session/{session_id}/baseline/{domain}/answer",
    tags=["session"],
)
async def session_baseline_answer(
    session_id: str,
    domain: str,
    body: BaselineAnswerRequest,
    auth: Annotated[AuthUser, Depends(require_auth)],
):
    """Record one structured answer against the question the engine asked.

    `question_id` must match the engine's expected next question, exactly as
    `/focus/{key}/answer` requires. That is what makes a retry safe: the
    engine's `record_answer` appends without deduplicating, so a resubmitted
    answer would otherwise be counted twice and move the floor. Once an answer
    lands the expected id changes, so the retry is refused instead.

    Changing an earlier answer is not offered. `asked` is append-only in the
    engine, so an answer for an already-answered rung simply is not the
    expected next question.
    """
    doc = _require_session(auth.uid, session_id)
    try:
        result = baseline_api.answer(doc, domain, body.question_id, body.answer)
    except Exception as exc:
        raise _baseline_http(exc)

    try:
        store_save(auth.uid, session_id, doc)
    except SessionSaveError as exc:
        raise HTTPException(status_code=500,
                            detail=f"Failed to save session: {exc}")
    return result


@app.post(
    "/api/v1/session/{session_id}/baseline/{domain}/finalize",
    tags=["session"],
)
async def session_baseline_finalize(
    session_id: str,
    domain: str,
    auth: Annotated[AuthUser, Depends(require_auth)],
):
    """Resolve the bracket and make the baseline immutable.

    Takes no body: everything it needs is the stored answers. There is nothing
    for a client to supply, and accepting a body would invite a client to think
    it could influence the outcome.

    Idempotent: finalizing twice returns the stored state and rewrites nothing,
    so an immutable record never looks edited.

    Finalizing early is allowed, and the ENGINE decides what the evidence
    supports — with nothing usable it returns UNRESOLVED and no anchor rather
    than a fabricated level. This route does not impose a minimum number of
    answers, because that would be a clinical rule living in the transport.
    """
    doc = _require_session(auth.uid, session_id)
    try:
        result, mutated = baseline_api.finalize_baseline(doc, domain)
    except Exception as exc:
        raise _baseline_http(exc)

    if mutated:
        try:
            store_save(auth.uid, session_id, doc)
        except SessionSaveError as exc:
            raise HTTPException(status_code=500,
                                detail=f"Failed to save session: {exc}")
    return result


@app.get(
    "/api/v1/session/{session_id}/baseline/{domain}",
    tags=["session"],
)
async def session_baseline_get(
    session_id: str,
    domain: str,
    auth: Annotated[AuthUser, Depends(require_auth)],
):
    """The baseline's progress and current question.

    Deliberately WITHOUT `routing_anchor_months`, `demonstrated_months`,
    `not_demonstrated_months` and the track. Those are server-side provenance
    for the later canonical-rung path; a raw anchor number rendered in a parent
    UI would read as a developmental age, which is what that field's own naming
    comment exists to prevent.
    """
    doc = _require_session(auth.uid, session_id)
    try:
        return baseline_api.view(doc, domain)
    except Exception as exc:
        raise _baseline_http(exc)


# ===========================================================================
# Parent -> Pilot baseline projection (0.5F-A2)
#
# A SEPARATE caregiver-authenticated action, deliberately not part of
# finalization. Finalizing a baseline writes durably to the Parent session and
# must never depend on the Pilot being reachable: a family completing their
# calibration cannot be blocked by another system's availability. So the two
# are different routes, and a failed projection leaves the finalized baseline
# exactly as it was.
#
# The browser sends only this request. It never receives, constructs or sees
# the projection payload, the Pilot URL or the service identity token — all
# three live entirely server-side.
#
# Retry-safe: the Pilot keys a projection on
# (source_session_id, domain, source_record_digest) and returns the existing
# one for an identical replay, so the client may retry a 503 with no
# bookkeeping. `projected` in the response says whether this call created it.
# ===========================================================================


@app.post(
    "/api/v1/session/{session_id}/baseline/{domain}/projection",
    tags=["session"],
)
async def session_baseline_projection(
    session_id: str,
    domain: str,
    auth: Annotated[AuthUser, Depends(require_auth)],
):
    """Project this session's FINALIZED baseline to the Pilot.

    Takes no body. Everything it sends is derived server-side from the stored
    finalized record, so there is nothing for a client to supply and no way
    for one to influence what is projected.

    Guards:
      404 session_not_found / 403       — from `_require_session`, unchanged
      404 unsupported_baseline_domain
      404 baseline_not_started
      409 baseline_not_finalized        — projection copies a RESULT
      501 projection_not_configured     — this deployment may not project
      403 projection_pairing_forbidden  — declared pairing is not permitted
      422 projection_rejected           — the Pilot refused it on its merits
      503 projection_unavailable        — retryable; the Pilot MAY already have
                                          stored it (a timeout after commit). An
                                          identical retry is idempotent and returns
                                          the stored projection (created: false)
    """
    doc = _require_session(auth.uid, session_id)

    try:
        record = baseline_api.finalized_record(doc, domain)
    except baseline_api.BaselineNotFinalized:
        raise HTTPException(status_code=409, detail="baseline_not_finalized")
    except Exception as exc:
        raise _baseline_http(exc)

    try:
        result = projection_client.project_baseline(
            source_session_id=session_id, record=record)
    except projection_client.ProjectionPairingForbidden:
        raise HTTPException(status_code=403,
                            detail="projection_pairing_forbidden")
    except projection_client.ProjectionNotConfigured:
        # 501, not 500: the deployment is working exactly as configured, and
        # the configuration says it does not project. An operator reading this
        # needs to know it is a capability gap, not a fault.
        raise HTTPException(status_code=501,
                            detail="projection_not_configured")
    except projection_client.ProjectionRejected:
        raise HTTPException(status_code=422, detail="projection_rejected")
    except projection_client.ProjectionUnavailable:
        raise HTTPException(status_code=503,
                            detail="projection_unavailable")

    # The Parent session is NOT modified. Nothing from the Pilot is written
    # back — the data direction is Parent -> Pilot only, and recording a Pilot
    # id in a Parent session would make Parent's record depend on Pilot state.
    return {
        "domain": baseline_api.require_supported_domain(domain),
        "projected": True,
        "created": result["created"],
        "projection_id": result["projection_id"],
    }


# ===========================================================================
# Parent 2.4 functional baseline v2 (0.6A-1F)
#
# A SEPARATE VERSIONED SURFACE under /api/v2/..., not a change to the v1 routes
# above. Six operations, mirroring v1's six exactly:
#
#   GET  /api/v2/session/{id}/baseline/{domain}/entry-screen
#   POST /api/v2/session/{id}/baseline/{domain}/start
#   POST /api/v2/session/{id}/baseline/{domain}/answer
#   POST /api/v2/session/{id}/baseline/{domain}/finalize
#   GET  /api/v2/session/{id}/baseline/{domain}
#   POST /api/v2/session/{id}/baseline/{domain}/projection
#
# `/api/v2` rather than a `/baseline-v2/` segment because the GENERATION is what
# changed, not the resource: it is the same clinical object assessed under
# repaired rules. A v2-shaped path segment would make the next change a third
# naming convention.
#
# WHY THE PROJECTION IS STILL ITS OWN ROUTE (and not automatic on finalize):
# finalizing writes durably to the Parent session and must never depend on the
# Pilot being reachable. A family completing their calibration cannot be blocked
# by another system's availability, and coupling the two would mean either a
# finalize that fails after it has already committed, or a rollback of a record
# the engine considers immutable. So the two remain different routes and a failed
# projection leaves the finalized baseline exactly as it was.
#
# Guards, shared by all six and IDENTICAL to v1's:
#   404 session_not_found / 403 session_not_owned_by_user — `_require_session`
#   404 unsupported_baseline_domain — only talking_and_communicating is wired
#   404 baseline_not_started
#   409 baseline_already_finalized
#   409 baseline_not_in_progress
#   422 — Pydantic (unknown field, bad answer) or a skill-key mismatch
#
# No LLM call, no diagnosis read, no free-text read, and `doc["qna"]` is neither
# read nor written by any of them. `dev_age` is never written: the engine's
# `attach_to_state_v2` is additive and touches only `functional_baseline_v2`.
# ===========================================================================


def _baseline_v2_http(exc: Exception) -> HTTPException:
    """Translate a v2 baseline refusal into this API's conventions.

    A SEPARATE translator from `_baseline_http`, because the exception types are
    separate — but deliberately the SAME status code for each equivalent
    condition, so a client migrating from v1 to v2 does not have to relearn the
    lifecycle. Kept in one place so the six routes cannot drift into giving one
    condition two different codes.
    """
    if isinstance(exc, baseline_v2_api.BaselineV2DomainUnsupported):
        return HTTPException(status_code=404,
                             detail="unsupported_baseline_domain")
    if isinstance(exc, baseline_v2_api.BaselineV2NotStarted):
        return HTTPException(status_code=404, detail="baseline_not_started")
    if isinstance(exc, baseline_v2_api.BaselineV2AlreadyFinalized):
        return HTTPException(status_code=409,
                             detail="baseline_already_finalized")
    if isinstance(exc, baseline_v2_api.BaselineV2NotInProgress):
        return HTTPException(status_code=409,
                             detail="baseline_not_in_progress")
    if isinstance(exc, baseline_v2_api.BaselineV2EntryChoiceUnknown):
        return HTTPException(status_code=422, detail="unknown_entry_choice")
    if isinstance(exc, projection_gate.ProjectionWithheld):
        # 409, not 422 or 500. Nothing is wrong with the request and nothing is
        # wrong with the service: the stored outcome CONFLICTS with the action
        # asked for, which is exactly what 409 is. It is also not
        # `projection_rejected` (422) — the Pilot never saw it, and never
        # should.
        #
        # The finding travels in the body rather than only the detail string,
        # so a clinician surface can render "a target was identified, but there
        # is no approved pilot content for it" without re-deriving anything.
        # PHI-safe by construction: bands, counts, family identifiers, states.
        return HTTPException(
            status_code=409,
            detail={"error": "projection_withheld",
                    **exc.decision.as_dict()})
    if isinstance(exc, baseline_v2_api.BaselineV2SkillMismatch):
        # Both values are OPAQUE REFERENCES, never canonical keys. The expected
        # one is echoed so a client can recover by answering the right
        # question; it is the reference the client was already served, and a
        # digest carries no month, no subdomain and no milestone text. Echoing
        # the canonical key here — as this did before the reference existed —
        # would have reopened the leak in a 422 body.
        return HTTPException(
            status_code=422,
            detail=(
                f"Unexpected question_ref {exc.received!r}. "
                f"Expected {exc.expected!r}. Answers must be submitted "
                f"in order."
            ),
        )
    # A v2 engine refusal, or a stored-shape refusal from the versioned decoder.
    # Both carry PHI-safe messages by construction: `BaselineV2Error` declares
    # `PHI_SAFE_MESSAGE`, and the engine's `BaselineError` names the field and
    # the allowed vocabulary, never a child.
    if isinstance(exc, (baseline_v2_api.BaselineV2Error,
                        baseline_v2_api.BaselineError)):
        return HTTPException(status_code=422, detail=str(exc))
    raise exc


@app.get(
    "/api/v2/session/{session_id}/baseline/{domain}/entry-screen",
    tags=["session"],
)
async def session_baseline_v2_entry_screen(
    session_id: str,
    domain: str,
    auth: Annotated[AuthUser, Depends(require_auth)],
):
    """The area's reviewed entry descriptors for the v2 start screen.

    The same descriptors v1 serves, because they describe the AREA rather than
    the assessment algorithm: v2 repaired how a band is assessed, not where a
    caregiver says to begin.

    Session ownership is still enforced. The descriptor list is not secret, but
    an endpoint that answered for an unowned session would be an existence
    oracle.
    """
    _require_session(auth.uid, session_id)
    try:
        return baseline_v2_api.entry_screen_for(domain)
    except Exception as exc:
        raise _baseline_v2_http(exc)


@app.post(
    "/api/v2/session/{session_id}/baseline/{domain}/start",
    tags=["session"],
)
async def session_baseline_v2_start(
    session_id: str,
    domain: str,
    body: BaselineV2StartRequest,
    auth: Annotated[AuthUser, Depends(require_auth)],
):
    """Begin the v2 functional baseline for one domain.

    The entry descriptor says where to START ASKING. It is not an ability claim
    and not an age; the engine then assesses every declared-track skill in that
    band before deciding whether to move.

    Idempotent while in progress: calling again returns the current state and
    does NOT restart, because restarting would discard evidence the parent
    already gave. A finalized baseline is refused with 409.
    """
    doc = _require_session(auth.uid, session_id)
    try:
        result, mutated = baseline_v2_api.start(doc, domain,
                                               body.entry_choice_id)
    except Exception as exc:
        raise _baseline_v2_http(exc)

    if mutated:
        try:
            store_save(auth.uid, session_id, doc)
        except SessionSaveError as exc:
            raise HTTPException(status_code=500,
                                detail=f"Failed to save session: {exc}")
    return result


@app.post(
    "/api/v2/session/{session_id}/baseline/{domain}/answer",
    tags=["session"],
)
async def session_baseline_v2_answer(
    session_id: str,
    domain: str,
    body: BaselineV2AnswerRequest,
    auth: Annotated[AuthUser, Depends(require_auth)],
):
    """Record one skill's evidence against the skill the engine asked.

    `question_ref` must match the engine's expected next skill. That is what
    makes a retry safe, and it matters MORE here than in v1: the v2 engine's
    `record_answer_v2` REPLACES evidence for a skill rather than appending, so
    without this guard a late retry could overwrite a corrected answer. Once
    evidence lands the expected key changes, so the stale retry is refused.

    Every sibling in a band is asked before the engine moves. A demonstrated
    skill never carries its siblings with it, and an `unknown` never advances
    the ladder — that is the whole correction v2 exists for.
    """
    doc = _require_session(auth.uid, session_id)
    try:
        result = baseline_v2_api.answer(doc, domain, body.question_ref,
                                       body.answer)
    except Exception as exc:
        raise _baseline_v2_http(exc)

    try:
        store_save(auth.uid, session_id, doc)
    except SessionSaveError as exc:
        raise HTTPException(status_code=500,
                            detail=f"Failed to save session: {exc}")
    return result


@app.post(
    "/api/v2/session/{session_id}/baseline/{domain}/finalize",
    tags=["session"],
)
async def session_baseline_v2_finalize(
    session_id: str,
    domain: str,
    auth: Annotated[AuthUser, Depends(require_auth)],
):
    """Derive the compatibility months from evidence and make the record immutable.

    Takes no body: everything it needs is the stored evidence. Accepting one
    would invite a client to think it could influence the outcome.

    Idempotent: finalizing twice returns the stored state and rewrites nothing,
    so an immutable record never looks edited.

    Finalizing early is allowed, and the ENGINE decides what the evidence
    supports — with nothing usable it returns UNRESOLVED and no anchor rather
    than a fabricated level. An early finalize can leave a band incomplete, and
    that is reported honestly rather than rounded up to mastery.
    """
    doc = _require_session(auth.uid, session_id)
    try:
        result, mutated = baseline_v2_api.finalize_baseline(doc, domain)
    except Exception as exc:
        raise _baseline_v2_http(exc)

    if mutated:
        try:
            store_save(auth.uid, session_id, doc)
        except SessionSaveError as exc:
            raise HTTPException(status_code=500,
                                detail=f"Failed to save session: {exc}")
    return result


@app.get(
    "/api/v2/session/{session_id}/baseline/{domain}",
    tags=["session"],
)
async def session_baseline_v2_get(
    session_id: str,
    domain: str,
    auth: Annotated[AuthUser, Depends(require_auth)],
):
    """The v2 baseline's per-band progress and current question.

    Returns band COUNTS and the two derived booleans — `complete` and
    `mastered`, which v2 exists to keep apart — never the per-skill clinical
    states and never `routing_anchor_months`, `demonstrated_months` or
    `not_demonstrated_months`. Those are server-side provenance for the
    projection path; a raw anchor number in a parent UI would read as a
    developmental age, which is what that field's own naming comment prevents.

    This route WRITES NOTHING, even though the engine's `next_question_v2`
    advances a record when it enters a band. The service computes the question on
    a copy rebuilt from stored state and discards it, so a read can never
    persist a traversal decision.
    """
    doc = _require_session(auth.uid, session_id)
    try:
        return baseline_v2_api.view(doc, domain)
    except Exception as exc:
        raise _baseline_v2_http(exc)


# ===========================================================================
# Parent -> Pilot baseline projection v2 (0.6A-1F / A2 v2)
#
# EXPLICIT, exactly as A2 v1 is, and for the reason stated at the top of this
# section: a finalized Parent baseline must never depend on the Pilot being
# reachable. The chosen semantics, stated plainly:
#
#   1. the Parent baseline is committed by `/finalize` and is immutable
#   2. projection is a SEPARATE authenticated caregiver action
#   3. a projection failure writes nothing to the Parent session
#   4. the Pilot keys on (session, domain, digest), so a retry is idempotent
#   5. the browser holds no Pilot credential and never sees the payload
#
# The browser sends only this request. It never receives, constructs or sees the
# projection body, the Pilot URL or the service identity token — all three live
# entirely server-side.
# ===========================================================================


@app.post(
    "/api/v2/session/{session_id}/baseline/{domain}/projection",
    tags=["session"],
)
async def session_baseline_v2_projection(
    session_id: str,
    domain: str,
    auth: Annotated[AuthUser, Depends(require_auth)],
):
    """Project this session's FINALIZED v2 baseline to the Pilot.

    Takes no body. Everything sent is derived server-side from the stored
    finalized record, so there is nothing for a client to supply and no way for
    one to influence what is projected.

    Guards:
      404 session_not_found / 403       — from `_require_session`, unchanged
      404 unsupported_baseline_domain
      404 baseline_not_started
      409 baseline_not_finalized        — projection copies a RESULT
      409 projection_withheld           — the outcome is real and is NOT
                                          projectable (slice 8): a target was
                                          identified and no approved pilot
                                          content serves it. The body carries
                                          the finding so a clinician surface
                                          can show it.
      501 projection_not_configured     — this deployment may not project v2
      403 projection_pairing_forbidden  — declared pairing is not permitted
      422 projection_rejected           — the Pilot refused it on its merits
      503 projection_unavailable        — retryable; the Pilot MAY already have
                                          stored it (a timeout after commit). An
                                          identical retry is idempotent and returns
                                          the stored projection (created: false)
    """
    doc = _require_session(auth.uid, session_id)

    try:
        record = baseline_v2_api.finalized_record(doc, domain)
        payload = baseline_v2_api.projection_payload(doc, domain)
    except baseline_v2_api.BaselineV2NotFinalized:
        raise HTTPException(status_code=409, detail="baseline_not_finalized")
    except Exception as exc:
        raise _baseline_v2_http(exc)

    try:
        result = projection_v2_client.project_baseline_v2(
            source_session_id=session_id, record=record, payload=payload)
    except projection_v2_client.ProjectionPairingForbidden:
        raise HTTPException(status_code=403,
                            detail="projection_pairing_forbidden")
    except projection_v2_client.ProjectionNotConfigured:
        # 501, not 500: the deployment is working exactly as configured, and the
        # configuration says it does not project v2. An operator reading this
        # needs to know it is a capability gap, not a fault.
        raise HTTPException(status_code=501,
                            detail="projection_not_configured")
    except projection_v2_client.ProjectionRejected:
        raise HTTPException(status_code=422, detail="projection_rejected")
    except projection_v2_client.ProjectionUnavailable:
        raise HTTPException(status_code=503,
                            detail="projection_unavailable")

    # The Parent session is NOT modified. Nothing from the Pilot is written back
    # — the data direction is Parent -> Pilot only, and recording a Pilot id in a
    # Parent session would make Parent's record depend on Pilot state and create
    # a second master for something Parent owns.
    return {
        "domain": baseline_v2_api.require_supported_domain(domain),
        "projected": True,
        "created": result["created"],
        "projection_id": result["projection_id"],
    }


# ===========================================================================
# 0.5F-A3. Parent session -> Pilot canonical child: PHASE A (mint)
#
# The caregiver finishes onboarding in the Parent app and needs the SAME child
# to exist canonically in the Pilot, so a therapist can be invited. Parent and
# Pilot authenticate against different Firebase user directories, so there is
# no shared uid to join on — and federating them is precisely what this design
# refuses to do.
#
# Instead Parent mints a short-lived, single-use CAPABILITY over a session it
# has just proven this caregiver owns. The capability names a SESSION, never a
# person, so no uid crosses in either direction.
#
# This route returns the raw token to the authenticated browser. It is the only
# place the raw token exists outside that browser: nothing persists it, nothing
# logs it, and only its digest is sent to the Pilot.
# ===========================================================================


@app.post(
    "/api/v1/session/{session_id}/pilot-claim",
    tags=["session"],
)
async def session_pilot_claim(
    session_id: str,
    auth: Annotated[AuthUser, Depends(require_auth)],
):
    """Mint a one-time Pilot handoff capability for this Parent session.

    Takes no body. The session comes from the path and is verified against the
    authenticated caregiver by `_require_session`, which 404s on a session that
    does not exist and 403s on one owned by somebody else — so possession of a
    returned token IS proof of ownership at mint time.

    Guards:
      404 session_not_found / 403       - from `_require_session`, unchanged
      501 claim_not_configured          - this deployment may not mint claims
      403 claim_pairing_forbidden       - declared pairing is not permitted
      422 claim_rejected                - the Pilot refused it on its merits
      503 claim_unavailable             - retryable; no token was handed out. The
                                          Pilot MAY already have registered an
                                          unredeemable claim (a timeout after
                                          commit); it expires. A retry mints a new one
    """
    # Ownership proof. This is the whole authorization for the capability, and
    # it happens in Parent's OWN directory where the uid is meaningful.
    _require_session(auth.uid, session_id)

    try:
        result = handoff_client.mint_session_claim(source_session_id=session_id)
    except handoff_client.ClaimPairingForbidden:
        raise HTTPException(status_code=403, detail="claim_pairing_forbidden")
    except handoff_client.ClaimNotConfigured:
        # 501, not 500: the deployment is working exactly as configured, and
        # the configuration says it does not mint claims. An operator reading
        # this needs to know it is a capability gap, not a fault.
        raise HTTPException(status_code=501, detail="claim_not_configured")
    except handoff_client.ClaimRejected:
        raise HTTPException(status_code=422, detail="claim_rejected")
    except handoff_client.ClaimUnavailable:
        raise HTTPException(status_code=503, detail="claim_unavailable")

    # The Parent session is NOT modified. No token, digest or Pilot identifier
    # is written back into it: the data direction is Parent -> Pilot only, and
    # storing the capability would give Parent a replayable copy of a
    # credential it has no reason to keep.
    return {
        "claim_token": result["claim_token"],
        "expires_at": result["expires_at"],
    }
