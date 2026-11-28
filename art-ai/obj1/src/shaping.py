"""A2: potential-based reward shaping.

F(s, s') = gamma * Phi(s') - Phi(s)

Ng et al. [44] show this form leaves the optimal policy unchanged, which is why it is
the only shaping form used here -- an arbitrary bonus could make A2 "win" by optimising
a different problem from every other arm.

Two rules this module exists to guarantee:

  * Phi is computed from the agent's OBSERVATION only. A potential that peeked at
    simulator state would hand A2 information no other arm has.
  * The shaping term never reaches a reported metric. `step` returns both rewards
    separately and the PPO loop trains on `shaped` while logging `raw`.

SCOPE GUARD (guide section 3): Phi must not use CVSS or EPSS scores. Those belong to
Objective 4; using them here would confound the two experiments. The weights below are
expert-defined constants, not vulnerability scores.
"""

from __future__ import annotations

from typing import Any, Dict, Tuple

import numpy as np

from nasim.envs.host_vector import HostVector


class PotentialShaper:
    """Potential-based shaping over the agent's observation."""

    def __init__(self, knowledge: Dict[str, Any], gamma: float):
        pot = (knowledge or {}).get("potential", {}) or {}
        self.w_compromised = float(pot.get("w_compromised", 1.0))
        self.w_reachable = float(pot.get("w_reachable", 0.25))
        self.w_root = float(pot.get("w_root", 0.5))
        self.lam = float((knowledge or {}).get("lambda", 1.0))
        self.gamma = float(gamma)

        self.i_compromised = HostVector._compromised_idx
        self.i_reachable = HostVector._reachable_idx
        self.i_discovered = HostVector._discovered_idx
        self.i_access = HostVector._access_idx
        self.i_value = HostVector._value_idx

        self._prev_phi = 0.0

    def potential(self, obs_2d: np.ndarray) -> float:
        """Expert progress measure: how far along the attack looks, from the obs alone.

        The last row of a NASim observation is the auxiliary row (action success and
        error flags), not a host, so it is excluded.
        """
        obs = np.asarray(obs_2d, dtype=np.float64)
        hosts = obs[:-1]

        compromised = hosts[:, self.i_compromised] > 0
        values = hosts[:, self.i_value]
        # value-weighted count of compromised hosts; the +1 keeps a zero-value host
        # from contributing nothing, so progress is still registered
        phi = self.w_compromised * float(np.sum(compromised * (values + 1.0)))

        reachable_known = (hosts[:, self.i_reachable] > 0) | (hosts[:, self.i_discovered] > 0)
        phi += self.w_reachable * float(np.sum(reachable_known))

        phi += self.w_root * float(np.sum(hosts[:, self.i_access] >= 2))
        return phi

    def reset(self, obs_2d: np.ndarray) -> None:
        """Set Phi(s_0). Must be called on every env reset for the sum to telescope."""
        self._prev_phi = self.potential(obs_2d)

    def shape(self, next_obs_2d: np.ndarray, terminated: bool) -> float:
        """Return the shaping term for the transition into `next_obs_2d`.

        On a terminal transition the convention Phi(terminal) = 0 is used, which is what
        makes the discounted sum telescope to -Phi(s_0) over a completed episode. Without
        it, shaping would leak a constant into the return of every episode that ends in a
        goal state.
        """
        phi_next = 0.0 if terminated else self.potential(next_obs_2d)
        term = self.gamma * phi_next - self._prev_phi
        self._prev_phi = phi_next
        return self.lam * term


class NullShaper:
    """No shaping, same interface, so PPO keeps one code path for every arm."""

    def __init__(self, knowledge=None, gamma: float = 0.99):
        pass

    def potential(self, obs_2d) -> float:
        return 0.0

    def reset(self, obs_2d) -> None:
        pass

    def shape(self, next_obs_2d, terminated: bool) -> float:
        return 0.0


def make_shaper(cfg: Dict[str, Any]):
    knowledge = cfg.get("knowledge", {}) or {}
    gamma = float(cfg["agent"]["gamma"])
    if knowledge.get("kind") == "reward_shaping":
        return PotentialShaper(knowledge, gamma)
    return NullShaper(knowledge, gamma)
