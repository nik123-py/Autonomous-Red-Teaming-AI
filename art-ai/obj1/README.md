# Objective 1 — Comparing knowledge-injection methods for RL attackers

A controlled benchmark of **four ways of giving a reinforcement-learning attacker prior
knowledge**, run in [NASim](https://github.com/Jjschwartz/NetworkAttackSimulator) so the
numbers are comparable with published work. Everything except the knowledge component
is held identical across conditions, and that is enforced in code rather than by
discipline.

LLM guidance and knowledge-graph guidance are deliberately out of scope here, and the
potential function must not use CVSS or EPSS scores — those belong to Objective 4, and
mixing them in would confound both experiments.

---

## The four arms

| Arm | Knowledge | Mechanism |
|-----|-----------|-----------|
| **A0** | none | PPO, flat action space, partial observability. The control. |
| **A1** | action masking | Invalid/redundant actions are masked out of the policy's logits (Li & Wu's three categories). |
| **A2** | reward shaping | Potential-based shaping `F(s,s') = γ·Φ(s′) − Φ(s)` on top of the environment reward, during training only. |
| **A3** | demonstrations | Behaviour-cloning pre-training on a scripted expert, then ordinary PPO. |
| *A4* | mask + demos | *Configured but not part of the headline comparison; run it with `--arms A4` if wanted.* |

Each arm is **the same PPO implementation** with one component switched on. There is no
per-arm algorithm, network, budget, episode limit, or evaluation protocol.

---

## Fairness controls, and where each one lives

The comparison is worth nothing if something other than the knowledge component
differs, so each control is a mechanism, not a promise:

| Control | Enforced by |
|---|---|
| Arms may only set their own `knowledge:` block | `src/config.py` raises `FairnessViolation` at load time on any other key |
| A `tuned:` block may carry **only** `learning_rate` and `entropy_coef` | `TUNABLE_KEYS` check in `_check_tuned_block`; tested against four smuggling attempts |
| Tuning may change a knowledge hyperparameter's value but never add one | undeclared-key check in `load_config` |
| Sweeps may not widen their own override surface | `OVERRIDE_ALLOWED_PREFIXES`; `$OBJ1_OVERRIDES` outside it is rejected |
| Shared settings are identical across arms | `shared_fingerprint`, checked again in `analysis/aggregate.py`, which **aborts** on a mismatch and names the diverged setting |
| Hyperparameters never picked on reported seeds | three disjoint seed sets; `analysis/aggregate.py` errors if a `tuning`/`pilot` run reaches the results table |
| Identical evaluation episodes for every arm | fixed `seeds.eval`; audited per sweep |
| Equal search effort per arm | `src/tune.py` aborts unless every arm's grid expands to exactly `n_configs_per_arm` |
| Shaping never reaches a reported number | `evaluate()` scores the raw environment reward; unit-tested |

`pytest tests/ -q` runs all **60** of these as tests.

---

## Pilot and committed settings

Committed **before** the tuning and final runs, from the pilot (`A0`, 3 pilot seeds,
both scenarios) and from the measured expert, not tuned to produce a nice gap:

| Setting | `small` | `medium` | How it was chosen |
|---|---|---|---|
| hosts | 8 | 16 | NASim scenarios |
| episode step limit | 150 | 400 | ≈3× and ≈2× the **measured** expert path length (48.9 and 212 steps) — a knowledge-free rule |
| total env steps | 150,000 | 300,000 | pilot: the baseline has flattened well inside it (see below) |
| evaluate every | 10,000 | 20,000 | 16 evaluation points per run |
| evaluation episodes | 50 | 50 | fixed seeds, identical across arms |
| success threshold | 0.8 | 0.8 | committed in `base.yaml` before any result was seen |
| final seeds | 20 | 20 | `seeds.final`, disjoint from tuning |

**Why the budget is defensible.** On `small` every arm's goal-reach rate has reached
1.00 and flattened by roughly 70,000–80,000 steps, including the baseline, so 150,000
leaves a clear margin past convergence rather than cutting learning short. The pilot
(`runs/_sweep_pilot_small.json`) is the evidence; `medium` is set the same way from its
own pilot.

> An earlier version of this benchmark concluded that the baseline *never* solves
> `small` and converges to the per-step cost floor. That was wrong, and it was wrong
> because of the two shared-agent defects in deviation 7 below — with the critic pinned
> near zero, PPO had no variance reduction and the baseline could only learn to spend
> as little as possible. It is recorded here because it is exactly the kind of result
> that would have been reported as a finding: a plausible number, a tidy mechanism, and
> a completely artefactual cause.

---

## Reproducing it

Everything in one command per scenario, in the order the guide prescribes:

```bash
python -m src.run_all --scenario small  --workers 12 --seeds 20
python -m src.run_all --scenario medium --workers 12 --seeds 20
```

`run_all` enforces the ordering — pilot, then tuning on the tuning seeds, then the final
runs on the seeds tuning never touched, then the analysis — and stops on the first
failure rather than building a results table from a half-finished sweep. The individual
stages, if you want to run them separately:

```bash
# 1. environment (Python 3.12, CPU-only — a GPU would not help here)
python -m venv .venv && .venv/Scripts/activate       # Windows
pip install -r requirements.txt

# 2. the controls themselves
pytest tests/ -q                                     # 60 tests

# 3. pilot — confirms the pipeline and the budget
python -m src.orchestrate pilot --scenario small
python -m src.orchestrate pilot --scenario medium

# 4. tuning — TUNING SEEDS ONLY, equal search budget per arm
python -m src.tune --scenario small  --workers 12
python -m src.tune --scenario medium --workers 12
#    -> configs/tuned/<ARM>_<scenario>.yaml  (+ a full search log beside it)

# 5. final runs — FINAL SEEDS, which tuning never touched
python -m src.orchestrate final --scenario small  --seeds 20 --workers 12
python -m src.orchestrate final --scenario medium --seeds 20 --workers 12

# 6. analysis
python -m analysis.aggregate --scenario small     # aborts if the fairness audit fails
python -m analysis.stats     --scenario small
python -m analysis.plots     --scenario small
```

One run is one OS process. NASim resolves exploit success with the **global** NumPy RNG,
so two runs sharing an interpreter would perturb each other's randomness.

### Outputs

```
runs/<scenario>/<arm>/seed_<n>/   metrics.csv (flushed per evaluation), config.json, summary.json
configs/tuned/                    selected hyperparameters + the search log behind each
results/<scenario>/               runs.csv, curves.csv, audit.json, stats.{json,md}, figures/
```

`metrics.csv` is flushed after every evaluation, so a killed run still leaves usable data.

---

## Statistics

Non-parametric throughout — 20 seeds is far too few to lean on normality, and the solve
rate is a bounded proportion that piles up at 0 and 1.

* **Omnibus:** Kruskal–Wallis across arms, α = 0.05.
* **Pairwise:** Mann–Whitney U, **Holm–Bonferroni** corrected within each metric (Holm
  rather than plain Bonferroni: same family-wise error rate, uniformly more power).
* **Effect size:** Cliff's δ with a 10,000-resample percentile bootstrap CI, reported
  for every pair whether or not it is significant.
* **Point estimates:** IQM with a bootstrap CI, following rliable's small-sample RL
  guidance — the mean is dragged around by one lucky seed and the median discards half
  the data.
* **Censoring:** a run that never reaches the threshold is recorded **at the full
  budget**, never dropped. Censored values tie at the maximum, which a rank test handles
  correctly but which makes the comparison conservative, so the censored count travels
  with every number derived from `steps_to_threshold` and a comparison where either arm
  is majority-censored is flagged `censoring_dominant`.

**Non-significant results are reported as non-significant.** The selection rule, α, the
bootstrap seed and the success threshold were all committed before the final runs.

---

## Interpreting the results

Three cautions that belong next to any number from this benchmark:

1. **Every arm solves `small` eventually.** The comparison is therefore about *speed*
   and *efficiency*, not about whether the task is solvable: steps-to-threshold,
   learning-curve area, and steps-to-goal at convergence carry the signal, while final
   solve rate saturates at 1.00 for all four arms and will show no difference. That
   saturation is reported, not hidden — a metric that cannot discriminate is stated as
   such rather than quietly dropped.
2. **A1 starts above the success threshold.** Action masking reaches ~0.9 goal-reach at
   evaluation step 0, before any gradient update, because masking alone removes most of
   the decision problem. Its "steps to threshold" is therefore near zero by
   construction, and the honest reading is that the knowledge is doing the work, not
   that the learning is fast.
3. **A2's potential is fixed in shape; only its coefficient is tuned.** The weights
   (`w_compromised`, `w_reachable`, `w_root`) are expert-defined constants, and the grid
   searches only the scalar `lambda` in front of them. That keeps A2's search budget
   equal to every other arm's, but it means a badly *shaped* potential cannot be
   rescued by tuning. If A2 underperforms, the honest claim is "this potential, scaled
   over this range, did not help" — not "reward shaping does not work".

## Deviations from the guide

Required by section 9. Five changes, none to the section 5 fairness controls except the
first, which was asked about and approved before any tuning was run.

1. **Section 5 vs section 6 (asked and approved).** Section 5 says the knowledge
   component is the only permitted difference between arms; section 6 says to tune each
   arm's learning rate and entropy coefficient with an equal budget. These conflict.
   Resolved in favour of section 6, because one shared learning rate silently advantages
   whichever arm happens to suit it and a reviewer cannot tell which. Per-arm tuning is
   confined to a `tuned:` block that may hold only those two keys, the values come from
   the tuning seeds alone, and `divergence_report` lists every setting that differs
   between two arms so the claim "only the tuned keys differ" is checkable rather than
   asserted.

2. **Equal number of configurations, not identical axes.** A0 and A1 have no continuous
   knowledge hyperparameter, so they search learning rate × entropy. A2 searches
   learning rate × λ and A3 learning rate × BC epochs, per the guide's instruction that
   the knowledge hyperparameter counts toward the six. Every arm therefore gets exactly
   six configurations and three seeds — equal *effort* — but A2 and A3 do not tune
   entropy. The alternative (giving A2 and A3 eight configurations) would have broken
   the equal-budget control, which seemed the worse trade.

3. **An agent-side belief state was required.** NASim's partial observation is
   **per-action, not cumulative**: a failed exploit returns an observation with every
   host row zeroed. Taken literally this made A1's mask hide everything and fall back to
   all-permitted on 4,540 of 6,000 steps — A1 was silently running as A0. All arms now
   accumulate their own observations into a belief state (`BeliefTracker`), identically,
   so this is a shared part of the agent rather than knowledge given to one arm.

4. **Evaluation had to seed the global RNG.** NASim resolves exploit success with the
   global NumPy RNG (`nasim/envs/network.py:87`), so `env.reset(seed=...)` does not make
   an episode reproducible — three evaluations of one fixed policy returned −221.4,
   −221.4 and −241.0. Evaluation now seeds the global RNG per episode and restores the
   caller's state afterwards. This also means every arm meets the *same* exploit dice on
   the same evaluation episode (common random numbers), which strengthens the
   "same evaluation episodes" control rather than weakening it.

5. **A storage bug had silently disabled A3, and it is worth recording.**
   `BeliefTracker` updates its belief array in place and `flatten_obs` returned a
   `ravel()` **view** of it, so `collect_demonstrations` stored 5,001 aliases of 8
   arrays — each episode's final belief, repeated. Behaviour cloning therefore had 8
   distinct inputs for 44 distinct expert actions and sat at the 6% majority-class
   accuracy no matter how long it trained, making A3 look like a knowledge method that
   does not help. The rollout buffer copies into preallocated storage, so A0, A1 and A2
   were never affected — which is exactly why nothing else caught it. After the fix
   (`flatten_obs` returns a copy), BC accuracy is 81% and A3 scores **100% at
   evaluation step 0** with a return of +144.5 over 48.6 steps, against the expert's
   +145.5 over 47.8. `tests/test_demonstrations.py` now pins both ends of this.

6. **Two knowledge-hyperparameter ranges were widened after pilot diagnostics**, before
   any tuning run and before any final seed was touched. A3's `bc_epochs` went from
   `[10, 30]` to `[100, 300]` (BC accuracy is 35% at 30 epochs, 77% at 100, 81% at 300
   and flat thereafter — the old range could only have measured an under-trained
   clone). A2's `lambda` went from `[0.5, 1.0]` to `[1.0, 5.0]`; the reasoning is in
   `configs/tuning_grid.yaml`. Potential-based shaping is policy-invariant for any
   `lambda`, so widening that axis changes learning dynamics, not what is optimal.

7. **Two defects in the shared agent were found and fixed, and both mattered.** Each
   was found by chasing A3's collapse, but both degraded *every* arm.

   *Actor and critic shared a trunk.* NASim returns here are of magnitude ~150, so the
   value loss arrives at ~3,150 against a policy loss of ~0.08 — a ratio near 19,000
   to 1. Through a shared trunk the critic's gradient simply overwrites the policy's
   representation. A0 and A2 lose nothing visible because their trunk is random
   anyway, but A3's trunk has just been cloned to expert level, and it was destroyed in
   a **single update**: measured mean return fell +141.3 → −164.3 across update 0 and
   evaluation success 100% → 0% within 10,000 steps. The trunks are now separate.

   *The critic could never reach the right scale.* Value targets average about +124
   while the head starts near 0, and Adam moves a parameter by roughly its learning
   rate per step — so at lr 3e-4 the head needs on the order of 400,000 steps to travel
   that far, against the ~2,300 minibatch steps a whole run performs. Measured: 100
   epochs of supervised fitting moved the critic's MSE only 16,514 → 13,681, when
   predicting the constant mean would give 1,138. The critic was pinned near zero in
   every arm and advantages were effectively raw returns, so PPO had no variance
   reduction at all. Value targets are now standardised by running statistics
   (`RunningMeanStd`), de-standardised wherever GAE needs real units. The same
   measurement after the fix: MSE 16,373 → **97**, explained variance **0.895**.

   Both are properties of the shared agent, applied identically in every arm, so they
   change the level of the comparison rather than its fairness. They do mean that any
   result produced before this point is void.

8. **rliable is not a dependency.** IQM and the stratified bootstrap are implemented
   directly in `analysis/stats.py` and unit-tested against hand-computed values, so the
   resampling is auditable and the results do not depend on an unpinned release.

A sixth item that is a finding rather than a deviation: the first scripted expert scored
**0%** on both scenarios because it looped on privilege escalation forever. It needed
per-action attempt caps, requirement matching against scanned services, and pivoting
ordered above escalation — NASim's goal is all sensitive hosts *compromised*, not rooted.
The working expert reaches the goal in 100% of `small` episodes (48.9 steps) and 63% of
`medium` episodes (212 steps), and those path lengths are what set the episode limits.

---

## Layout

```
configs/      base.yaml (shared), arm_a*.yaml (knowledge only), scenario_*.yaml,
              tuning_grid.yaml (committed search + selection rule), tuned/ (selected)
src/          config (fairness), env_utils (belief + mask), shaping, ppo,
              expert_policy, bc_pretrain, runner (one run), orchestrate, tune
analysis/     aggregate (+ fairness audit), stats, plots
tests/        60 tests: masking, shaping, fairness, tuned-block,
              demonstrations, statistics
runs/         raw per-run output          results/   tables and figures
```
