"""Pitfall checklist items 1 and 2: the mask is correct, consistent and leak-free."""

from __future__ import annotations

import numpy as np
import torch

from src.config import load_config
from src.env_utils import ActionMask, NullMask, flatten_obs, make_env, make_mask
from src.ppo import PPO, NEG, RolloutBuffer


def _setup(arm="A1", scenario="small", seed=0):
    cfg = load_config(arm, scenario)
    env = make_env(cfg, seed)
    return cfg, env


def test_masked_actions_have_zero_probability():
    """Checklist item 1a: masked actions get probability zero in the ROLLOUT."""
    cfg, env = _setup()
    mb = make_mask(env, cfg)
    ppo = PPO(*_dims(env), cfg["agent"])
    o, _ = env.reset(seed=0)
    mask = mb.build(o)
    assert not mask.all(), "mask should exclude something in the initial state"

    obs_t = torch.as_tensor(flatten_obs(o)).unsqueeze(0)
    mask_t = torch.as_tensor(mask).unsqueeze(0)
    probs = ppo.net.dist(obs_t, mask_t).probs.detach().numpy()[0]

    assert np.allclose(probs[~mask], 0.0), f"masked actions had probability {probs[~mask]}"
    assert abs(probs.sum() - 1.0) < 1e-5
    # and sampling never selects a masked action
    for _ in range(200):
        a, _, _ = ppo.act(flatten_obs(o), mask)
        assert mask[a], f"sampled masked action {a}"


def test_mask_applied_identically_in_update():
    """Checklist item 1b: the UPDATE re-applies the same mask the rollout used.

    If the update recomputed log-probabilities from unmasked logits, the PPO ratio would
    be wrong. We assert the update path and the rollout path produce identical
    log-probabilities for the stored (obs, mask, action) triples.
    """
    cfg, env = _setup()
    mb = make_mask(env, cfg)
    n_obs, n_act = _dims(env)
    ppo = PPO(n_obs, n_act, cfg["agent"])
    buf = RolloutBuffer(32, n_obs, n_act)

    o, _ = env.reset(seed=0)
    mb.reset()
    for _ in range(32):
        mask = mb.build(o)
        flat = flatten_obs(o)
        a, lp, v = ppo.act(flat, mask)
        o2, r, term, trunc, info = env.step(a)
        mb.record(a, info)
        buf.add(flat, mask, a, lp, r, v, float(term or trunc))
        o = o2
        if term or trunc:
            o, _ = env.reset()
            mb.reset()

    n = buf.ptr
    obs_t = torch.as_tensor(buf.obs[:n])
    masks_t = torch.as_tensor(buf.masks[:n], dtype=torch.bool)
    acts_t = torch.as_tensor(buf.actions[:n])

    recomputed = ppo.net.dist(obs_t, masks_t).log_prob(acts_t).detach().numpy()
    stored = buf.logprobs[:n]
    assert np.allclose(recomputed, stored, atol=1e-5), \
        "update-time log-probs differ from rollout log-probs -> PPO ratio would be wrong"

    # And the ratio at the first epoch must be exactly 1 for every stored sample.
    ratio = np.exp(recomputed - stored)
    assert np.allclose(ratio, 1.0, atol=1e-4), f"initial PPO ratio != 1: {ratio.min()}..{ratio.max()}"

    # Sanity: dropping the mask in the update WOULD change the log-probs, so the test
    # above is actually testing something.
    unmasked = ppo.net.dist(obs_t, None).log_prob(acts_t).detach().numpy()
    assert not np.allclose(unmasked, stored, atol=1e-3), \
        "masked and unmasked log-probs identical -- the mask is not doing anything"


def test_mask_uses_only_observable_state():
    """Checklist item 2: no leakage of hidden simulator state.

    An undiscovered host must look identical to the mask regardless of what is really
    on it, so two envs whose hidden state differs but whose observation is the same must
    produce the same mask.
    """
    cfg, env_a = _setup(seed=1)
    _, env_b = _setup(seed=99999)       # different hidden network
    ma, mb_ = make_mask(env_a, cfg), make_mask(env_b, cfg)
    oa, _ = env_a.reset(seed=1)
    ob, _ = env_b.reset(seed=99999)
    if np.allclose(np.asarray(oa), np.asarray(ob)):
        assert np.array_equal(ma.build(oa), mb_.build(ob)), \
            "identical observations produced different masks -> mask reads hidden state"


def test_initial_mask_blocks_unreachable_hosts():
    """At reset only the entry host is reachable, so most actions must be masked."""
    cfg, env = _setup()
    mb = make_mask(env, cfg)
    o, _ = env.reset(seed=0)
    mask = mb.build(o)
    n_allowed = int(mask.sum())
    assert 0 < n_allowed < mask.size, f"{n_allowed}/{mask.size} actions allowed at reset"


def test_redundant_scan_masked_after_success():
    """A scan the agent has already resolved is removed from its choices."""
    cfg, env = _setup()
    mb = make_mask(env, cfg)
    o, _ = env.reset(seed=0)
    mask = mb.build(o)
    scan = next(i for i in range(mb.n_actions)
                if mb.act_type[i] in ActionMask.SCAN_TYPES and mask[i])
    _, _, _, _, info = env.step(scan)
    mb.record(scan, info)
    assert not mb.build(o)[scan], "resolved scan still selectable"


def test_null_mask_allows_everything():
    """A0/A2/A3 must run the identical code path with nothing masked."""
    cfg = load_config("A0", "small")
    env = make_env(cfg, 0)
    mb = make_mask(env, cfg)
    assert isinstance(mb, NullMask)
    o, _ = env.reset(seed=0)
    assert mb.build(o).all()


def _dims(env):
    from src.env_utils import env_dims
    return env_dims(env)
