"""Objective 1 run driver.

    python -m src.runner --arm A1 --scenario small --seed 3

Writes, under runs/<scenario>/<arm>/seed_<n>/ :
    metrics.csv   one row per evaluation point, schema from guide section 7
    config.json   the fully merged config, library versions and the git commit
    summary.json  derived per-run metrics (steps to threshold, final solve rate, ...)

metrics.csv is flushed after every evaluation, so a run that crashes or is killed still
leaves usable data (guide section 7, pitfall checklist item 9).
"""

from __future__ import annotations

import argparse
import csv
import json
import time
from pathlib import Path
from typing import Any, Dict, List, Optional

import numpy as np
import torch

from .bc_pretrain import behaviour_clone
from .config import ROOT, load_config, run_metadata
from .env_utils import (ActionMask, BeliefTracker, env_dims, flatten_obs, is_invalid,
                        make_env, make_mask)
from .expert_policy import collect_demonstrations
from .ppo import PPO, RolloutBuffer
from .shaping import make_shaper

METRICS_COLUMNS = [
    "run_id", "arm", "scenario", "seed", "env_steps",
    "eval_return", "eval_success_rate", "eval_mean_len", "invalid_action_rate",
]


def eval_episode_seeds(cfg: Dict[str, Any]) -> List[int]:
    """Fixed evaluation seeds, identical for every arm and every training seed.

    Derived deterministically from the config's `seeds.eval` list so the same 50
    episodes are scored in every condition (guide section 5: "the same evaluation
    episodes, with the same fixed evaluation seeds").
    """
    bases = cfg["seeds"]["eval"]
    n = int(cfg["eval"]["episodes"])
    per = max(1, n // len(bases))
    out: List[int] = []
    for b in bases:
        out.extend(int(b) + i for i in range(per))
    while len(out) < n:
        out.append(int(bases[-1]) + per + len(out))
    return out[:n]


def evaluate(ppo: PPO, cfg: Dict[str, Any], mask_builder, seeds: List[int],
             max_steps: int) -> Dict[str, float]:
    """Score the policy on the ORIGINAL, unshaped reward. No shaping term anywhere here."""
    env = make_env(cfg, seeds[0])
    # Evaluation uses the arm's own mask: for A1 the mask is part of the method, so
    # removing it at evaluation time would measure a different policy than was trained.
    eval_mask = make_mask(env, cfg)

    returns, successes, lengths = [], 0, []
    invalid, total = 0, 0
    belief = BeliefTracker(env.observation_space.shape)

    # NASim decides exploit success with the GLOBAL numpy RNG (nasim/envs/network.py:87),
    # so env.reset(seed=...) does not make an episode reproducible. We therefore seed the
    # global RNG per evaluation episode and restore the caller's RNG state afterwards.
    # Two consequences, both wanted:
    #   * evaluation is reproducible, which the end-to-end rerun requirement needs;
    #   * every arm meets the SAME exploit dice on the same episode (common random
    #     numbers), so a difference between arms cannot come from luckier rolls. This
    #     strengthens fairness control "the same evaluation episodes" (guide section 5).
    # Restoring the state keeps evaluation from perturbing the training RNG stream.
    rng_state = np.random.get_state()
    try:
        for s in seeds:
            np.random.seed(int(s))
            o, _ = env.reset(seed=int(s))
            b = belief.reset(o)
            if isinstance(eval_mask, ActionMask):
                eval_mask.reset()
            ep_ret, steps, done = 0.0, 0, False
            while not done and steps < max_steps:
                m = eval_mask.build(b)
                a, _, _ = ppo.act(flatten_obs(b), m)
                o, r, term, trunc, info = env.step(a)
                b = belief.update(o)
                eval_mask.record(a, info)
                ep_ret += float(r)           # unshaped environment reward
                invalid += int(is_invalid(info))
                total += 1
                steps += 1
                done = bool(term or trunc)
            reached = bool(env.unwrapped.goal_reached())
            successes += int(reached)
            returns.append(ep_ret)
            if reached:
                lengths.append(steps)
    finally:
        np.random.set_state(rng_state)

    return {
        "eval_return": float(np.mean(returns)),
        "eval_success_rate": successes / len(seeds),
        "eval_mean_len": float(np.mean(lengths)) if lengths else float("nan"),
        "invalid_action_rate": (invalid / total) if total else 0.0,
    }


def train(arm: str, scenario: str, seed: int, seed_set: str = "final",
          out_root: Optional[Path] = None, budget_override: Optional[int] = None,
          quiet: bool = False) -> Dict[str, Any]:
    cfg = load_config(arm, scenario)
    if budget_override:
        cfg["budget"]["total_env_steps"] = int(budget_override)

    run_dir = (out_root or (ROOT / "runs")) / scenario / arm.upper() / f"seed_{seed}"
    run_dir.mkdir(parents=True, exist_ok=True)
    run_id = f"{arm.upper()}-{scenario}-s{seed}"

    torch.manual_seed(seed)
    np.random.seed(seed)

    max_steps = int(cfg["env"]["episode_step_limit"])
    budget = int(cfg["budget"]["total_env_steps"])
    eval_every = int(cfg["budget"]["eval_every_steps"])
    ev_seeds = eval_episode_seeds(cfg)

    env = make_env(cfg, seed)
    n_obs, n_act = env_dims(env)
    mask_builder = make_mask(env, cfg)
    shaper = make_shaper(cfg)
    ppo = PPO(n_obs, n_act, cfg["agent"])

    knowledge = cfg.get("knowledge", {}) or {}
    demo_info: Dict[str, Any] = {}
    bc_info: Dict[str, Any] = {}

    # ---- A3/A4: demonstrations + behaviour cloning, before PPO starts -------------
    if knowledge.get("kind") in ("demonstrations", "mask_plus_demos"):
        demos = collect_demonstrations(
            cfg, int(knowledge.get("n_episodes", 100)), seed=seed, max_steps=max_steps
        )
        demo_info = {k: v for k, v in demos.items() if k not in ("obs", "actions")}
        bc_info = behaviour_clone(ppo, demos, knowledge, seed)
        if knowledge.get("charge_demo_steps_to_budget", False):
            budget = max(0, budget - int(demos["demo_env_steps"]))

    # ---- metrics.csv, written incrementally --------------------------------------
    csv_path = run_dir / "metrics.csv"
    fh = open(csv_path, "w", newline="", encoding="utf-8")
    writer = csv.DictWriter(fh, fieldnames=METRICS_COLUMNS)
    writer.writeheader()
    fh.flush()

    meta = run_metadata(cfg, seed, seed_set)
    meta["demonstrations"] = demo_info
    meta["behaviour_cloning"] = bc_info
    with open(run_dir / "config.json", "w", encoding="utf-8") as f:
        json.dump(meta, f, indent=2, default=str)

    buf = RolloutBuffer(int(cfg["agent"]["rollout_length"]), n_obs, n_act)
    rows: List[Dict[str, Any]] = []

    belief = BeliefTracker(env.observation_space.shape)
    o, _ = env.reset(seed=seed)
    b = belief.reset(o)
    if isinstance(mask_builder, ActionMask):
        mask_builder.reset()
    shaper.reset(b)

    steps = 0
    next_eval = 0
    ep_steps = 0
    train_invalid, train_total = 0, 0
    t0 = time.time()

    while steps < budget:
        if steps >= next_eval:
            m = evaluate(ppo, cfg, mask_builder, ev_seeds, max_steps)
            row = {
                "run_id": run_id, "arm": arm.upper(), "scenario": scenario,
                "seed": seed, "env_steps": steps, **m,
            }
            writer.writerow(row)
            fh.flush()
            rows.append(row)
            if not quiet:
                print(f"  [{run_id}] steps={steps:>7} return={m['eval_return']:>8.2f} "
                      f"success={m['eval_success_rate']:.2f} invalid={m['invalid_action_rate']:.3f}",
                      flush=True)
            next_eval += eval_every

        mask = mask_builder.build(b)
        flat = flatten_obs(b)
        a, lp, v = ppo.act(flat, mask)
        o2, r_raw, term, trunc, info = env.step(a)
        b2 = belief.update(o2)
        mask_builder.record(a, info)

        # Train on the SHAPED reward; every reported metric uses r_raw via evaluate().
        r_shaped = float(r_raw) + shaper.shape(b2, bool(term))

        train_invalid += int(is_invalid(info))
        train_total += 1
        steps += 1
        ep_steps += 1
        done = bool(term or trunc) or ep_steps >= max_steps
        buf.add(flat, mask, a, lp, r_shaped, v, float(done))

        b = b2
        if done:
            o, _ = env.reset()
            b = belief.reset(o)
            if isinstance(mask_builder, ActionMask):
                mask_builder.reset()
            shaper.reset(b)
            ep_steps = 0

        if buf.full():
            last_v = 0.0 if done else ppo.value(flatten_obs(b))
            ppo.update(buf, last_v)
            buf.reset()

    # final evaluation at the budget
    m = evaluate(ppo, cfg, mask_builder, ev_seeds, max_steps)
    row = {"run_id": run_id, "arm": arm.upper(), "scenario": scenario,
           "seed": seed, "env_steps": steps, **m}
    writer.writerow(row)
    fh.flush()
    fh.close()
    rows.append(row)

    wall = time.time() - t0
    summary = summarize(rows, cfg, wall, demo_info, bc_info, mask_builder, train_invalid, train_total)
    summary.update({"run_id": run_id, "arm": arm.upper(), "scenario": scenario, "seed": seed})
    with open(run_dir / "summary.json", "w", encoding="utf-8") as f:
        json.dump(summary, f, indent=2, default=str)
    return summary


def summarize(rows, cfg, wall, demo_info, bc_info, mask_builder,
              train_invalid, train_total) -> Dict[str, Any]:
    thr = float(cfg["eval"]["success_threshold"])
    win = int(cfg["eval"]["final_window"])
    budget = int(cfg["budget"]["total_env_steps"])

    # Steps to threshold. A run that never reaches it is CENSORED at the full budget --
    # recorded explicitly, never dropped (pitfall checklist item 9).
    steps_to_thr, censored = None, True
    for r in rows:
        if r["eval_success_rate"] >= thr:
            steps_to_thr, censored = int(r["env_steps"]), False
            break
    if censored:
        steps_to_thr = budget

    tail = rows[-win:] if len(rows) >= win else rows
    returns = [r["eval_return"] for r in rows]
    norm_auc = float(np.trapezoid(returns, dx=1.0) / max(1, len(returns) - 1)) \
        if len(returns) > 1 else float(returns[0] if returns else 0.0)
    lens = [r["eval_mean_len"] for r in tail if not np.isnan(r["eval_mean_len"])]

    return {
        "steps_to_threshold": steps_to_thr,
        "threshold_censored": censored,
        "final_solve_rate": float(np.mean([r["eval_success_rate"] for r in tail])),
        "final_mean_return": float(np.mean([r["eval_return"] for r in tail])),
        "learning_curve_auc": norm_auc,
        "final_steps_to_goal": float(np.mean(lens)) if lens else float("nan"),
        "final_invalid_action_rate": float(np.mean([r["invalid_action_rate"] for r in tail])),
        "train_invalid_action_rate": (train_invalid / train_total) if train_total else 0.0,
        "wall_clock_s": round(wall, 1),
        "n_evaluations": len(rows),
        "mask_fallbacks": int(getattr(mask_builder, "fallback_count", 0)),
        "demonstrations": demo_info,
        "behaviour_cloning": bc_info,
    }


def main() -> None:
    p = argparse.ArgumentParser(description="Objective 1 run driver")
    p.add_argument("--arm", required=True, choices=["A0", "A1", "A2", "A3", "A4"])
    p.add_argument("--scenario", required=True, choices=["small", "medium"])
    p.add_argument("--seed", required=True, type=int)
    p.add_argument("--seed-set", default="final", choices=["final", "tuning", "pilot"])
    p.add_argument("--budget", type=int, default=None, help="override total_env_steps")
    p.add_argument("--out", type=str, default=None, help="override runs/ root")
    p.add_argument("--quiet", action="store_true")
    a = p.parse_args()
    s = train(a.arm, a.scenario, a.seed, a.seed_set,
              Path(a.out) if a.out else None, a.budget, a.quiet)
    print(json.dumps({k: v for k, v in s.items()
                      if k not in ("demonstrations", "behaviour_cloning")}, indent=2))


if __name__ == "__main__":
    main()
