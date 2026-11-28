"""Run many Objective 1 runs in parallel, one process per run.

Each run is a separate process because NASim decides exploit success with the GLOBAL
numpy RNG, so two runs sharing an interpreter would perturb each other's stochasticity.
Separate processes also mean one crashed run cannot take the sweep down -- it is recorded
as failed and the rest continue (pitfall checklist item 9: never silently drop a run).

    python -m src.orchestrate final   --scenario small --seeds 10 --workers 12
    python -m src.orchestrate pilot   --scenario small
    python -m src.orchestrate tune    --scenario small --workers 12
"""

from __future__ import annotations

import argparse
import itertools
import json
import os
import subprocess
import sys
import time
from concurrent.futures import ProcessPoolExecutor, as_completed
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from .config import ROOT, load_config

PY = sys.executable


def _one(args: Tuple[str, str, int, str, Optional[int], Optional[str], Dict[str, Any]]):
    """Run a single training run in a subprocess and return its summary."""
    arm, scenario, seed, seed_set, budget, out, overrides = args
    cmd = [PY, "-m", "src.runner", "--arm", arm, "--scenario", scenario,
           "--seed", str(seed), "--seed-set", seed_set, "--quiet"]
    if budget:
        cmd += ["--budget", str(budget)]
    if out:
        cmd += ["--out", out]
    env = dict(os.environ)
    # One torch thread per worker: 12 workers x 8 threads would oversubscribe 16 cores
    # and run slower than serial.
    env["OMP_NUM_THREADS"] = "1"
    env["MKL_NUM_THREADS"] = "1"
    env["TORCH_NUM_THREADS"] = "1"
    if overrides:
        env["OBJ1_OVERRIDES"] = json.dumps(overrides)
    t0 = time.time()
    try:
        p = subprocess.run(cmd, cwd=str(ROOT), env=env, capture_output=True,
                           text=True, timeout=7200)
        ok = p.returncode == 0
        return {"arm": arm, "scenario": scenario, "seed": seed, "ok": ok,
                "wall_s": round(time.time() - t0, 1),
                "stderr": "" if ok else p.stderr[-1500:],
                "stdout": p.stdout[-2500:] if ok else ""}
    except subprocess.TimeoutExpired:
        return {"arm": arm, "scenario": scenario, "seed": seed, "ok": False,
                "wall_s": round(time.time() - t0, 1), "stderr": "TIMEOUT", "stdout": ""}


def sweep(jobs: List[Tuple], workers: int, label: str) -> List[Dict[str, Any]]:
    print(f"[{label}] {len(jobs)} runs on {workers} workers", flush=True)
    results: List[Dict[str, Any]] = []
    t0 = time.time()
    with ProcessPoolExecutor(max_workers=workers) as ex:
        futs = {ex.submit(_one, j): j for j in jobs}
        for i, f in enumerate(as_completed(futs), 1):
            r = f.result()
            results.append(r)
            flag = "ok " if r["ok"] else "FAIL"
            print(f"  [{label}] {i:>3}/{len(jobs)} {flag} {r['arm']}-{r['scenario']}"
                  f"-s{r['seed']} {r['wall_s']:>6.1f}s", flush=True)
            if not r["ok"]:
                print(f"      stderr: {r['stderr'][:400]}", flush=True)
    bad = [r for r in results if not r["ok"]]
    print(f"[{label}] done in {time.time()-t0:.0f}s; {len(bad)} failed", flush=True)
    return results


def main() -> None:
    p = argparse.ArgumentParser()
    p.add_argument("stage", choices=["pilot", "final"])
    p.add_argument("--scenario", default="small", choices=["small", "medium"])
    p.add_argument("--arms", default="A0,A1,A2,A3")
    p.add_argument("--seeds", type=int, default=10, help="how many of seeds.final to use")
    p.add_argument("--workers", type=int, default=max(1, (os.cpu_count() or 4) - 4))
    p.add_argument("--budget", type=int, default=None)
    p.add_argument("--out", default=None)
    a = p.parse_args()

    cfg = load_config("A0", a.scenario)
    arms = [x.strip().upper() for x in a.arms.split(",") if x.strip()]

    if a.stage == "pilot":
        # Guide section 6: baseline only, 3 seeds, from the PILOT seed set.
        seeds = cfg["seeds"]["pilot"]
        jobs = [("A0", a.scenario, s, "pilot", a.budget, a.out, {}) for s in seeds]
        res = sweep(jobs, min(a.workers, len(jobs)), f"pilot-{a.scenario}")
    else:
        seeds = cfg["seeds"]["final"][: a.seeds]
        jobs = [(arm, a.scenario, s, "final", a.budget, a.out, {})
                for arm, s in itertools.product(arms, seeds)]
        res = sweep(jobs, a.workers, f"final-{a.scenario}")

    out = ROOT / "runs" / f"_sweep_{a.stage}_{a.scenario}.json"
    out.parent.mkdir(parents=True, exist_ok=True)
    with open(out, "w", encoding="utf-8") as f:
        json.dump(res, f, indent=2)
    print(f"sweep log -> {out}")


if __name__ == "__main__":
    main()
