"""Run the whole Objective 1 pipeline for one scenario, in the prescribed order.

    python -m src.run_all --scenario small --workers 12
    python -m src.run_all --scenario medium --workers 12 --skip-pilot

Order matters and is enforced here rather than left to whoever runs it:

    pilot  ->  tune  ->  final  ->  aggregate  ->  stats  ->  plots  ->  report

The pilot confirms the budget, tuning runs on the TUNING seeds only, and the final runs
use the FINAL seeds that tuning never touched. Running `final` before `tune` would
silently report untuned arms (the aggregation audit warns about it); running tuning on
the final seeds would be selection bias, which `analysis/aggregate.py` treats as a hard
error.

Each stage's stdout is streamed and its exit status checked, so a failure stops the
pipeline instead of producing a results table from a half-finished sweep.
"""

from __future__ import annotations

import argparse
import subprocess
import sys
import time
from pathlib import Path

from .config import ROOT

PY = sys.executable


def stage(name: str, args: list[str], allow_fail: bool = False) -> bool:
    print(f"\n{'=' * 72}\n== {name}\n{'=' * 72}", flush=True)
    t0 = time.time()
    p = subprocess.run([PY, "-m", *args], cwd=str(ROOT))
    dt = time.time() - t0
    ok = p.returncode == 0
    print(f"-- {name}: {'ok' if ok else 'FAILED (exit %d)' % p.returncode} in {dt/60:.1f} min",
          flush=True)
    if not ok and not allow_fail:
        raise SystemExit(f"pipeline stopped: {name} failed")
    return ok


def main() -> None:
    p = argparse.ArgumentParser(description="Objective 1 end-to-end pipeline")
    p.add_argument("--scenario", default="small", choices=["small", "medium"])
    p.add_argument("--workers", type=int, default=12)
    p.add_argument("--seeds", type=int, default=20, help="how many of seeds.final to use")
    p.add_argument("--arms", default="A0,A1,A2,A3")
    p.add_argument("--skip-pilot", action="store_true")
    p.add_argument("--skip-tune", action="store_true",
                   help="reuse configs/tuned/ from an earlier run")
    a = p.parse_args()
    sc, w = a.scenario, str(a.workers)
    t0 = time.time()

    if not a.skip_pilot:
        stage(f"pilot ({sc})", ["src.orchestrate", "pilot", "--scenario", sc,
                                "--workers", "3"])
    if not a.skip_tune:
        stage(f"tuning ({sc}) -- tuning seeds only",
              ["src.tune", "--scenario", sc, "--arms", a.arms, "--workers", w])

    stage(f"final runs ({sc}) -- {a.seeds} final seeds x {len(a.arms.split(','))} arms",
          ["src.orchestrate", "final", "--scenario", sc, "--arms", a.arms,
           "--seeds", str(a.seeds), "--workers", w])

    stage(f"aggregate ({sc}) + fairness audit", ["analysis.aggregate", "--scenario", sc])
    stage(f"statistics ({sc})", ["analysis.stats", "--scenario", sc])
    stage(f"figures ({sc})", ["analysis.plots", "--scenario", sc])
    stage("results document", ["analysis.report"])

    print(f"\n{'=' * 72}\nPIPELINE COMPLETE for '{sc}' in {(time.time()-t0)/60:.1f} min")
    print(f"  results/{sc}/   runs.csv curves.csv audit.json stats.md figures/")
    print(f"  results/RESULTS.md")


if __name__ == "__main__":
    main()
