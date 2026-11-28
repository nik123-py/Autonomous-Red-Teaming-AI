"""PPO with optional action masking -- ONE implementation shared by every arm.

Why a single implementation rather than swapping in a masking-capable algorithm for A1:
the comparison is only about the knowledge component, so the algorithm must be
byte-for-byte the same. A0/A2/A3 run this exact code with an all-True mask.

THE CRITICAL DETAIL (guide section 4, pitfall 1). The mask used to sample an action
during the rollout is STORED in the buffer and re-applied when the update recomputes
log-probabilities. If the update recomputed them from unmasked logits, the PPO
probability ratio would compare two different distributions and training would quietly
degrade. tests/test_masking.py asserts both halves of this.
"""

from __future__ import annotations

import time
from typing import Any, Dict, List, Optional

import numpy as np
import torch
import torch.nn as nn
from torch.distributions import Categorical

NEG = -1e8  # masked logit; -inf would make entropy NaN


class RunningMeanStd:
    """Running mean/variance of the value targets (Welford, batched).

    Why the critic needs this. NASim returns-to-go here average about +124, and the
    value head starts at ~0. Adam moves a parameter by roughly its learning rate per
    step, so at lr 3e-4 the head needs on the order of 400,000 steps just to travel
    that distance -- against the ~2,300 minibatch steps a whole 150,000-step run
    performs. Measured directly: 100 epochs of supervised warm-up moved the critic's
    MSE only from 16,514 to 13,681, when simply predicting the mean would give 1,138.
    The critic was therefore pinned near zero in EVERY arm, advantages were effectively
    raw returns, and PPO lost its entire variance-reduction mechanism.

    Standardising the target fixes this without a magic constant and adapts to both
    scenarios. The statistics are part of the shared agent, so every arm gets the
    identical mechanism.
    """

    __slots__ = ("mean", "var", "count")

    def __init__(self) -> None:
        self.mean = 0.0
        self.var = 1.0
        self.count = 1e-4

    def update(self, x: np.ndarray) -> None:
        x = np.asarray(x, dtype=np.float64)
        if x.size == 0:
            return
        bm, bv, bc = float(x.mean()), float(x.var()), float(x.size)
        delta = bm - self.mean
        tot = self.count + bc
        self.mean += delta * bc / tot
        m_a = self.var * self.count
        m_b = bv * bc
        self.var = (m_a + m_b + delta * delta * self.count * bc / tot) / tot
        self.count = tot

    @property
    def std(self) -> float:
        return float(np.sqrt(self.var) + 1e-8)

    def normalize(self, x):
        return (x - self.mean) / self.std

    def denormalize(self, x):
        return x * self.std + self.mean


def _mlp(n_in: int, hidden, activation: str) -> (nn.Sequential, int):
    act = {"tanh": nn.Tanh, "relu": nn.ReLU}[activation]
    layers: List[nn.Module] = []
    last = n_in
    for h in hidden:
        layers += [nn.Linear(last, h), act()]
        last = h
    return nn.Sequential(*layers), last


class ActorCritic(nn.Module):
    """Actor and critic with SEPARATE trunks.

    They used to share one body, and that quietly broke A3. NASim returns are of
    magnitude ~150, so the value loss arrives at ~3,150 while the policy loss is ~0.08 --
    a ratio near 19,000 to 1. Back-propagated through a shared trunk, the critic's
    gradient simply overwrites whatever representation the policy had. For A0 and A2
    that costs nothing visible, because their trunk is random to begin with; for A3,
    whose trunk has just been behaviour-cloned to expert level, it destroyed the clone
    in a SINGLE update -- measured mean return fell from +141.3 to -164.3 across
    update 0, and evaluation success from 100% to 0% within 10,000 steps.

    Separate trunks remove the interference instead of trying to balance it, and they
    need no running statistics (a value-normaliser would add hidden state that differs
    per arm). The cost is one extra 64x64 MLP. Every arm gets the identical
    architecture, so this is a property of the shared agent, not of any knowledge
    component.
    """

    def __init__(self, n_obs: int, n_actions: int, hidden=(64, 64), activation="tanh"):
        super().__init__()
        self.body, last_pi = _mlp(n_obs, hidden, activation)      # actor trunk
        self.vbody, last_v = _mlp(n_obs, hidden, activation)      # critic trunk
        self.pi = nn.Linear(last_pi, n_actions)
        self.v = nn.Linear(last_v, 1)

    def policy_logits(self, obs: torch.Tensor) -> torch.Tensor:
        return self.pi(self.body(obs))

    def value_only(self, obs: torch.Tensor) -> torch.Tensor:
        return self.v(self.vbody(obs)).squeeze(-1)

    def forward(self, obs: torch.Tensor):
        return self.policy_logits(obs), self.value_only(obs)

    def dist(self, obs: torch.Tensor, mask: Optional[torch.Tensor]) -> Categorical:
        """Build the action distribution, applying the mask if one is given.

        This is the ONLY place a distribution is constructed, so the rollout and the
        update cannot diverge in how masking is applied.
        """
        logits = self.policy_logits(obs)
        if mask is not None:
            logits = logits.masked_fill(~mask, NEG)
        return Categorical(logits=logits)


class RolloutBuffer:
    def __init__(self, size: int, n_obs: int, n_actions: int):
        self.obs = np.zeros((size, n_obs), dtype=np.float32)
        self.masks = np.ones((size, n_actions), dtype=bool)
        self.actions = np.zeros(size, dtype=np.int64)
        self.logprobs = np.zeros(size, dtype=np.float32)
        self.rewards = np.zeros(size, dtype=np.float32)   # SHAPED (training signal)
        self.values = np.zeros(size, dtype=np.float32)
        self.dones = np.zeros(size, dtype=np.float32)
        self.ptr = 0
        self.size = size

    def add(self, obs, mask, action, logprob, reward, value, done):
        i = self.ptr
        self.obs[i] = obs
        self.masks[i] = mask
        self.actions[i] = action
        self.logprobs[i] = logprob
        self.rewards[i] = reward
        self.values[i] = value
        self.dones[i] = done
        self.ptr += 1

    def full(self) -> bool:
        return self.ptr >= self.size

    def reset(self) -> None:
        self.ptr = 0


def compute_gae(rewards, values, dones, last_value, gamma, lam):
    n = len(rewards)
    adv = np.zeros(n, dtype=np.float32)
    gae = 0.0
    for t in reversed(range(n)):
        next_v = last_value if t == n - 1 else values[t + 1]
        nonterminal = 1.0 - dones[t]
        delta = rewards[t] + gamma * next_v * nonterminal - values[t]
        gae = delta + gamma * lam * nonterminal * gae
        adv[t] = gae
    return adv, adv + values


class PPO:
    def __init__(self, n_obs: int, n_actions: int, agent_cfg: Dict[str, Any], device="cpu"):
        self.cfg = agent_cfg
        self.device = torch.device(device)
        self.net = ActorCritic(
            n_obs, n_actions,
            hidden=tuple(agent_cfg["hidden_sizes"]),
            activation=agent_cfg["activation"],
        ).to(self.device)
        self.opt = torch.optim.Adam(self.net.parameters(), lr=float(agent_cfg["learning_rate"]))
        self.gamma = float(agent_cfg["gamma"])
        self.lam = float(agent_cfg["gae_lambda"])
        self.clip = float(agent_cfg["clip_range"])
        self.epochs = int(agent_cfg["ppo_epochs"])
        self.batch_size = int(agent_cfg["batch_size"])
        self.vf_coef = float(agent_cfg["value_coef"])
        self.ent_coef = float(agent_cfg["entropy_coef"])
        self.max_grad_norm = float(agent_cfg["max_grad_norm"])
        # Value targets are standardised by these running statistics; `act` and `value`
        # de-standardise so GAE always sees returns in the environment's own units.
        self.ret_rms = RunningMeanStd()

    @torch.no_grad()
    def act(self, obs: np.ndarray, mask: np.ndarray):
        o = torch.as_tensor(obs, dtype=torch.float32, device=self.device).unsqueeze(0)
        m = torch.as_tensor(mask, dtype=torch.bool, device=self.device).unsqueeze(0)
        d = self.net.dist(o, m)
        a = d.sample()
        v = self.net.value_only(o)
        return (int(a.item()), float(d.log_prob(a).item()),
                float(self.ret_rms.denormalize(v.item())))

    @torch.no_grad()
    def value(self, obs: np.ndarray) -> float:
        o = torch.as_tensor(obs, dtype=torch.float32, device=self.device).unsqueeze(0)
        v = self.net.value_only(o)
        return float(self.ret_rms.denormalize(v.item()))

    def update(self, buf: RolloutBuffer, last_value: float) -> Dict[str, float]:
        n = buf.ptr
        adv, ret = compute_gae(
            buf.rewards[:n], buf.values[:n], buf.dones[:n], last_value, self.gamma, self.lam
        )
        adv = (adv - adv.mean()) / (adv.std() + 1e-8)

        # The critic predicts a STANDARDISED return; see RunningMeanStd. Statistics are
        # updated before the targets are formed so the scale tracks the current policy.
        self.ret_rms.update(ret)
        ret = self.ret_rms.normalize(ret)

        obs = torch.as_tensor(buf.obs[:n], device=self.device)
        # The stored mask -- the same one used to sample each action.
        masks = torch.as_tensor(buf.masks[:n], dtype=torch.bool, device=self.device)
        actions = torch.as_tensor(buf.actions[:n], device=self.device)
        old_lp = torch.as_tensor(buf.logprobs[:n], device=self.device)
        adv_t = torch.as_tensor(adv, device=self.device)
        ret_t = torch.as_tensor(ret, device=self.device)

        idx = np.arange(n)
        stats = {"policy_loss": 0.0, "value_loss": 0.0, "entropy": 0.0, "n_updates": 0}
        for _ in range(self.epochs):
            np.random.shuffle(idx)
            for start in range(0, n, self.batch_size):
                b = idx[start:start + self.batch_size]
                if len(b) < 2:
                    continue
                bt = torch.as_tensor(b, device=self.device)
                d = self.net.dist(obs[bt], masks[bt])   # <-- stored mask re-applied here
                lp = d.log_prob(actions[bt])
                ratio = torch.exp(lp - old_lp[bt])
                a_b = adv_t[bt]
                p_loss = -torch.min(
                    ratio * a_b,
                    torch.clamp(ratio, 1 - self.clip, 1 + self.clip) * a_b,
                ).mean()
                v = self.net.value_only(obs[bt])
                v_loss = ((v - ret_t[bt]) ** 2).mean()
                ent = d.entropy().mean()
                loss = p_loss + self.vf_coef * v_loss - self.ent_coef * ent

                self.opt.zero_grad()
                loss.backward()
                nn.utils.clip_grad_norm_(self.net.parameters(), self.max_grad_norm)
                self.opt.step()

                stats["policy_loss"] += float(p_loss.item())
                stats["value_loss"] += float(v_loss.item())
                stats["entropy"] += float(ent.item())
                stats["n_updates"] += 1

        k = max(1, stats["n_updates"])
        return {kk: (vv / k if kk != "n_updates" else vv) for kk, vv in stats.items()}
