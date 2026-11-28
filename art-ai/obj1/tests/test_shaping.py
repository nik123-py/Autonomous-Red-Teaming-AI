"""Pitfall checklist items 3 and 4: shaping telescopes and never reaches a metric."""

from __future__ import annotations

import numpy as np

from src.config import load_config
from src.env_utils import flatten_obs, make_env, make_mask
from src.shaping import NullShaper, PotentialShaper, make_shaper


def test_shaping_telescopes_over_an_episode():
    """Checklist item 4: sum of gamma^t * F_t equals -Phi(s_0) for a completed episode.

    Potential-based shaping with Phi(terminal) = 0 telescopes:
        sum_t gamma^t (gamma Phi(s_{t+1}) - Phi(s_t)) = -Phi(s_0)
    If this fails, the shaping term is adding real return and A2 is optimising a
    different objective from the other arms.
    """
    cfg = load_config("A2", "small")
    gamma = float(cfg["agent"]["gamma"])
    env = make_env(cfg, 0)
    shaper = make_shaper(cfg)
    assert isinstance(shaper, PotentialShaper)

    rng = np.random.default_rng(0)
    for ep_seed in (0, 1, 2):
        o, _ = env.reset(seed=ep_seed)
        shaper.reset(o)
        phi0 = shaper.potential(o)
        total, t, done = 0.0, 0, False
        while not done and t < int(cfg["env"]["episode_step_limit"]):
            a = int(rng.integers(env.action_space.n))
            o2, r, term, trunc, info = env.step(a)
            total += (gamma ** t) * shaper.shape(o2, bool(term))
            o = o2
            t += 1
            done = bool(term or trunc)
        if term:
            expected = -phi0 * float(cfg["knowledge"]["lambda"])
            assert abs(total - expected) < 1e-4, \
                f"shaping did not telescope: got {total}, expected {expected}"


def test_potential_uses_observation_only():
    """Phi must be a pure function of the observation tensor."""
    cfg = load_config("A2", "small")
    env = make_env(cfg, 0)
    shaper = make_shaper(cfg)
    o, _ = env.reset(seed=0)
    a = shaper.potential(o)
    b = shaper.potential(np.array(o, copy=True))
    assert a == b


def test_potential_rises_with_progress():
    """A compromised host must score higher than none, or Phi is not a progress measure."""
    cfg = load_config("A2", "small")
    env = make_env(cfg, 0)
    shaper = make_shaper(cfg)
    o, _ = env.reset(seed=0)
    base = shaper.potential(o)
    from nasim.envs.host_vector import HostVector
    o2 = np.array(o, copy=True)
    o2[0, HostVector._compromised_idx] = 1.0
    assert shaper.potential(o2) > base


def test_other_arms_get_no_shaping():
    """Checklist item 3, half one: only A2 shapes at all."""
    for arm in ("A0", "A1", "A3"):
        cfg = load_config(arm, "small")
        assert isinstance(make_shaper(cfg), NullShaper), arm


def test_evaluation_ignores_shaping():
    """Checklist item 3, half two: evaluate() scores the unshaped reward.

    Run the same policy through evaluate() with the A2 config and with the A0 config.
    The shaping term must not appear in the reported return, so a fixed-seed policy
    must produce the same eval_return under both -- the only difference between those
    configs is the knowledge block.
    """
    import torch
    from src.ppo import PPO
    from src.runner import eval_episode_seeds, evaluate
    from src.env_utils import env_dims

    cfg_a2 = load_config("A2", "small")
    cfg_a0 = load_config("A0", "small")
    env = make_env(cfg_a0, 0)
    n_obs, n_act = env_dims(env)

    torch.manual_seed(7)
    ppo = PPO(n_obs, n_act, cfg_a0["agent"])
    state = {k: v.clone() for k, v in ppo.net.state_dict().items()}

    seeds = eval_episode_seeds(cfg_a0)[:5]
    max_steps = int(cfg_a0["env"]["episode_step_limit"])

    torch.manual_seed(123)
    r_a0 = evaluate(ppo, cfg_a0, make_mask(env, cfg_a0), seeds, max_steps)
    ppo.net.load_state_dict(state)
    torch.manual_seed(123)
    r_a2 = evaluate(ppo, cfg_a2, make_mask(env, cfg_a2), seeds, max_steps)

    assert abs(r_a0["eval_return"] - r_a2["eval_return"]) < 1e-6, \
        f"shaping leaked into the reported return: {r_a0['eval_return']} vs {r_a2['eval_return']}"
