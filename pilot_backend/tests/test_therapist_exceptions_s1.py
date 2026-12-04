"""Therapist exception / safety workflow — Slice 1.

Dependency-pure, over the SAME `Recal` world the P0-B2a suite uses: the real
reviewed bank, the real five-node ladder artifact, real F-B v2 generation and
verbatim approval, the real Week 1 / adaptive release path and the real
caregiver observation path. A NEW fictional child per test.
"""

from __future__ import annotations

import pytest

from pilot_backend.integration.week_one_release import ClinicalBoundaryRefused

from .test_p0b2a_developmental_recalibration import W2, Recal


# ===========================================================================
# 0. The hazard this slice closes, pinned BEFORE the fix
# ===========================================================================


def test_hazard_a_mid_plan_goal_revision_stalls_the_next_adaptive_week(
        monkeypatch):
    """At 888188d a clinician may revise an allocated goal after Week 1 is
    released. The revision moves the goal's version, and the next adaptive
    release then refuses on the goal-invariant proof — the family gets no new
    week until the plan is renewed. Unplaced (P0-B1) plans are affected too."""
    r = Recal(monkeypatch)
    r.goals.revise_goal(
        r.provider, r.goal.ref,
        "Help {child} use new words during play.", reason="clinician update")
    with pytest.raises(ClinicalBoundaryRefused):
        r.release(W2)
