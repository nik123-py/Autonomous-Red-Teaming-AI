"""Pitfall checklist items 5, 6, 7, 8: the fairness controls actually hold."""

from __future__ import annotations

import io
from pathlib import Path

import pytest
import yaml

from src.config import (CONFIGS, FairnessViolation, load_config, run_metadata,
                        shared_fingerprint)

ARMS = ["A0", "A1", "A2", "A3", "A4"]
SCENARIOS = ["small", "medium"]


def test_all_arms_share_one_fingerprint():
    """Checklist item 7: every arm inherits identical shared settings."""
    for scen in SCENARIOS:
        prints = {arm: shared_fingerprint(load_config(arm, scen)) for arm in ARMS}
        assert len(set(prints.values())) == 1, f"shared settings differ on {scen}: {prints}"


def test_arm_config_cannot_override_shared_setting(tmp_path):
    """The loader must REJECT an arm file that changes a shared key, not merge it."""
    bad = CONFIGS / "arm_zz_test.yaml"
    bad.write_text(
        "arm: ZZ\nknowledge:\n  kind: none\nagent:\n  learning_rate: 0.1\n",
        encoding="utf-8",
    )
    try:
        with pytest.raises(FairnessViolation):
            load_config("ZZ_test", "small")
    finally:
        bad.unlink()


def test_seed_sets_are_disjoint():
    """Checklist item 5: tuning, final and evaluation seeds are three separate sets."""
    cfg = load_config("A0", "small")
    s = cfg["seeds"]
    tuning, final, ev = set(s["tuning"]), set(s["final"]), set(s["eval"])
    assert not (tuning & final), f"tuning and final seeds overlap: {tuning & final}"
    assert not (tuning & ev), f"tuning and eval seeds overlap: {tuning & ev}"
    assert not (final & ev), f"final and eval seeds overlap: {final & ev}"
    assert len(final) >= 10, "guide section 6 requires at least 10 seeds per condition"


def test_threshold_and_budget_are_committed():
    """Checklist item 6: both live in a config file, not on the command line.

    The success threshold is shared, so it sits in base.yaml. The step budget and episode
    limit are per-scenario (a 16-host network needs a longer episode than an 8-host one),
    so they sit in the scenario files -- still committed, still identical across arms.
    """
    base = yaml.safe_load((CONFIGS / "base.yaml").read_text(encoding="utf-8"))
    assert "success_threshold" in base["eval"]
    assert 0.0 < base["eval"]["success_threshold"] <= 1.0

    for scen in SCENARIOS:
        raw = yaml.safe_load((CONFIGS / f"scenario_{scen}.yaml").read_text(encoding="utf-8"))
        assert "total_env_steps" in raw["budget"], scen
        assert "eval_every_steps" in raw["budget"], scen
        assert "episode_step_limit" in raw["env"], scen
        merged = load_config("A0", scen)
        assert merged["budget"]["total_env_steps"] > 0
        assert merged["env"]["episode_step_limit"] > 0


def test_every_run_records_provenance():
    """Checklist item 8: config, library versions and git commit are all recorded."""
    cfg = load_config("A1", "small")
    meta = run_metadata(cfg, seed=3, seed_set="final")
    assert meta["git_commit"] and meta["git_commit"] != ""
    for lib in ("torch", "numpy", "nasim", "gymnasium"):
        assert meta["libraries"][lib] not in ("", "missing"), f"{lib} version not recorded"
    assert meta["config"]["arm"] == "A1"
    assert meta["shared_fingerprint"]


def test_only_knowledge_block_differs_between_arms():
    """The strongest form of the fairness check: diff the merged configs."""
    base = load_config("A0", "small")
    for arm in ARMS[1:]:
        other = load_config(arm, "small")
        diff = {k for k in set(base) | set(other) if base.get(k) != other.get(k)}
        assert diff <= {"arm", "knowledge"}, f"{arm} differs from A0 beyond knowledge: {diff}"


def test_evaluation_seeds_identical_across_arms():
    """Checklist/section 5: the same evaluation episodes score every condition."""
    from src.runner import eval_episode_seeds
    ref = eval_episode_seeds(load_config("A0", "small"))
    for arm in ARMS[1:]:
        assert eval_episode_seeds(load_config(arm, "small")) == ref, arm
    assert len(ref) == load_config("A0", "small")["eval"]["episodes"]
