"""The statistics that reach the paper, checked against values worked out by hand.

A wrong Holm correction or a sign-flipped effect size would not crash anything -- it
would just produce a confident, wrong claim. So each estimator is pinned to a case whose
answer is known independently of the implementation.
"""

from __future__ import annotations

import numpy as np
import pandas as pd
import pytest

from analysis.aggregate import audit_sweep
from analysis.stats import (BASELINE, METRICS, analyse_metric, bootstrap_ci,
                            cliffs_delta, cliffs_delta_ci, holm, iqm, magnitude)


# ------------------------------------------------------------------ IQM

def test_iqm_matches_hand_computation():
    # 8 values: the middle 50% is the 3rd..6th, mean 4.5
    assert iqm([1, 2, 3, 4, 5, 6, 7, 8]) == pytest.approx(4.5)


def test_iqm_ignores_an_extreme_seed_where_the_mean_cannot():
    """The reason IQM is used at all: one lucky seed must not move the headline."""
    base = [1, 2, 3, 4, 5, 6, 7, 8]
    spiked = [1, 2, 3, 4, 5, 6, 7, 10_000]
    assert iqm(spiked) == pytest.approx(iqm(base))
    assert np.mean(spiked) > 10 * np.mean(base)


def test_iqm_falls_back_to_the_mean_for_tiny_samples():
    assert iqm([2.0, 4.0, 6.0]) == pytest.approx(4.0)
    assert np.isnan(iqm([]))


def test_iqm_drops_nans_rather_than_propagating_them():
    """`final_steps_to_goal` is NaN for a seed that never reached the goal."""
    assert iqm([1, 2, 3, 4, 5, 6, 7, float("nan")]) == pytest.approx(iqm([1, 2, 3, 4, 5, 6, 7]))


# ------------------------------------------------------------------ Holm

def test_holm_matches_hand_computation():
    # n=4: 4*0.01=0.04 ; 3*0.02=0.06 ; 2*0.03=0.06 ; 1*0.04=0.04 -> running max 0.06
    assert holm([0.01, 0.02, 0.03, 0.04]) == pytest.approx([0.04, 0.06, 0.06, 0.06])


def test_holm_preserves_input_order():
    assert holm([0.04, 0.01]) == pytest.approx([0.04, 0.02])


def test_holm_is_monotone_never_below_raw_and_never_above_one():
    rng = np.random.default_rng(0)
    for _ in range(50):
        p = rng.random(6)
        adj = np.array(holm(p))
        assert np.all(adj >= p - 1e-12), "an adjusted p-value must not be smaller than its raw value"
        assert np.all(adj <= 1.0)
        order = np.argsort(p)
        assert np.all(np.diff(adj[order]) >= -1e-12), "adjusted p-values must be monotone"


def test_holm_is_never_more_conservative_than_bonferroni():
    """Why Holm and not Bonferroni: same FWER, uniformly at least as powerful."""
    p = [0.001, 0.02, 0.03, 0.049]
    assert np.all(np.array(holm(p)) <= np.array(p) * len(p) + 1e-12)


# ------------------------------------------------------------------ Cliff's delta

def test_cliffs_delta_endpoints_and_sign():
    assert cliffs_delta([1, 2, 3], [4, 5, 6]) == pytest.approx(-1.0)
    assert cliffs_delta([4, 5, 6], [1, 2, 3]) == pytest.approx(+1.0)
    assert cliffs_delta([1, 2, 3], [1, 2, 3]) == pytest.approx(0.0)


def test_cliffs_delta_is_antisymmetric():
    x, y = [1, 5, 9, 2], [3, 4, 8]
    assert cliffs_delta(x, y) == pytest.approx(-cliffs_delta(y, x))


def test_cliffs_delta_counts_ties_as_neither():
    # x beats y in 1 of 4 pairs, loses 1, ties 2 -> (1-1)/4 = 0
    assert cliffs_delta([1, 2], [1, 2]) == pytest.approx(0.0)


def test_magnitude_thresholds():
    assert magnitude(0.10) == "negligible"
    assert magnitude(0.20) == "small"
    assert magnitude(0.40) == "medium"
    assert magnitude(0.90) == "large"


def test_bootstrap_cis_are_reproducible_and_bracket_the_estimate():
    x = [1, 2, 3, 4, 5, 6, 7, 8, 9, 10]
    a = bootstrap_ci(x, iqm, n_boot=500)
    b = bootstrap_ci(x, iqm, n_boot=500)
    assert a == b, "a fixed bootstrap seed must give the same CI twice"
    assert a[0] <= iqm(x) <= a[1]
    lo, hi = cliffs_delta_ci([1, 2, 3, 4], [9, 9, 9, 9], n_boot=500)
    assert lo == hi == pytest.approx(-1.0)


# ------------------------------------------------------------------ end-to-end metric block

def _frame(per_arm: dict, metric: str = "final_solve_rate") -> pd.DataFrame:
    rows = []
    for arm, vals in per_arm.items():
        for i, v in enumerate(vals):
            rows.append({"arm": arm, "seed": i, metric: v,
                         "threshold_censored": False})
    return pd.DataFrame(rows)


def test_a_clear_separation_is_reported_as_significant_with_a_large_effect():
    df = _frame({"A0": [0.0] * 10, "A1": [1.0] * 10})
    res = analyse_metric(df, "final_solve_rate", True)
    assert res["omnibus"]["significant"]
    pair = res["pairwise"][0]
    assert pair["p_holm"] < 0.05
    assert pair["delta"] == pytest.approx(-1.0)
    assert pair["magnitude"] == "large"
    assert pair["favours"] == "A1"


def test_identical_arms_are_reported_as_not_significant():
    """Checklist: non-significant results are reported as they are, not massaged."""
    df = _frame({"A0": [0.5] * 10, "A1": [0.5] * 10})
    res = analyse_metric(df, "final_solve_rate", True)
    assert res["omnibus"]["significant"] is False
    pair = res["pairwise"][0]
    assert pair["significant"] is False
    assert pair["delta"] == pytest.approx(0.0)
    assert pair["magnitude"] == "negligible"


def test_favours_respects_the_direction_of_the_metric():
    """Fewer steps to threshold is BETTER, so the lower arm must be the one favoured."""
    df = _frame({"A0": [100] * 8, "A1": [10] * 8}, metric="steps_to_threshold")
    res = analyse_metric(df, "steps_to_threshold", False)
    assert res["pairwise"][0]["favours"] == "A1"
    res_hb = analyse_metric(df, "steps_to_threshold", True)
    assert res_hb["pairwise"][0]["favours"] == "A0"


def test_censoring_is_counted_and_flagged_not_hidden():
    rows = []
    for arm, cens in (("A0", [True] * 9 + [False]), ("A1", [False] * 10)):
        for i, c in enumerate(cens):
            rows.append({"arm": arm, "seed": i,
                         "steps_to_threshold": 150000 if c else 40000,
                         "threshold_censored": c})
    res = analyse_metric(pd.DataFrame(rows), "steps_to_threshold", False)
    assert res["descriptives"]["A0"]["censored"] == 9
    assert res["descriptives"]["A1"]["censored"] == 0
    assert res["pairwise"][0]["censoring_dominant"] is True


def test_every_declared_metric_has_a_direction():
    assert set(METRICS) and all(isinstance(v, bool) for v in METRICS.values())
    assert BASELINE == "A0"


# ------------------------------------------------------------------ the aggregation audit

def _runs_frame(fingerprints: dict) -> pd.DataFrame:
    rows = []
    for arm, fp in fingerprints.items():
        for s in range(3):
            rows.append({"arm": arm, "seed": s, "seed_set": "final",
                         "shared_fingerprint": fp, "threshold_censored": False,
                         "learning_rate": 0.0003, "entropy_coef": 0.01,
                         "tuning_source": "configs/tuned/x.yaml", "git_dirty": False})
    return pd.DataFrame(rows)


def test_audit_aborts_on_a_fingerprint_divergence_and_names_the_setting():
    runs = _runs_frame({"A0": "aaa", "A1": "bbb"})
    configs = {
        "A0/seed_0": {"env": {"episode_step_limit": 150}, "seeds": {"eval": [1, 2]}},
        "A1/seed_0": {"env": {"episode_step_limit": 999}, "seeds": {"eval": [1, 2]}},
    }
    audit = audit_sweep(runs, configs, [], "small")
    assert audit["errors"], "a fingerprint divergence must be a hard error"
    assert any("episode_step_limit" in d for d in audit["fingerprint_divergence"])


def test_audit_passes_a_clean_sweep():
    runs = _runs_frame({"A0": "aaa", "A1": "aaa"})
    configs = {f"{a}/seed_{s}": {"seeds": {"eval": [1, 2]}}
               for a in ("A0", "A1") for s in range(3)}
    audit = audit_sweep(runs, configs, [], "small")
    assert audit["errors"] == []
    assert audit["seeds_per_arm"] == {"A0": 3, "A1": 3}


def test_audit_rejects_reporting_tuning_seeds():
    runs = _runs_frame({"A0": "aaa", "A1": "aaa"})
    runs.loc[runs["arm"] == "A1", "seed_set"] = "tuning"
    configs = {f"{a}/seed_{s}": {"seeds": {"eval": [1, 2]}}
               for a in ("A0", "A1") for s in range(3)}
    audit = audit_sweep(runs, configs, [], "small")
    assert any("seed_set" in e for e in audit["errors"])


def test_audit_errors_when_arms_used_different_evaluation_seeds():
    runs = _runs_frame({"A0": "aaa", "A1": "aaa"})
    configs = {"A0/seed_0": {"seeds": {"eval": [1, 2]}},
               "A1/seed_0": {"seeds": {"eval": [7, 8]}}}
    audit = audit_sweep(runs, configs, [], "small")
    assert any("evaluation seeds" in e for e in audit["errors"])


def test_audit_warns_about_incomplete_runs_rather_than_dropping_them_silently():
    runs = _runs_frame({"A0": "aaa", "A1": "aaa"})
    configs = {f"{a}/seed_{s}": {"seeds": {"eval": [1, 2]}}
               for a in ("A0", "A1") for s in range(3)}
    audit = audit_sweep(runs, configs, ["A1/seed_9"], "small")
    assert any("incomplete" in w for w in audit["warnings"])
    assert audit["incomplete_runs"] == ["A1/seed_9"]


def test_aggregate_excludes_pilot_and_tuning_runs_by_seed_set(tmp_path):
    """Pilot runs live in the same runs/ tree; they must never reach a results table."""
    from analysis.aggregate import collect
    import json as _json
    root = tmp_path / "runs" / "small"
    for arm, seeds, sset in (("A0", [0, 1], "final"), ("A0", [1000], "pilot")):
        for s in seeds:
            d = root / arm / f"seed_{s}"
            d.mkdir(parents=True, exist_ok=True)
            (d / "summary.json").write_text(_json.dumps({
                "arm": arm, "scenario": "small", "seed": s, "steps_to_threshold": 1000,
                "threshold_censored": False, "final_solve_rate": 1.0,
                "final_mean_return": 1.0, "learning_curve_auc": 1.0,
                "final_steps_to_goal": 10.0, "final_invalid_action_rate": 0.0,
                "train_invalid_action_rate": 0.0, "wall_clock_s": 1.0}))
            (d / "config.json").write_text(_json.dumps({
                "seed_set": sset, "shared_fingerprint": "aaa",
                "config": {"agent": {}, "seeds": {"eval": [1]}}}))
    runs, _, audit = collect(tmp_path / "runs", "small")
    assert sorted(runs["seed"].tolist()) == [0, 1]
    assert audit["seed_set"] == "final"
    assert any("pilot" in x for x in audit["excluded_other_seed_sets"])
    assert audit["errors"] == []
