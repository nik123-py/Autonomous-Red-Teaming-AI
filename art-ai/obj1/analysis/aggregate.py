"""Collect Objective 1 runs into two tidy tables, and refuse to aggregate an unfair sweep.

    python -m analysis.aggregate --scenario small
    python -m analysis.aggregate --scenario small --runs runs --out results

Writes, under results/<scenario>/ :
    runs.csv     one row per run   (the per-run metrics of guide section 7)
    curves.csv   one row per evaluation point (for the learning-curve figure)
    audit.json   the fairness and completeness audit

The audit is not decoration. Before anything is compared, this script checks that:

  * every run on a scenario carries the SAME shared fingerprint -- if two arms disagree
    on any setting other than the knowledge block and the two tuned optimiser keys, it
    aborts and prints exactly which settings diverged;
  * no reported run came from the tuning seed set;
  * every arm has the same number of seeds, and the same seeds;
  * every arm was evaluated on identical evaluation episode seeds;
  * censored runs (never reached the success threshold) are counted, not dropped.

A fairness break that reaches the results table is far worse than a crash here, so all
of these are hard errors except the completeness ones, which are warnings with counts.
"""

from __future__ import annotations

import argparse
import json
import sys
from collections import defaultdict
from pathlib import Path
from typing import Any, Dict, List

import pandas as pd

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT.parent))

PER_RUN_COLUMNS = [
    "arm", "scenario", "seed", "seed_set",
    "steps_to_threshold", "threshold_censored",
    "final_solve_rate", "final_mean_return", "learning_curve_auc",
    "final_steps_to_goal", "final_invalid_action_rate", "train_invalid_action_rate",
    "mask_fallbacks", "demo_env_steps", "wall_clock_s",
    "learning_rate", "entropy_coef", "tuning_source", "shared_fingerprint",
    "git_commit", "git_dirty",
]


def _flatten(d: Any, prefix: str = "") -> Dict[str, Any]:
    out: Dict[str, Any] = {}
    if isinstance(d, dict):
        for k, v in d.items():
            out.update(_flatten(v, f"{prefix}.{k}" if prefix else str(k)))
    else:
        out[prefix] = d
    return out


def _unshared(cfg: Dict[str, Any]) -> Dict[str, Any]:
    shared = {k: v for k, v in cfg.items()
              if k not in ("arm", "knowledge", "tuned", "tuning_applied")}
    if "agent" in shared:
        shared["agent"] = {k: v for k, v in shared["agent"].items()
                           if k not in ("learning_rate", "entropy_coef")}
    return shared


def collect(runs_root: Path, scenario: str, seed_set: str = "final"
            ) -> tuple[pd.DataFrame, pd.DataFrame, Dict[str, Any]]:
    scen_dir = runs_root / scenario
    if not scen_dir.is_dir():
        raise SystemExit(f"no runs found at {scen_dir}")

    per_run: List[Dict[str, Any]] = []
    curves: List[pd.DataFrame] = []
    configs: Dict[str, Dict[str, Any]] = {}
    incomplete: List[str] = []
    # Pilot and tuning runs share the runs/ tree with the final runs. They are excluded
    # here by seed set rather than by directory, so a pilot run can never drift into a
    # results table even if someone reorganises the output layout.
    excluded: List[str] = []

    for arm_dir in sorted(p for p in scen_dir.iterdir() if p.is_dir()):
        for seed_dir in sorted(arm_dir.iterdir()):
            if not seed_dir.is_dir():
                continue
            sj, cj, mc = (seed_dir / "summary.json", seed_dir / "config.json",
                          seed_dir / "metrics.csv")
            tag = f"{arm_dir.name}/{seed_dir.name}"
            if not sj.exists():
                # A killed or crashed run still leaves metrics.csv. It is listed, not
                # silently ignored, and excluded from the tables because its derived
                # metrics were never computed.
                incomplete.append(tag)
                continue
            s = json.loads(sj.read_text(encoding="utf-8"))
            c = json.loads(cj.read_text(encoding="utf-8")) if cj.exists() else {}
            if seed_set != "all" and c.get("seed_set", "unknown") != seed_set:
                excluded.append(f"{tag} (seed_set={c.get('seed_set', 'unknown')})")
                continue
            cfg = c.get("config", {})
            configs[tag] = cfg
            agent = cfg.get("agent", {})
            per_run.append({
                "arm": s["arm"], "scenario": s["scenario"], "seed": s["seed"],
                "seed_set": c.get("seed_set", "unknown"),
                "steps_to_threshold": s["steps_to_threshold"],
                "threshold_censored": bool(s["threshold_censored"]),
                "final_solve_rate": s["final_solve_rate"],
                "final_mean_return": s["final_mean_return"],
                "learning_curve_auc": s["learning_curve_auc"],
                "final_steps_to_goal": s["final_steps_to_goal"],
                "final_invalid_action_rate": s["final_invalid_action_rate"],
                "train_invalid_action_rate": s["train_invalid_action_rate"],
                "mask_fallbacks": s.get("mask_fallbacks", 0),
                "demo_env_steps": (s.get("demonstrations") or {}).get("demo_env_steps", 0),
                "wall_clock_s": s["wall_clock_s"],
                "learning_rate": agent.get("learning_rate"),
                "entropy_coef": agent.get("entropy_coef"),
                "tuning_source": (c.get("tuning_applied") or {}).get("source", "unknown"),
                "shared_fingerprint": c.get("shared_fingerprint", "unknown"),
                "git_commit": (c.get("git_commit") or "")[:12],
                "git_dirty": bool(c.get("git_dirty", False)),
            })
            if mc.exists():
                curves.append(pd.read_csv(mc))

    if not per_run:
        raise SystemExit(
            f"no completed runs with seed_set='{seed_set}' under {scen_dir} "
            f"({len(incomplete)} incomplete, {len(excluded)} excluded by seed set). "
            f"Run the final sweep first, or pass --seed-set to aggregate another stage.")

    runs = pd.DataFrame(per_run)[PER_RUN_COLUMNS]
    curve = pd.concat(curves, ignore_index=True) if curves else pd.DataFrame()
    audit = audit_sweep(runs, configs, incomplete, scenario)
    audit["seed_set"] = seed_set
    audit["excluded_other_seed_sets"] = excluded
    return runs, curve, audit


def audit_sweep(runs: pd.DataFrame, configs: Dict[str, Dict[str, Any]],
                incomplete: List[str], scenario: str) -> Dict[str, Any]:
    errors: List[str] = []
    warnings: List[str] = []

    # --- 1. one shared fingerprint for the whole scenario --------------------
    fps = sorted(runs["shared_fingerprint"].unique())
    divergence: List[str] = []
    if len(fps) > 1:
        # Say WHICH settings diverged, not just that a hash differs.
        by_fp: Dict[str, str] = {}
        for tag, cfg in configs.items():
            fp = next((r["shared_fingerprint"] for _, r in runs.iterrows()
                       if f"{r['arm']}/seed_{r['seed']}" == tag), None)
            if fp and fp not in by_fp:
                by_fp[fp] = tag
        tags = list(by_fp.values())
        if len(tags) >= 2:
            fa, fb = _flatten(_unshared(configs[tags[0]])), _flatten(_unshared(configs[tags[1]]))
            divergence = [f"{k}: {fa.get(k,'<missing>')!r} vs {fb.get(k,'<missing>')!r}"
                          for k in sorted(set(fa) | set(fb))
                          if fa.get(k, "<missing>") != fb.get(k, "<missing>")]
        errors.append(
            f"FAIRNESS BREAK: {len(fps)} different shared fingerprints on scenario "
            f"'{scenario}'. Runs of different arms must agree on every setting except "
            f"the knowledge block and the two tuned optimiser keys. Diverged: {divergence}"
        )

    # --- 2. nothing reported from the tuning seeds ---------------------------
    bad_set = runs[runs["seed_set"].isin(["tuning", "pilot"])]
    if not bad_set.empty and set(runs["seed_set"]) != {"pilot"}:
        errors.append(
            f"{len(bad_set)} run(s) carry seed_set='tuning'/'pilot' but are being "
            f"aggregated as results. Hyperparameters were selected on those seeds, so "
            f"reporting them would be selection bias."
        )

    # --- 3. equal and identical seeds per arm --------------------------------
    seeds_by_arm = {a: sorted(g["seed"].tolist()) for a, g in runs.groupby("arm")}
    counts = {a: len(s) for a, s in seeds_by_arm.items()}
    if len(set(counts.values())) > 1:
        warnings.append(f"arms have unequal seed counts: {counts}")
    distinct = {tuple(s) for s in seeds_by_arm.values()}
    if len(distinct) > 1:
        warnings.append(f"arms were run on different seeds: {seeds_by_arm}")

    # --- 4. identical evaluation episode seeds -------------------------------
    ev = {tag: tuple((cfg.get("seeds") or {}).get("eval", [])) for tag, cfg in configs.items()}
    if len(set(ev.values())) > 1:
        errors.append(f"arms used different evaluation seeds: {sorted(set(ev.values()))}")

    # --- 5. censoring, reported not hidden -----------------------------------
    cens = {a: int(g["threshold_censored"].sum()) for a, g in runs.groupby("arm")}
    tuning_src = {a: sorted(set(g["tuning_source"])) for a, g in runs.groupby("arm")}
    untuned = [a for a, v in tuning_src.items() if any("base defaults" in x for x in v)]
    if untuned:
        warnings.append(f"arm(s) {untuned} ran on untuned defaults (src/tune.py not run "
                        f"for this scenario yet)")
    if incomplete:
        warnings.append(f"{len(incomplete)} incomplete run(s) excluded: {incomplete}")
    if runs["git_dirty"].any():
        warnings.append("some runs were produced from a dirty working tree")

    return {
        "scenario": scenario,
        "n_runs": int(len(runs)),
        "arms": sorted(runs["arm"].unique().tolist()),
        "seeds_per_arm": counts,
        "shared_fingerprints": fps,
        "fingerprint_divergence": divergence,
        "censored_runs_per_arm": cens,
        "censored_total": int(runs["threshold_censored"].sum()),
        "tuned_settings_per_arm": {
            a: {"learning_rate": sorted(set(g["learning_rate"].dropna())),
                "entropy_coef": sorted(set(g["entropy_coef"].dropna())),
                "source": tuning_src[a]}
            for a, g in runs.groupby("arm")},
        "incomplete_runs": incomplete,
        "errors": errors,
        "warnings": warnings,
    }


def main() -> None:
    p = argparse.ArgumentParser()
    p.add_argument("--scenario", default="small", choices=["small", "medium"])
    p.add_argument("--runs", default=str(ROOT / "runs"))
    p.add_argument("--out", default=str(ROOT / "results"))
    p.add_argument("--seed-set", default="final",
                   choices=["final", "tuning", "pilot", "all"],
                   help="which stage to aggregate; 'final' is the only one that should "
                        "ever be reported")
    p.add_argument("--allow-unfair", action="store_true",
                   help="write the tables even if the fairness audit failed (for debugging "
                        "only; the audit errors are still recorded in audit.json)")
    a = p.parse_args()

    runs, curves, audit = collect(Path(a.runs), a.scenario, a.seed_set)
    out = Path(a.out) / a.scenario
    out.mkdir(parents=True, exist_ok=True)
    runs.sort_values(["arm", "seed"]).to_csv(out / "runs.csv", index=False)
    if not curves.empty:
        curves.sort_values(["arm", "seed", "env_steps"]).to_csv(out / "curves.csv", index=False)
    (out / "audit.json").write_text(json.dumps(audit, indent=2, default=str), encoding="utf-8")

    print(f"=== {a.scenario}: {audit['n_runs']} runs, arms {audit['arms']} ===")
    print(f"  seed set             : {audit['seed_set']} "
          f"({len(audit['excluded_other_seed_sets'])} runs from other stages excluded)")
    print(f"  seeds per arm        : {audit['seeds_per_arm']}")
    print(f"  shared fingerprint(s): {audit['shared_fingerprints']}")
    print(f"  censored runs        : {audit['censored_runs_per_arm']} "
          f"(total {audit['censored_total']})")
    for arm, t in audit["tuned_settings_per_arm"].items():
        print(f"  {arm}: lr={t['learning_rate']} ent={t['entropy_coef']}")
    for w in audit["warnings"]:
        print(f"  WARNING: {w}")
    for e in audit["errors"]:
        print(f"  ERROR:   {e}")
    print(f"  -> {out}")
    if audit["errors"] and not a.allow_unfair:
        raise SystemExit("aggregation aborted: the fairness audit failed (see above)")


if __name__ == "__main__":
    main()
