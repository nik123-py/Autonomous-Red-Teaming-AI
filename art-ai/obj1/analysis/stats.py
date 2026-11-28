"""Objective 1 statistics: omnibus test, pairwise tests with Holm correction, effect
sizes with bootstrap CIs, and IQM with a stratified bootstrap CI.

    python -m analysis.stats --scenario small

Reads  results/<scenario>/runs.csv   (written by analysis.aggregate)
Writes results/<scenario>/stats.json and results/<scenario>/stats.md

Choices, all made because of what the data actually looks like rather than out of habit:

  * Non-parametric throughout. Ten to twenty seeds is far too few to lean on normality,
    and `final_solve_rate` is a bounded proportion that piles up at 0 and 1 -- exactly
    where a t-test misbehaves. Kruskal-Wallis for the omnibus, Mann-Whitney U pairwise.
  * Holm-Bonferroni over the pairwise family, per metric. Holm rather than plain
    Bonferroni because it is uniformly more powerful at the same family-wise error rate,
    and with 6 pairs the difference matters.
  * Cliff's delta as the effect size, with a 10,000-resample percentile bootstrap CI.
    It is the effect size that matches a rank test, it needs no distributional
    assumption, and unlike a p-value it says how big the difference is.
  * IQM (interquartile mean) with a stratified bootstrap, following Agarwal et al.'s
    rliable guidance for small-sample RL: the mean is dragged around by one lucky seed
    and the median throws away half the data.
  * `steps_to_threshold` is CENSORED: a run that never reached the threshold is recorded
    at the full budget, not dropped. Censored values tie at the maximum, which a rank
    test handles correctly, but it makes the statistic conservative -- so the censored
    count travels with every number computed from it, and a comparison where either arm
    is majority-censored is flagged `censoring_dominant`.

alpha = 0.05, two-sided, fixed here before the final runs.
"""

from __future__ import annotations

import argparse
import itertools
import json
from pathlib import Path
from typing import Any, Dict, List, Sequence, Tuple

import numpy as np
import pandas as pd
from scipy import stats

ROOT = Path(__file__).resolve().parent.parent
ALPHA = 0.05
N_BOOT = 10000
BOOT_SEED = 20260101          # fixed, so the CIs are reproducible

# metric -> higher_is_better
METRICS = {
    "final_solve_rate": True,
    "steps_to_threshold": False,
    "final_mean_return": True,
    "learning_curve_auc": True,
    "final_steps_to_goal": False,
}
BASELINE = "A0"


# ---------------------------------------------------------------- point estimates

def iqm(x: Sequence[float]) -> float:
    """Interquartile mean: mean of the middle 50% of the sample."""
    a = np.sort(np.asarray([v for v in x if np.isfinite(v)], dtype=float))
    if a.size == 0:
        return float("nan")
    if a.size < 4:
        return float(np.mean(a))
    lo, hi = int(np.floor(a.size * 0.25)), int(np.ceil(a.size * 0.75))
    return float(np.mean(a[lo:hi]))


def bootstrap_ci(x: Sequence[float], statfn, n_boot: int = N_BOOT,
                 alpha: float = ALPHA, seed: int = BOOT_SEED) -> Tuple[float, float]:
    a = np.asarray([v for v in x if np.isfinite(v)], dtype=float)
    if a.size < 2:
        return (float("nan"), float("nan"))
    rng = np.random.default_rng(seed)
    idx = rng.integers(0, a.size, size=(n_boot, a.size))
    draws = np.array([statfn(a[i]) for i in idx])
    return (float(np.percentile(draws, 100 * alpha / 2)),
            float(np.percentile(draws, 100 * (1 - alpha / 2))))


# ---------------------------------------------------------------- effect size

def cliffs_delta(x: Sequence[float], y: Sequence[float]) -> float:
    """P(X>Y) - P(X<Y). +1 means every x beats every y; 0 means complete overlap."""
    a = np.asarray([v for v in x if np.isfinite(v)], dtype=float)
    b = np.asarray([v for v in y if np.isfinite(v)], dtype=float)
    if a.size == 0 or b.size == 0:
        return float("nan")
    gt = int(np.sum(a[:, None] > b[None, :]))
    lt = int(np.sum(a[:, None] < b[None, :]))
    return (gt - lt) / (a.size * b.size)


def cliffs_delta_ci(x, y, n_boot: int = N_BOOT, alpha: float = ALPHA,
                    seed: int = BOOT_SEED) -> Tuple[float, float]:
    a = np.asarray([v for v in x if np.isfinite(v)], dtype=float)
    b = np.asarray([v for v in y if np.isfinite(v)], dtype=float)
    if a.size < 2 or b.size < 2:
        return (float("nan"), float("nan"))
    rng = np.random.default_rng(seed)
    ia = rng.integers(0, a.size, size=(n_boot, a.size))
    ib = rng.integers(0, b.size, size=(n_boot, b.size))
    draws = np.array([cliffs_delta(a[i], b[j]) for i, j in zip(ia, ib)])
    return (float(np.percentile(draws, 100 * alpha / 2)),
            float(np.percentile(draws, 100 * (1 - alpha / 2))))


def magnitude(d: float) -> str:
    """Romano et al. thresholds, the convention for Cliff's delta."""
    if not np.isfinite(d):
        return "undefined"
    a = abs(d)
    return "negligible" if a < 0.147 else "small" if a < 0.33 else "medium" if a < 0.474 else "large"


# ---------------------------------------------------------------- multiple comparisons

def holm(pvals: Sequence[float]) -> List[float]:
    """Holm-Bonferroni step-down adjusted p-values, order preserved."""
    p = np.asarray(pvals, dtype=float)
    n = p.size
    order = np.argsort(p)
    adj = np.empty(n, dtype=float)
    running = 0.0
    for rank, i in enumerate(order):
        running = max(running, (n - rank) * p[i])
        adj[i] = min(1.0, running)
    return adj.tolist()


# ---------------------------------------------------------------- analysis

def analyse_metric(df: pd.DataFrame, metric: str, higher_better: bool) -> Dict[str, Any]:
    arms = sorted(df["arm"].unique())
    groups = {a: df.loc[df["arm"] == a, metric].to_numpy(dtype=float) for a in arms}
    usable = {a: v[np.isfinite(v)] for a, v in groups.items()}

    desc = {}
    for a in arms:
        v = usable[a]
        lo, hi = bootstrap_ci(v, iqm)
        desc[a] = {
            "n": int(v.size),
            "n_nan": int(groups[a].size - v.size),
            "mean": float(np.mean(v)) if v.size else float("nan"),
            "median": float(np.median(v)) if v.size else float("nan"),
            "iqm": iqm(v),
            "iqm_ci95": [lo, hi],
            "min": float(np.min(v)) if v.size else float("nan"),
            "max": float(np.max(v)) if v.size else float("nan"),
        }
        if metric == "steps_to_threshold":
            sub = df.loc[df["arm"] == a]
            desc[a]["censored"] = int(sub["threshold_censored"].sum())
            desc[a]["censored_frac"] = float(sub["threshold_censored"].mean())

    # --- omnibus ---------------------------------------------------------------
    live = [usable[a] for a in arms if usable[a].size >= 2]
    omnibus: Dict[str, Any] = {"test": "Kruskal-Wallis H", "alpha": ALPHA}
    if len(live) >= 2 and len({tuple(np.round(g, 12)) for g in live}) > 1:
        try:
            H, p = stats.kruskal(*live)
            omnibus.update({"H": float(H), "p": float(p), "significant": bool(p < ALPHA),
                            "k_groups": len(live)})
        except ValueError as e:
            omnibus.update({"H": None, "p": None, "significant": False, "note": str(e)})
    else:
        omnibus.update({"H": None, "p": None, "significant": False,
                        "note": "all arms identical on this metric, or fewer than two "
                                "arms with >=2 usable seeds; no omnibus test possible"})

    # --- all pairs, Holm-corrected --------------------------------------------
    pairs: List[Dict[str, Any]] = []
    for a, b in itertools.combinations(arms, 2):
        xa, xb = usable[a], usable[b]
        rec: Dict[str, Any] = {"arm_a": a, "arm_b": b,
                               "n_a": int(xa.size), "n_b": int(xb.size)}
        if xa.size < 2 or xb.size < 2:
            rec.update({"p_raw": None, "note": "fewer than two usable seeds in one arm"})
            pairs.append(rec)
            continue
        if np.array_equal(np.sort(xa), np.sort(xb)) and np.ptp(np.concatenate([xa, xb])) == 0:
            # Identical constant samples: U is undefined in practice, and there is
            # genuinely no difference to test.
            rec.update({"U": None, "p_raw": 1.0, "delta": 0.0, "delta_ci95": [0.0, 0.0],
                        "magnitude": "negligible",
                        "note": "both arms constant and equal on this metric"})
            pairs.append(rec)
            continue
        U, p = stats.mannwhitneyu(xa, xb, alternative="two-sided")
        d = cliffs_delta(xa, xb)
        lo, hi = cliffs_delta_ci(xa, xb)
        rec.update({"U": float(U), "p_raw": float(p),
                    "delta": d, "delta_ci95": [lo, hi], "magnitude": magnitude(d),
                    "favours": (a if (d > 0) == higher_better else b) if abs(d) > 1e-12 else "neither"})
        if metric == "steps_to_threshold":
            ca = desc[a].get("censored_frac", 0.0)
            cb = desc[b].get("censored_frac", 0.0)
            rec["censoring_dominant"] = bool(ca > 0.5 or cb > 0.5)
            rec["censored_a"], rec["censored_b"] = desc[a].get("censored"), desc[b].get("censored")
        pairs.append(rec)

    live_pairs = [r for r in pairs if r.get("p_raw") is not None]
    if live_pairs:
        adj = holm([r["p_raw"] for r in live_pairs])
        for r, q in zip(live_pairs, adj):
            r["p_holm"] = q
            r["significant"] = bool(q < ALPHA)
    for r in pairs:
        r.setdefault("p_holm", None)
        r.setdefault("significant", False)

    return {"metric": metric, "higher_is_better": higher_better,
            "descriptives": desc, "omnibus": omnibus,
            "pairwise": pairs,
            "pairwise_correction": f"Holm-Bonferroni over {len(live_pairs)} pairs, alpha={ALPHA}",
            "vs_baseline": [r for r in pairs if BASELINE in (r["arm_a"], r["arm_b"])]}


def to_markdown(res: Dict[str, Any], scenario: str) -> str:
    L = [f"# Objective 1 -- statistics, scenario `{scenario}`", "",
         f"Non-parametric throughout. alpha = {ALPHA}, two-sided. Pairwise p-values are "
         f"Holm-Bonferroni corrected within each metric. Effect size is Cliff's delta "
         f"with a {N_BOOT}-resample percentile bootstrap CI. IQM CIs are bootstrapped "
         f"the same way.", ""]
    for metric, block in res["metrics"].items():
        arrow = "higher is better" if block["higher_is_better"] else "lower is better"
        L += [f"## `{metric}` ({arrow})", ""]
        cens = any("censored" in d for d in block["descriptives"].values())
        head = "| arm | n | IQM | 95% CI | median | mean | min | max |"
        sep = "|---|---|---|---|---|---|---|---|"
        if cens:
            head = head + " censored |"
            sep = sep + "---|"
        L += [head, sep]
        for arm, d in block["descriptives"].items():
            row = (f"| {arm} | {d['n']} | {d['iqm']:.3g} | "
                   f"[{d['iqm_ci95'][0]:.3g}, {d['iqm_ci95'][1]:.3g}] | "
                   f"{d['median']:.3g} | {d['mean']:.3g} | {d['min']:.3g} | {d['max']:.3g} |")
            if cens:
                row += f" {d.get('censored', 0)}/{d['n']} |"
            L.append(row)
        o = block["omnibus"]
        L.append("")
        if o.get("p") is None:
            L += [f"Omnibus: not applicable -- {o.get('note', '')}", ""]
        else:
            verdict = "significant" if o["significant"] else "NOT significant"
            L += [f"Omnibus Kruskal-Wallis H({o['k_groups']-1}) = {o['H']:.3f}, "
                  f"p = {o['p']:.4g} -- **{verdict}** at alpha={ALPHA}.", ""]
        L += ["| pair | p (Holm) | significant | Cliff's d | 95% CI | magnitude | favours |",
              "|---|---|---|---|---|---|---|"]
        for r in block["pairwise"]:
            if r.get("p_raw") is None:
                L.append(f"| {r['arm_a']} vs {r['arm_b']} | - | - | - | - | - | "
                         f"{r.get('note', 'not testable')} |")
                continue
            ci = r["delta_ci95"]
            flag = "yes" if r["significant"] else "no"
            note = " (censoring-dominated)" if r.get("censoring_dominant") else ""
            L.append(f"| {r['arm_a']} vs {r['arm_b']} | {r['p_holm']:.4g} | {flag} | "
                     f"{r['delta']:+.3f} | [{ci[0]:+.3f}, {ci[1]:+.3f}] | "
                     f"{r['magnitude']} | {r['favours']}{note} |")
        L.append("")
    return "\n".join(L)


def main() -> None:
    p = argparse.ArgumentParser()
    p.add_argument("--scenario", default="small", choices=["small", "medium"])
    p.add_argument("--results", default=str(ROOT / "results"))
    a = p.parse_args()

    base = Path(a.results) / a.scenario
    df = pd.read_csv(base / "runs.csv")
    out: Dict[str, Any] = {
        "scenario": a.scenario, "alpha": ALPHA, "n_bootstrap": N_BOOT,
        "bootstrap_seed": BOOT_SEED,
        "n_runs": int(len(df)), "arms": sorted(df["arm"].unique().tolist()),
        "seeds_per_arm": {k: int(v) for k, v in df.groupby("arm")["seed"].count().items()},
        "metrics": {m: analyse_metric(df, m, hb) for m, hb in METRICS.items()
                    if m in df.columns},
    }
    (base / "stats.json").write_text(json.dumps(out, indent=2, default=str), encoding="utf-8")
    md = to_markdown(out, a.scenario)
    (base / "stats.md").write_text(md, encoding="utf-8")
    print(md)
    print(f"\n-> {base/'stats.json'}\n-> {base/'stats.md'}")


if __name__ == "__main__":
    main()
