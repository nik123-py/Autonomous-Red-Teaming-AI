"""The per-arm `tuned:` block must not become a hole in the section 5 fairness controls.

Section 6 permits the learning rate and entropy coefficient to be tuned per arm. That
is the ONLY licence granted, and it creates a new way to break the comparison: a
`tuned:` block that quietly carried an episode limit or a different budget would look
innocuous in a diff and invalidate every result. These tests are the guard.
"""

from __future__ import annotations

import json
import os

import pytest
import yaml

from src.config import (CONFIGS, TUNABLE_KEYS, TUNED_DIR, FairnessViolation,
                        divergence_report, load_config, shared_fingerprint)
from src.tune import expand, load_grid

ARMS = ["A0", "A1", "A2", "A3"]
SCENARIOS = ["small", "medium"]


# ------------------------------------------------------------------ the tuned block

def test_tuned_block_rejects_anything_but_the_two_permitted_keys():
    """A tuned file may carry learning_rate and entropy_coef and nothing else."""
    TUNED_DIR.mkdir(parents=True, exist_ok=True)
    path = TUNED_DIR / "A0_small.yaml"
    backup = path.read_text(encoding="utf-8") if path.exists() else None
    try:
        for smuggled in ({"gamma": 0.5}, {"rollout_length": 64},
                         {"episode_step_limit": 999}, {"total_env_steps": 10}):
            payload = {"tuned": {"learning_rate": 0.001, **smuggled}}
            path.write_text(yaml.safe_dump(payload), encoding="utf-8")
            with pytest.raises(FairnessViolation) as e:
                load_config("A0", "small")
            assert list(smuggled)[0] in str(e.value)
    finally:
        path.unlink(missing_ok=True)
        if backup is not None:
            path.write_text(backup, encoding="utf-8")


def test_arm_file_tuned_block_is_checked_too():
    """The same restriction applies when `tuned:` is written into an arm config."""
    bad = CONFIGS / "arm_zz_tuned.yaml"
    bad.write_text("arm: ZZ\nknowledge:\n  kind: none\ntuned:\n  gamma: 0.5\n",
                   encoding="utf-8")
    try:
        with pytest.raises(FairnessViolation):
            load_config("ZZ_tuned", "small")
    finally:
        bad.unlink()


def test_tuning_cannot_introduce_a_new_knowledge_mechanism():
    """Tuning may change a knowledge hyperparameter's value, never add one.

    Without this, a tuned file could switch an arm's knowledge `kind` and silently
    turn A2 into a different experiment.
    """
    path = TUNED_DIR / "A2_small.yaml"
    backup = path.read_text(encoding="utf-8") if path.exists() else None
    try:
        TUNED_DIR.mkdir(parents=True, exist_ok=True)
        path.write_text(yaml.safe_dump(
            {"tuned": {"learning_rate": 0.001},
             "knowledge": {"kind": "action_masking", "brand_new_knob": 7}}),
            encoding="utf-8")
        with pytest.raises(FairnessViolation) as e:
            load_config("A2", "small")
        assert "brand_new_knob" in str(e.value)
    finally:
        path.unlink(missing_ok=True)
        if backup is not None:
            path.write_text(backup, encoding="utf-8")


def test_tuned_knowledge_value_change_is_allowed():
    """A2's lambda is a knowledge hyperparameter, so tuning its VALUE is legitimate."""
    path = TUNED_DIR / "A2_small.yaml"
    backup = path.read_text(encoding="utf-8") if path.exists() else None
    try:
        TUNED_DIR.mkdir(parents=True, exist_ok=True)
        path.write_text(yaml.safe_dump(
            {"tuned": {"learning_rate": 0.001}, "knowledge": {"lambda": 0.5}}),
            encoding="utf-8")
        cfg = load_config("A2", "small")
        assert cfg["knowledge"]["lambda"] == 0.5
        assert cfg["agent"]["learning_rate"] == 0.001
        assert cfg["tuning_applied"]["selected_on_seed_set"] == "tuning"
    finally:
        path.unlink(missing_ok=True)
        if backup is not None:
            path.write_text(backup, encoding="utf-8")


# ------------------------------------------------------------------ fingerprint semantics

def test_differently_tuned_arms_still_share_one_fingerprint():
    """The whole point of confining tuning to two keys.

    Arms tuned to different learning rates must still agree on every other shared
    setting, and `divergence_report` must name the tuned keys and NOTHING else.
    """
    a = load_config("A0", "small")
    b = load_config("A1", "small")
    a["agent"]["learning_rate"] = 0.001
    a["agent"]["entropy_coef"] = 0.02
    b["agent"]["learning_rate"] = 0.0001
    b["agent"]["entropy_coef"] = 0.005
    assert shared_fingerprint(a) == shared_fingerprint(b)
    assert divergence_report(a, b) == []


def test_fingerprint_still_catches_a_real_fairness_break():
    """Excluding the two tuned keys must not blind the fingerprint to everything else."""
    a = load_config("A0", "small")
    for section, key, value in (("env", "episode_step_limit", 999),
                                ("agent", "gamma", 0.5),
                                ("agent", "rollout_length", 64),
                                ("eval", "episodes", 7)):
        b = load_config("A1", "small")
        b[section][key] = value
        assert shared_fingerprint(a) != shared_fingerprint(b), (
            f"fingerprint ignored a change to {section}.{key}")
        assert any(key in d for d in divergence_report(a, b)), (
            f"divergence_report did not name {section}.{key}")


# ------------------------------------------------------------------ runtime overrides

def test_runtime_overrides_are_restricted_to_the_search_space():
    """$OBJ1_OVERRIDES is how the tuning sweep varies settings; it must stay narrow."""
    try:
        for path in ("env.episode_step_limit", "eval.episodes", "eval.success_threshold",
                     "seeds.final", "agent.gamma", "agent.rollout_length"):
            os.environ["OBJ1_OVERRIDES"] = json.dumps({path: 1})
            with pytest.raises(FairnessViolation):
                load_config("A0", "small")
    finally:
        os.environ.pop("OBJ1_OVERRIDES", None)


def test_permitted_runtime_overrides_apply_and_are_recorded():
    try:
        os.environ["OBJ1_OVERRIDES"] = json.dumps(
            {"agent.learning_rate": 0.001, "knowledge.lambda": 0.25,
             "budget.total_env_steps": 2048})
        cfg = load_config("A2", "small")
        assert cfg["agent"]["learning_rate"] == 0.001
        assert cfg["knowledge"]["lambda"] == 0.25
        assert cfg["budget"]["total_env_steps"] == 2048
        # Provenance: a swept run must say so in its own config.json.
        assert "runtime_overrides" in cfg["tuning_applied"]
    finally:
        os.environ.pop("OBJ1_OVERRIDES", None)


# ------------------------------------------------------------------ equal search budget

def test_every_arm_searches_the_same_number_of_configurations():
    """Equal search effort is the section 6 fairness control, so it is asserted."""
    spec = load_grid()
    n = int(spec["n_configs_per_arm"])
    for arm in ARMS:
        assert len(expand(spec["grids"][arm])) == n, \
            f"{arm} searches {len(expand(spec['grids'][arm]))} configs, expected {n}"


def test_tuning_grid_axes_are_only_tunable_or_knowledge_keys():
    """No grid axis may touch the environment, the budget or the evaluation protocol."""
    spec = load_grid()
    for arm, grid in spec["grids"].items():
        for axis in grid:
            leaf = axis.split(".")[-1]
            ok = (axis.startswith("agent.") and leaf in TUNABLE_KEYS) \
                or axis.startswith("knowledge.")
            assert ok, f"{arm}: grid axis '{axis}' is outside the permitted search space"


def test_selection_rule_is_committed_and_uses_tuning_seeds_only():
    """Hyperparameters must never be picked on a seed that gets reported."""
    spec = load_grid()
    sel = spec["selection"]
    assert sel["seed_set"] == "tuning"
    for key in ("metric", "tiebreak", "aggregate"):
        assert sel.get(key), f"selection.{key} must be committed in tuning_grid.yaml"
    cfg = load_config("A0", "small")
    assert not (set(cfg["seeds"]["tuning"]) & set(cfg["seeds"]["final"]))


def test_untuned_arm_is_visible_not_silent():
    """If an arm has no tuned file, every run of it must say so in its metadata."""
    path = TUNED_DIR / "A0_medium.yaml"
    backup = path.read_text(encoding="utf-8") if path.exists() else None
    try:
        path.unlink(missing_ok=True)
        cfg = load_config("A0", "medium")
        assert "base defaults" in cfg["tuning_applied"]["source"]
        assert cfg["tuning_applied"]["selected_on_seed_set"] is None
    finally:
        if backup is not None:
            path.write_text(backup, encoding="utf-8")
