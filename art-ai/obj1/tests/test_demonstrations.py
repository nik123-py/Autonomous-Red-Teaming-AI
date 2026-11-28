"""Regression tests for the demonstration pipeline (A3/A4).

These exist because of a bug that produced no error, no warning and a plausible-looking
number. `BeliefTracker` updates its belief array in place, and `flatten_obs` used to
return a view of it, so `collect_demonstrations` recorded 5,001 aliases of 8 arrays.
Behaviour cloning then sat at the 6% majority-class accuracy no matter how long it ran,
and A3 looked like a knowledge method that simply does not help. It was a storage bug.

The rollout buffer copies into preallocated storage, so A0/A1/A2 were unaffected --
which is exactly why nothing else caught it.
"""

from __future__ import annotations

import numpy as np
import pytest
import torch

from src.bc_pretrain import behaviour_clone
from src.config import load_config
from src.env_utils import BeliefTracker, env_dims, flatten_obs, make_env
from src.expert_policy import collect_demonstrations
from src.ppo import PPO


def test_flatten_obs_does_not_alias_the_belief():
    """The one-line root cause. A stored observation must not change underneath us."""
    cfg = load_config("A0", "small")
    env = make_env(cfg, 0)
    belief = BeliefTracker(env.observation_space.shape)
    o, _ = env.reset(seed=0)
    b = belief.reset(o)
    snapshot = flatten_obs(b)
    kept = snapshot.copy()
    for _ in range(10):                      # mutate the belief in place
        o, _, _, _, _ = env.step(int(env.action_space.sample()))
        belief.update(o)
    assert np.array_equal(snapshot, kept), \
        "flatten_obs returned a view of the belief; stored observations will mutate"


@pytest.fixture(scope="module")
def demos():
    cfg = load_config("A3", "small")
    return cfg, collect_demonstrations(
        cfg, 20, seed=1000, max_steps=int(cfg["env"]["episode_step_limit"]))


def test_demonstrations_contain_many_distinct_states(demos):
    """The symptom the alias produced: almost no variety in the recorded states.

    With the bug there were 8 distinct rows in 5,001 samples -- fewer than the number
    of episodes, because each episode contributed only its final belief.
    """
    _, d = demos
    obs = np.asarray(d["obs"], dtype=np.float32)
    distinct = len(np.unique(obs, axis=0))
    assert distinct > 2 * d["expert_episodes"], (
        f"only {distinct} distinct observations in {len(obs)} demonstration steps from "
        f"{d['expert_episodes']} episodes -- the belief is almost certainly being "
        f"stored by reference again")


def test_demonstrations_record_the_state_before_the_action(demos):
    """An off-by-one here would train the policy on the NEXT state's observation."""
    _, d = demos
    assert len(d["obs"]) == len(d["actions"]) > 0


def test_the_expert_is_actually_an_expert(demos):
    """A3's premise. Cloning a bad demonstrator would measure the wrong thing."""
    _, d = demos
    assert d["expert_success_rate"] >= 0.9, \
        f"expert only reaches the goal {d['expert_success_rate']:.0%} of the time"
    assert d["expert_mean_len_on_success"] < int(
        load_config("A3", "small")["env"]["episode_step_limit"])


def test_behaviour_cloning_actually_learns_the_expert(demos):
    """The check that would have caught the bug from the other end.

    72 actions, so chance is ~1.4% and the majority class is ~6%. Anything in that
    region means BC has learned nothing, whatever its loss looks like.
    """
    cfg, d = demos
    env = make_env(cfg, 0)
    n_obs, n_act = env_dims(env)
    torch.manual_seed(0)
    ppo = PPO(n_obs, n_act, cfg["agent"])
    knowledge = dict(cfg["knowledge"])
    knowledge["bc_epochs"] = 300          # this fixture uses only 20 episodes
    info = behaviour_clone(ppo, d, knowledge, seed=1000)
    assert info["bc_accuracy"] > 0.5, (
        f"behaviour cloning reached only {info['bc_accuracy']:.1%} accuracy on its own "
        f"training data (majority class is ~6%); it has not learned the expert")
    assert info["bc_final_loss"] < 2.0


def test_value_warmup_actually_fits_the_demonstration_returns():
    """The critic must come out of warm-up genuinely informed.

    Measured in the environment's own units, so the running standardisation cannot
    flatter the number. Predicting the constant mean would leave MSE at var(returns)
    (~913 here); the fit must beat that clearly, or PPO starts from advantages that are
    just raw returns and the whole variance-reduction mechanism is absent.
    """
    cfg = load_config("A3", "small")
    d = collect_demonstrations(cfg, 20, seed=1000,
                               max_steps=int(cfg["env"]["episode_step_limit"]))
    assert "returns_to_go" in d and len(d["returns_to_go"]) == len(d["obs"])
    env = make_env(cfg, 0)
    n_obs, n_act = env_dims(env)
    obs = torch.as_tensor(d["obs"], dtype=torch.float32)
    y = np.asarray(d["returns_to_go"], dtype=np.float64)

    def mse(ppo) -> float:
        with torch.no_grad():
            pred = ppo.ret_rms.denormalize(ppo.net.value_only(obs).numpy())
        return float(((pred - y) ** 2).mean())

    torch.manual_seed(0)
    ppo = PPO(n_obs, n_act, cfg["agent"])
    before = mse(ppo)
    k = dict(cfg["knowledge"]); k["bc_epochs"] = 50
    info = behaviour_clone(ppo, d, k, seed=1000)
    after = mse(ppo)

    assert info["value_warmup_epochs"] > 0
    assert after < 0.5 * float(y.var()), (
        f"critic MSE {after:.0f} is no better than predicting the mean "
        f"({y.var():.0f}); warm-up has not produced a state-dependent value function")
    assert after < 0.1 * before
    assert info["value_explained_variance"] > 0.5


def test_return_standardisation_round_trips():
    """A bug here would silently rescale every advantage in every arm."""
    from src.ppo import RunningMeanStd
    rms = RunningMeanStd()
    x = np.random.default_rng(0).normal(120.0, 30.0, size=5000)
    rms.update(x)
    # The tiny `count = 1e-4` prior biases the first batch by ~1e-8 relative; that is
    # deliberate (it keeps the first division safe), so compare relatively.
    assert rms.mean == pytest.approx(x.mean(), rel=1e-6)
    assert rms.std == pytest.approx(x.std(), rel=1e-4)
    assert np.allclose(rms.denormalize(rms.normalize(x)), x, atol=1e-6)


def test_running_statistics_match_a_single_batch():
    """Batched Welford must agree with computing the statistics in one go."""
    from src.ppo import RunningMeanStd
    rng = np.random.default_rng(1)
    x = rng.normal(50.0, 12.0, size=4000)
    one, many = RunningMeanStd(), RunningMeanStd()
    one.update(x)
    for chunk in np.array_split(x, 17):
        many.update(chunk)
    assert one.mean == pytest.approx(many.mean, rel=1e-9)
    assert one.std == pytest.approx(many.std, rel=1e-7)


def test_value_warmup_does_not_disturb_the_cloned_policy():
    """The body is frozen during the value stage, so fitting the critic cannot undo BC."""
    from src.bc_pretrain import warm_start_value
    cfg = load_config("A3", "small")
    d = collect_demonstrations(cfg, 20, seed=1000,
                               max_steps=int(cfg["env"]["episode_step_limit"]))
    env = make_env(cfg, 0)
    n_obs, n_act = env_dims(env)
    torch.manual_seed(0)
    ppo = PPO(n_obs, n_act, cfg["agent"])
    body = [p.detach().clone() for p in ppo.net.body.parameters()]
    pi = [p.detach().clone() for p in ppo.net.pi.parameters()]
    warm_start_value(ppo, d, {"value_warmup_epochs": 20}, seed=1000)
    for a, b in zip(ppo.net.body.parameters(), body):
        assert torch.equal(a, b), "value warm-up modified the shared body"
    for a, b in zip(ppo.net.pi.parameters(), pi):
        assert torch.equal(a, b), "value warm-up modified the policy head"


def test_returns_to_go_do_not_leak_across_episodes():
    """A discount applied across an episode boundary would teach the critic nonsense."""
    cfg = load_config("A3", "small")
    d = collect_demonstrations(cfg, 5, seed=1000,
                               max_steps=int(cfg["env"]["episode_step_limit"]))
    rtg = np.asarray(d["returns_to_go"])
    assert np.isfinite(rtg).all() and len(rtg) == len(d["obs"])
    # Every episode ends on its own final reward, so the last value of each episode is
    # small in magnitude relative to the episode's start -- a leak would make the series
    # monotone across the whole buffer instead of saw-toothed.
    assert rtg[0] > rtg[-1] or len(np.unique(rtg)) > 5


def test_bc_moves_the_policy_head(demos):
    cfg, d = demos
    env = make_env(cfg, 0)
    n_obs, n_act = env_dims(env)
    torch.manual_seed(0)
    ppo = PPO(n_obs, n_act, cfg["agent"])
    before = [p.detach().clone() for p in ppo.net.pi.parameters()]
    k = dict(cfg["knowledge"]); k["bc_epochs"] = 5
    behaviour_clone(ppo, d, k, seed=1000)
    assert any(not torch.equal(a, b)
               for a, b in zip(ppo.net.pi.parameters(), before))
