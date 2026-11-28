"""Objective 1 tuning stage: an equal-budget grid search, on the TUNING seeds only.

    python -m src.tune --scenario small --workers 12
    python -m src.tune --scenario small --arms A2 --dry-run

Guide section 6, and the resolution of the section 5 / section 6 conflict recorded at the
top of src/config.py:

  * Every arm searches exactly `n_configs_per_arm` configurations (6), on exactly the
    three tuning seeds. Equal search effort is the control; the grid AXES differ because
    A2's lambda and A3's bc_epochs count as that arm's second axis.
  * The selection rule was committed in configs/tuning_grid.yaml before this ran.
  * The tuning seeds are disjoint from the final seeds, so nothing reported later was
    used to pick a hyperparameter.

Outputs, per arm and scenario:
    configs/tuned/<ARM>_<scenario>.yaml          the selected settings, read by load_config
    configs/tuned/<ARM>_<scenario>_search.json   every configuration and its scores
Runs themselves land under runs/_tuning/<scenario>/... and are never mixed with the
final runs.
"""

from __future__ import annotations

import argparse
import itertools
import json
import math
import os
import time
from pathlib import Path
from typing import Any, Dict, List, Tuple

import yaml

from .config import CONFIGS, ROOT, TUNABLE_KEYS, TUNED_DIR, _read_yaml, load_config
from .orchestrate import sweep

TUNING_ROOT = ROOT / "runs" / "_tuning"


def load_grid() -> Dict[str, Any]:
    return _read_yaml(CONFIGS / "tuning_grid.yaml")


def expand(grid_for_arm: Dict[str, List[Any]]) -> List[Dict[str, Any]]:
    """Cartesian product of the arm's axes, as a list of dotted-path override dicts."""
    keys = sorted(grid_for_arm)
    combos = itertools.product(*[grid_for_arm[k] for k in keys])
    return [dict(zip(keys, c)) for c in combos]


def config_id(overrides: Dict[str, Any]) -> str:
    return "__".join(f"{k.split('.')[-1]}={v}" for k, v in sorted(overrides.items()))


def _score(summaries: List[Dict[str, Any]], rule: Dict[str, Any]) -> Tuple[float, float]:
    """(primary, tiebreak) aggregated over the tuning seeds. Higher is better for both."""
    agg = {"mean": lambda xs: sum(xs) / len(xs)}[rule.get("aggregate", "mean")]
    prim = [float(s[rule["metric"]]) for s in summaries]
    tie = [float(s[rule["tiebreak"]]) for s in summaries]
    return agg(prim), agg(tie)


def tune_arm(arm: str, scenario: str, workers: int, dry_run: bool = False) -> Dict[str, Any]:
    gridspec = load_grid()
    rule = gridspec["selection"]
    n_expected = int(gridspec["n_configs_per_arm"])
    frac = float(gridspec.get("budget_fraction", 1.0))

    grid = gridspec["grids"][arm.upper()]
    combos = expand(grid)
    # Equal search budget is the fairness control, so an unequal grid is a hard error
    # rather than a warning -- a 4-point grid for one arm and an 8-point grid for
    # another would invalidate the comparison.
    if len(combos) != n_expected:
        raise SystemExit(
            f"{arm}: grid expands to {len(combos)} configurations, but "
            f"n_configs_per_arm is {n_expected}. Every arm must search the same number "
            f"of configurations (guide section 6). Fix configs/tuning_grid.yaml."
        )

    cfg = load_config(arm, scenario, use_tuned=False)
    seeds = list(cfg["seeds"]["tuning"])
    full_budget = int(cfg["budget"]["total_env_steps"])
    budget = int(round(full_budget * frac))
    eval_every = int(cfg["budget"]["eval_every_steps"])

    print(f"[tune] {arm} / {scenario}: {len(combos)} configs x {len(seeds)} tuning seeds "
          f"= {len(combos) * len(seeds)} runs @ {budget} steps", flush=True)
    for c in combos:
        print(f"         {config_id(c)}", flush=True)
    if dry_run:
        return {"arm": arm, "scenario": scenario, "dry_run": True,
                "configs": [config_id(c) for c in combos]}

    jobs = []
    for c in combos:
        cid = config_id(c)
        over = dict(c)
        over["budget.total_env_steps"] = budget
        over["budget.eval_every_steps"] = eval_every
        out = TUNING_ROOT / scenario / cid
        for s in seeds:
            jobs.append((arm.upper(), scenario, s, "tuning", None, str(out), over))

    sweep(jobs, workers, f"tune-{arm}-{scenario}")

    # ---- collect and select -------------------------------------------------
    rows = []
    for c in combos:
        cid = config_id(c)
        summaries = []
        missing = []
        for s in seeds:
            f = TUNING_ROOT / scenario / cid / scenario / arm.upper() / f"seed_{s}" / "summary.json"
            if f.exists():
                summaries.append(json.loads(f.read_text(encoding="utf-8")))
            else:
                missing.append(s)
        if not summaries:
            # Never silently drop a configuration: record it as failed and exclude it,
            # visibly, from selection.
            rows.append({"config_id": cid, "overrides": c, "status": "failed",
                         "missing_seeds": missing, "primary": None, "tiebreak": None})
            continue
        prim, tie = _score(summaries, rule)
        rows.append({
            "config_id": cid, "overrides": c,
            "status": "ok" if not missing else "partial",
            "missing_seeds": missing,
            "n_seeds": len(summaries),
            "primary": prim, "tiebreak": tie,
            "per_seed": {str(s["seed"]): {rule["metric"]: s[rule["metric"]],
                                          rule["tiebreak"]: s[rule["tiebreak"]],
                                          "steps_to_threshold": s["steps_to_threshold"],
                                          "threshold_censored": s["threshold_censored"]}
                         for s in summaries},
        })

    usable = [r for r in rows if r["primary"] is not None]
    if not usable:
        raise SystemExit(f"{arm}/{scenario}: every tuning configuration failed; see the sweep log")
    best = max(usable, key=lambda r: (r["primary"], r["tiebreak"]))
    ties = [r["config_id"] for r in usable
            if math.isclose(r["primary"], best["primary"], rel_tol=0, abs_tol=1e-12)]

    # ---- write the selected settings ---------------------------------------
    tuned: Dict[str, float] = {}
    knowledge: Dict[str, Any] = {}
    for path, value in best["overrides"].items():
        leaf = path.split(".")[-1]
        if path.startswith("agent.") and leaf in TUNABLE_KEYS:
            tuned[leaf] = value
        elif path.startswith("knowledge."):
            knowledge[leaf] = value
        else:
            raise SystemExit(f"grid axis '{path}' is neither a tunable optimiser key nor "
                             f"a knowledge hyperparameter; refusing to write it")

    TUNED_DIR.mkdir(parents=True, exist_ok=True)
    doc: Dict[str, Any] = {"tuned": tuned}
    if knowledge:
        doc["knowledge"] = knowledge
    header = (
        f"# {arm.upper()} / {scenario} -- selected by src/tune.py. DO NOT HAND-EDIT.\n"
        f"#\n"
        f"# Search:    {len(combos)} configurations x {len(seeds)} seeds, "
        f"{budget} env steps each\n"
        f"# Seed set:  tuning {seeds} -- disjoint from the final seeds, so no reported\n"
        f"#            result was measured on a seed used to pick these values.\n"
        f"# Rule:      maximise {rule['aggregate']} {rule['metric']}, "
        f"tiebreak {rule['tiebreak']} (committed in configs/tuning_grid.yaml)\n"
        f"# Winner:    {best['config_id']}  "
        f"({rule['metric']}={best['primary']:.4f}, {rule['tiebreak']}={best['tiebreak']:.3f})\n"
        f"# Tied on primary: {ties}\n"
        f"# Full log:  {arm.upper()}_{scenario}_search.json\n"
        f"# Generated: {time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime())}\n\n"
    )
    out_yaml = TUNED_DIR / f"{arm.upper()}_{scenario}.yaml"
    out_yaml.write_text(header + yaml.safe_dump(doc, sort_keys=True), encoding="utf-8")

    log = {
        "arm": arm.upper(), "scenario": scenario,
        "selection_rule": rule,
        "n_configs": len(combos), "tuning_seeds": seeds,
        "budget_per_run": budget, "budget_fraction": frac,
        "selected": {"config_id": best["config_id"], "tuned": tuned, "knowledge": knowledge},
        "tied_on_primary": ties,
        "saturated": len(ties) == len(usable) and len(usable) > 1,
        "results": sorted(rows, key=lambda r: (-(r["primary"] or -1e18), r["config_id"])),
    }
    (TUNED_DIR / f"{arm.upper()}_{scenario}_search.json").write_text(
        json.dumps(log, indent=2), encoding="utf-8")

    print(f"[tune] {arm}/{scenario} -> {best['config_id']}  "
          f"{rule['metric']}={best['primary']:.4f}  (tied: {len(ties)}/{len(usable)})", flush=True)
    print(f"       wrote {out_yaml.relative_to(ROOT)}", flush=True)
    return log


def main() -> None:
    p = argparse.ArgumentParser(description="Objective 1 tuning stage (tuning seeds only)")
    p.add_argument("--scenario", default="small", choices=["small", "medium"])
    p.add_argument("--arms", default="A0,A1,A2,A3")
    p.add_argument("--workers", type=int, default=max(1, (os.cpu_count() or 4) - 4))
    p.add_argument("--dry-run", action="store_true", help="print the grid and exit")
    a = p.parse_args()

    logs = []
    for arm in [x.strip().upper() for x in a.arms.split(",") if x.strip()]:
        logs.append(tune_arm(arm, a.scenario, a.workers, a.dry_run))
    if not a.dry_run:
        print("\n=== tuning summary ===")
        for L in logs:
            s = L["selected"]
            print(f"  {L['arm']:>3} {L['scenario']:>6}  {s['config_id']}"
                  + ("   [all configs tied -- see search log]" if L["saturated"] else ""))


if __name__ == "__main__":
    main()
