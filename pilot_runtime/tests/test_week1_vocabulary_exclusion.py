"""Pre-Pilot Week 1 content fix: two next-step cards leave the single-word pool.

"Paint Choice Words" and "Two-Word Choice Game" are two-word activities that
the approved `expressive_word` bucket reuse placed in the SINGLE-word pool
(Bridge 1 / Bridge 2). Selection is deterministic by content digest, so the
first stood in EVERY Week 1 at those steps, and the second was next in line.
They are excluded by template id (`BUCKET_REUSE_EXCLUDED`), recorded in the
artifact's provenance.

These tests pin, over the real release path:
  * Week 1 at Bridge 2, capacity 3 — exactly the three expected cards;
  * no two-word success criterion anywhere in the single-word pool;
  * the envelope identity (`ladder_ref`, node refs) is unchanged, so a
    placement made with the DEPLOYED ladder still releases;
  * a world whose Week 1 was released with the PREVIOUS bank (a removed card
    in it) still releases an adaptive Week 2 — the staging worlds' state.
"""

from __future__ import annotations

import json
import re
import shutil
from pathlib import Path

import pytest

from pilot_backend.domain.adaptation_decision import (
    ActivityAdaptationDecision,
    AdaptationBranch,
    DecisionReason,
)
from pilot_backend.domain.observation import AttemptOutcome
from pilot_backend.integration.adaptive_week import (
    AdaptiveSelectionRefused,
    select_week_templates,
)
from pilot_backend.integration.week_one_release import WeekOneReleaseService
from pilot_backend.tests import test_p0b2a_developmental_recalibration as recal_mod
from pilot_backend.tests.test_p0b2a_developmental_recalibration import (
    CAPACITY,
    W2,
    Recal,
)
from pilot_runtime.integration import activity_bank_generator as bank_gen
from pilot_runtime.integration import developmental_ladder_generator as ladder_gen
from pilot_runtime.integration.static_activity_bank import StaticActivityBank
from pilot_runtime.integration.static_developmental_ladder import (
    load_developmental_ladder,
)

REPO = Path(__file__).resolve().parents[2]
EXCLUDED = {"atpl1:13a4fd9b1e557d877381cc41fed5098c": "Paint Choice Words",
            "atpl1:5e054d694dcf6b0e700951eb4c2ebe8d": "Two-Word Choice Game"}
#: What the deployed Pilot (da9eaea) carries — placements on staging hold it.
DEPLOYED_LADDER_REF = "ldr1:b55ffcff182180a486a6a93aeff03691"
DEPLOYED_BANK_DIGEST = "1c0c3a8607f24cbc71b3fd9aff2bf1b114a4e6c82b86278bb63ed7f72da42f40"
DEPLOYED_LADDER_DIGEST = "67ba95ebce0f27e644e4511cc9342e96b739052a1120187ec9836879aab521b2"
TWO_WORD = re.compile(r"two[- ]word|two words|word combination|\bplus\b", re.I)


def _week_titles(outcome):
    return [a["title"] for d in outcome.parent_week["days"] for a in d["activities"]]


def test_week_one_at_bridge_2_is_the_three_single_word_cards(monkeypatch):
    r = Recal(monkeypatch, start="step_3")
    assert _week_titles(r.week_one) == [
        "Pick Your Toy", "More Please Routine", "Snack Choice Words"]


def test_the_excluded_cards_are_gone_and_recorded():
    bank = json.loads((REPO / bank_gen.ARTIFACT_RELPATH).read_text())
    ladder = json.loads((REPO / ladder_gen.ARTIFACT_RELPATH).read_text())
    assert not set(EXCLUDED) & set(bank["templates"])
    for node in ladder["nodes"]:
        assert not set(EXCLUDED) & set(node["pool_template_ids"])
    recorded = bank["provenance"]["bucket_reuse_excluded"]
    assert {k: v["title"] for k, v in recorded.items()} == EXCLUDED
    assert all("two-word / next-step" in v["reason"] for v in recorded.values())
    retired = bank["retired_templates"]
    assert {k: v["title"] for k, v in retired.items()} == EXCLUDED
    assert all(v["theme"].strip() for v in retired.values())
    assert bank["population"]["by_family"]["expressive_vocabulary_growth"] == 10


def test_no_two_word_success_criterion_in_the_single_word_pool():
    ladder = recal_mod.LADDER
    bank = json.loads((REPO / bank_gen.ARTIFACT_RELPATH).read_text())["templates"]
    for step in ("step_2", "step_3"):
        pool = ladder.by_step_key(step).pool_template_ids
        assert len(pool) == 10, step
        offenders = [bank[t]["title"] for t in pool
                     if TWO_WORD.search(bank[t]["success_criteria"])]
        assert offenders == [], (step, offenders)


def test_the_envelope_identity_is_unchanged():
    ladder = json.loads((REPO / ladder_gen.ARTIFACT_RELPATH).read_text())
    assert ladder["ladder_ref"] == DEPLOYED_LADDER_REF
    assert recal_mod.LADDER.ladder_ref == DEPLOYED_LADDER_REF
    assert len(ladder["enabled_transitions"]) == 2


@pytest.fixture(scope="module")
def previous_artifacts(tmp_path_factory):
    """The DEPLOYED bank and ladder, rebuilt from source with the exclusion
    switched off — pinned to the deployed digests, so this is the real former
    state rather than an approximation."""
    root = tmp_path_factory.mktemp("previous")
    patch = pytest.MonkeyPatch()
    patch.setattr(bank_gen, "BUCKET_REUSE_EXCLUDED", {})
    try:
        old_bank = bank_gen.build_artifact()
    finally:
        patch.undo()
    # The deployed artifact predates both new keys.
    old_bank["provenance"].pop("bucket_reuse_excluded")
    assert old_bank.pop("retired_templates") == {}
    old_bank["artifact_digest"] = bank_gen.artifact_digest(old_bank)
    assert old_bank["artifact_digest"] == DEPLOYED_BANK_DIGEST
    data = root / "pilot_runtime" / "data"
    data.mkdir(parents=True)
    (data / Path(bank_gen.ARTIFACT_RELPATH).name).write_text(bank_gen.render(old_bank))
    shutil.copy(REPO / ladder_gen.RUNG_TABLE_RELPATH, data / Path(ladder_gen.RUNG_TABLE_RELPATH).name)
    old_ladder = ladder_gen.build_artifact(parent_root=REPO / "genex-parent",
                                           repo_root=root)
    assert old_ladder["artifact_digest"] == DEPLOYED_LADDER_DIGEST
    assert old_ladder["ladder_ref"] == DEPLOYED_LADDER_REF
    (data / Path(ladder_gen.ARTIFACT_RELPATH).name).write_text(ladder_gen.render(old_ladder))
    bank = StaticActivityBank(data / Path(bank_gen.ARTIFACT_RELPATH).name)
    return bank, load_developmental_ladder(
        data / Path(ladder_gen.ARTIFACT_RELPATH).name, activity_bank=bank)


def test_a_week_one_from_the_previous_bank_still_releases_an_adaptive_week_two(
        monkeypatch, previous_artifacts):
    old_bank, old_ladder = previous_artifacts
    monkeypatch.setattr(recal_mod, "BANK", old_bank)
    r = Recal(monkeypatch, start="step_3", ladder=old_ladder)  # placed + Week 1, OLD bank
    week_one = _week_titles(r.week_one)
    assert week_one[0] == "Paint Choice Words", "the staging worlds' Week 1"
    assert r.placement.ladder_ref == DEPLOYED_LADDER_REF

    week_one_snapshots = [d for _i, d in r.repos.store.list_all(
        "pilot_weekly_plan_snapshots") if d["cycle_id"] == r.week_one.cycle_id]
    # The Pilot is redeployed with the NEW bank and ladder.
    new_bank, new_ladder = StaticActivityBank(), recal_mod.LADDER
    r.service = WeekOneReleaseService(
        repos=r.repos, goals=r.goals, plans=r.plans, weekly=r.weekly,
        activity_bank=new_bank, now=r.clock, ladder=new_ladder)
    # Repeated disengagement on the card that no longer exists in the bank.
    r.twice(r.week_one, title="Paint Choice Words",
            outcome_kind=AttemptOutcome.DIDNT_WANT_TO_TRY)
    w2 = r.release(W2)
    titles = _week_titles(w2)
    assert len(titles) == CAPACITY
    assert not set(titles) & set(EXCLUDED.values()), titles
    new_pool = set(new_ladder.by_step_key("step_3").pool_template_ids)
    snapshot = [d for _i, d in r.repos.store.list_all("pilot_weekly_plan_snapshots")
                if d["cycle_id"] == w2.cycle_id][0]
    used = {a["activity_template_id"]
            for a in json.loads(snapshot["resolved_plan_document"])["activities"]}
    assert used <= new_pool
    # Week 1 history is untouched: still exactly the released three, and its
    # frozen snapshot is byte-identical.
    assert _week_titles(r.week_one) == week_one
    assert [d for _i, d in r.repos.store.list_all("pilot_weekly_plan_snapshots")
            if d["cycle_id"] == r.week_one.cycle_id] == week_one_snapshots
    # An identical Week 2 retry is a no-op (idempotent release).
    assert r.release(W2).created is False


def test_a_released_snapshot_can_never_be_captured_again(monkeypatch):
    from pilot_backend.domain.source_link import SourceSystem
    from pilot_backend.weekly.errors import WeeklyConflict

    r = Recal(monkeypatch, start="step_3")
    before = [d for _i, d in r.repos.store.list_all("pilot_weekly_plan_snapshots")]
    with pytest.raises(WeeklyConflict):
        r.weekly.capture_snapshot(r.provider, r.week_one.cycle_id,
                                  SourceSystem.PARENT, "second-capture",
                                  {"week": 1, "items": []})
    assert [d for _i, d in r.repos.store.list_all("pilot_weekly_plan_snapshots")] \
        == before


# ---------------------------------------------------------------------------
# Retired templates: historical metadata only
# ---------------------------------------------------------------------------

PAINT, TWO_WORD_GAME = list(EXCLUDED)
#: The preserved positive child chld_ece79a8b's RELEASED Week 2 on staging
#: (read-only), exactly: no developmental placement, so its pool is every
#: reviewed card of its goal's two families.
PRESERVED_WEEK_2 = ("atpl1:13a4fd9b1e557d877381cc41fed5098c",   # Paint Choice Words
                    "atpl1:166c4e5492dab00d41b9fb4d5162202b",   # Want + Choice
                    "atpl1:2a9316b59bfcfef283cfeeb26a2034f6")   # Pick Your Toy
FAMILIES = ("expressive_vocabulary_growth", "two_word_phrases")


def _decision(ref, branch, reason, signal="didnt_want_to_try"):
    return ActivityAdaptationDecision(
        activity_identity_ref=ref, branch=branch, reason=reason, signal=signal,
        trigger_event_ids=("e1", "e2"), considered_event_ids=("e1", "e2"))


@pytest.fixture()
def live():
    bank = StaticActivityBank()
    return bank, list(bank.templates_for_families(FAMILIES)), bank.retired_template_themes()


def test_neither_excluded_card_can_be_newly_selected(live):
    bank, pool, retired = live
    assert set(retired) == set(EXCLUDED)
    assert not set(EXCLUDED) & {t.activity_template_id for t in pool}
    sel = select_week_templates(decisions=[], previous_template_ids=[],
                                pool=pool, slots=len(pool), retired_themes=retired)
    assert not set(EXCLUDED) & set(sel.selected_template_ids)


def test_the_preserved_child_can_proceed_to_its_next_week(live):
    bank, pool, retired = live
    # Without the retired metadata, its Week 3 would be refused (the defect).
    with pytest.raises(AdaptiveSelectionRefused):
        select_week_templates(decisions=[], previous_template_ids=PRESERVED_WEEK_2,
                              pool=pool, slots=3)
    first = select_week_templates(decisions=[], previous_template_ids=PRESERVED_WEEK_2,
                                  pool=pool, slots=3, retired_themes=retired)
    again = select_week_templates(decisions=[], previous_template_ids=PRESERVED_WEEK_2,
                                  pool=pool, slots=3, retired_themes=retired)
    assert first == again, "deterministic"
    assert len(first.selected_template_ids) == 3
    assert PAINT not in first.selected_template_ids
    assert PAINT not in first.carried_template_ids + first.reused_template_ids
    assert set(first.selected_template_ids) <= {t.activity_template_id for t in pool}


@pytest.mark.parametrize("branch", [AdaptationBranch.NO_CHANGE,
                                    AdaptationBranch.MAINTAIN_VARY])
def test_a_retired_card_is_never_carried_or_reused(live, branch):
    bank, pool, retired = live
    sel = select_week_templates(
        decisions=[_decision(PAINT, branch,
                             DecisionReason.NOT_YET_SUPPORTED_REPEATED_TOO_HARD,
                             signal="too_hard")]
        if branch is AdaptationBranch.NO_CHANGE else [],
        previous_template_ids=[PAINT], pool=pool, slots=3, retired_themes=retired)
    assert PAINT not in sel.selected_template_ids
    assert sel.carried_template_ids == () and sel.reused_template_ids == ()


def test_the_retired_theme_feeds_only_the_change_theme_rule(live):
    """Two-Word Choice Game (retired) and More Please Routine (live) share the
    theme "two-word carrier phrase". Disengaged from the retired card, its
    RECORDED theme keeps the live sibling out — exactly the existing rule."""
    bank, pool, retired = live
    more_please = next(t for t in pool if t.title == "More Please Routine")
    assert retired[TWO_WORD_GAME].casefold() == more_please.theme.casefold()
    changed = select_week_templates(
        decisions=[_decision(TWO_WORD_GAME, AdaptationBranch.CHANGE_THEME,
                             DecisionReason.REPEATED_DISENGAGEMENT)],
        previous_template_ids=[TWO_WORD_GAME], pool=pool, slots=len(pool),
        retired_themes=retired)
    assert changed.excluded_themes == ("two-word carrier phrase",)
    assert more_please.activity_template_id not in changed.selected_template_ids
    assert TWO_WORD_GAME not in changed.selected_template_ids
    # Without a CHANGE_THEME decision the retired theme excludes nothing.
    plain = select_week_templates(
        decisions=[], previous_template_ids=[TWO_WORD_GAME], pool=pool,
        slots=len(pool), retired_themes=retired)
    assert plain.excluded_themes == ()
    assert more_please.activity_template_id in plain.selected_template_ids


def test_a_truly_unknown_template_still_fails_closed(live):
    bank, pool, retired = live
    with pytest.raises(AdaptiveSelectionRefused):
        select_week_templates(decisions=[], previous_template_ids=["atpl1:" + "0" * 32],
                              pool=pool, slots=3, retired_themes=retired)
    with pytest.raises(AdaptiveSelectionRefused):
        select_week_templates(decisions=[],
                              previous_template_ids=[PAINT, "atpl1:" + "f" * 32],
                              pool=pool, slots=3, retired_themes=retired)


def test_the_bank_refuses_a_malformed_retirement(tmp_path):
    body = json.loads((REPO / bank_gen.ARTIFACT_RELPATH).read_text())
    for broken in ({next(iter(body["templates"])): {"theme": "x"}},   # served AND retired
                   {PAINT: {"theme": "  "}}):                          # no theme
        bad = dict(body, retired_templates=broken)
        bad["artifact_digest"] = bank_gen.artifact_digest(bad)
        path = tmp_path / "bank.json"
        path.write_text(bank_gen.render(bad))
        with pytest.raises(Exception):
            StaticActivityBank(path)


def test_reuse_never_reaches_a_retired_card(live):
    """A pool too small to fill the week forces the REUSE path: only live
    cards may be reused, never the retired one."""
    bank, pool, retired = live
    two = sorted(pool, key=lambda t: t.activity_template_id)[:2]
    sel = select_week_templates(decisions=[], previous_template_ids=[PAINT],
                                pool=two, slots=3, retired_themes=retired)
    assert PAINT not in sel.selected_template_ids
    assert sel.reused_template_ids == ()
    assert set(sel.selected_template_ids) == {t.activity_template_id for t in two}


def test_the_preserved_childs_next_week_is_pinned(live):
    """Deterministic by content digest: the preserved positive child's Week 3
    (no feedback-driven decisions) under the patched artifacts."""
    bank, pool, retired = live
    sel = select_week_templates(decisions=[], previous_template_ids=PRESERVED_WEEK_2,
                                pool=pool, slots=3, retired_themes=retired)
    assert sel.selected_template_ids == (
        "atpl1:01cdd9f34e37a62bed4feda4300902a7",   # My Turn
        "atpl1:041794bbb1acb1f86a27ca9460088c2d",   # More Bubbles
        "atpl1:1226e454bd64d869206574bb6ad9851f")   # All Done and Stop
