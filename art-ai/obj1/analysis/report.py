"""Stitch both scenarios into one results document.

    python -m analysis.report

Reads  results/<scenario>/{runs.csv, audit.json, stats.json}
Writes results/RESULTS.md

This is the deliverable a reader starts from: the headline table, the fairness audit
status, what was tuned to what, and the figures, in one place. It states the censoring
and the saturation next to the numbers rather than in a footnote, because both change
how the comparison should be read.
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path
from typing import Any, Dict, List

import pandas as pd

ROOT = Path(__file__).resolve().parent.parent
SCENARIOS = ["small", "medium"]
ARM_NAMES = {
    "A0": "baseline (no knowledge)",
    "A1": "action masking",
    "A2": "potential-based reward shaping",
    "A3": "demonstrations + behaviour cloning",
    "A4": "masking + demonstrations",
}


def _load(scenario: str, results: Path) -> Dict[str, Any] | None:
    base = results / scenario
    if not (base / "runs.csv").exists():
        return None
    out: Dict[str, Any] = {"runs": pd.read_csv(base / "runs.csv"), "base": base}
    for name in ("audit", "stats"):
        f = base / f"{name}.json"
        out[name] = json.loads(f.read_text(encoding="utf-8")) if f.exists() else None
    return out


def _headline(d: Dict[str, Any]) -> List[str]:
    runs: pd.DataFrame = d["runs"]
    stats = d["stats"]
    L = ["| arm | knowledge | solve rate (IQM) | steps to goal | censored | steps to 80% |",
         "|---|---|---|---|---|---|"]
    for arm in sorted(runs["arm"].unique()):
        g = runs[runs["arm"] == arm]
        solve = stats["metrics"]["final_solve_rate"]["descriptives"][arm] if stats else None
        thr = stats["metrics"]["steps_to_threshold"]["descriptives"][arm] if stats else None
        s2g = stats["metrics"].get("final_steps_to_goal", {}).get("descriptives", {}).get(arm) \
            if stats else None
        ncens = int(g["threshold_censored"].sum())
        solve_s = (f"{solve['iqm']:.2f} "
                   f"[{solve['iqm_ci95'][0]:.2f}, {solve['iqm_ci95'][1]:.2f}]") if solve else "-"
        s2g_s = f"{s2g['iqm']:.0f}" if s2g and s2g["n"] else "never reached"
        thr_s = (f"{thr['iqm']:,.0f}" + (" (censored)" if ncens == len(g) else "")) if thr else "-"
        L.append(f"| **{arm}** | {ARM_NAMES.get(arm, '?')} | {solve_s} | {s2g_s} | "
                 f"{ncens}/{len(g)} | {thr_s} |")
    return L


def _significance(d: Dict[str, Any]) -> List[str]:
    stats = d["stats"]
    if not stats:
        return ["_(statistics not yet computed)_"]
    L = []
    for metric, block in stats["metrics"].items():
        o = block["omnibus"]
        if o.get("p") is None:
            L.append(f"* `{metric}`: no omnibus test — {o.get('note','')}")
            continue
        verdict = "significant" if o["significant"] else "**not** significant"
        sig = [r for r in block["pairwise"] if r.get("significant")]
        if sig:
            pairs = "; ".join(
                f"{r['arm_a']}–{r['arm_b']} (p={r['p_holm']:.3g}, δ={r['delta']:+.2f}, "
                f"{r['magnitude']}, favours {r['favours']})" for r in sig)
        else:
            pairs = "no pair survives Holm correction"
        L.append(f"* `{metric}`: Kruskal–Wallis p={o['p']:.3g}, {verdict}. {pairs}.")
    return L


def main() -> None:
    p = argparse.ArgumentParser()
    p.add_argument("--results", default=str(ROOT / "results"))
    a = p.parse_args()
    results = Path(a.results)

    L = ["# Objective 1 — results", "",
         "Four knowledge-injection methods for an RL attacker, compared in NASim under "
         "identical conditions. Method, controls and deviations: `README.md`.", ""]

    any_scen = False
    for scen in SCENARIOS:
        d = _load(scen, results)
        if d is None:
            L += [f"## `{scen}`", "", "_No results yet — run the sweep and "
                  f"`python -m analysis.aggregate --scenario {scen}`._", ""]
            continue
        any_scen = True
        audit = d["audit"] or {}
        runs = d["runs"]
        L += [f"## `{scen}`", "",
              f"{audit.get('n_runs', len(runs))} runs, "
              f"{len(runs['arm'].unique())} arms, "
              f"{audit.get('seeds_per_arm', {})} seeds.", ""]

        status = "PASSED" if not audit.get("errors") else "**FAILED**"
        L += [f"**Fairness audit: {status}.** "
              f"Shared fingerprint(s): `{', '.join(audit.get('shared_fingerprints', []))}`."]
        for e in audit.get("errors", []):
            L.append(f"> ERROR: {e}")
        for w in audit.get("warnings", []):
            L.append(f"> note: {w}")
        L.append("")

        L += _headline(d) + [""]
        L += ["**Significance.**"] + _significance(d) + [""]

        tuned = audit.get("tuned_settings_per_arm", {})
        if tuned:
            L += ["**Selected hyperparameters** (tuning seeds only):", "",
                  "| arm | learning rate | entropy coef | source |", "|---|---|---|---|"]
            for arm, t in tuned.items():
                L.append(f"| {arm} | {t['learning_rate']} | {t['entropy_coef']} | "
                         f"{', '.join(t['source'])} |")
            L.append("")

        figs = sorted((d["base"] / "figures").glob("*.png")) if (d["base"] / "figures").is_dir() else []
        if figs:
            L += ["**Figures.**", ""]
            for f in figs:
                L.append(f"![{f.stem}]({scen}/figures/{f.name})")
            L.append("")

    if any_scen:
        L += ["---", "",
              "## Reading these numbers", "",
              "* A run that never reached the 80% threshold is recorded **at the full "
              "budget** and counted in the `censored` column. An arm that is fully "
              "censored has no meaningful \"steps to threshold\"; the number shown is the "
              "budget, not a measurement.",
              "* `steps to goal` is measured only over episodes that reached the goal, so "
              "it is blank for an arm that never did.",
              "* Non-significant results are reported as non-significant. The success "
              "threshold, α, the selection rule and the bootstrap seed were all committed "
              "before the final runs.", ""]

    out = results / "RESULTS.md"
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text("\n".join(L), encoding="utf-8")
    print("\n".join(L))
    print(f"\n-> {out}")


if __name__ == "__main__":
    main()
