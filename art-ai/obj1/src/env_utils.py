"""NASim environment construction and the observation-only action mask.

Two things here matter for the validity of the whole experiment:

1. The observation the policy sees is the PARTIAL observation, flattened. We ask NASim
   for `flat_obs=False` so we also keep the 2D (hosts x features) view, which is what
   the mask reads. Nothing reads `env.unwrapped.current_state`.

2. "Invalid action" is defined precisely, because it is a reported metric. NASim always
   executes the chosen action and reports the outcome, so we count an action as invalid
   when the simulator rejects it structurally -- a connection error (target not
   reachable) or a permission error (insufficient access). We deliberately do NOT count
   `undefined_error`: that is a stochastic exploit failure, i.e. a legitimate attempt
   that happened not to work, which masking cannot and should not prevent.
"""

from __future__ import annotations

from typing import Any, Dict, List, Tuple

import numpy as np

try:
    import nasim
    from nasim.envs.host_vector import HostVector
except Exception as exc:  # pragma: no cover
    raise ImportError("nasim is required: pip install -r obj1/requirements.txt") from exc


def make_env(cfg: Dict[str, Any], seed: int):
    """Build the NASim env exactly as the shared config specifies."""
    env_cfg = cfg["env"]
    env = nasim.make_benchmark(
        cfg["scenario"]["name"],
        seed=seed,
        fully_obs=env_cfg["fully_obs"],
        flat_actions=env_cfg["flat_actions"],
        flat_obs=env_cfg["flat_obs"],
    )
    return env


def env_dims(env) -> Tuple[int, int]:
    """(flattened observation size, number of discrete actions)."""
    obs_shape = env.observation_space.shape
    n_obs = int(np.prod(obs_shape))
    return n_obs, int(env.action_space.n)


def flatten_obs(obs_2d: np.ndarray) -> np.ndarray:
    """Flatten the 2D observation to the vector the network consumes.

    This returns a COPY, deliberately. `BeliefTracker` updates its belief array in
    place, so `ravel()` on it would hand back a view: anything that STORED the result
    would later find it had silently changed to the belief's latest value. That bug
    cost us A3 -- `collect_demonstrations` appended views, so all 5,001 recorded expert
    observations collapsed to 8 distinct rows (each episode's final belief, repeated),
    and behaviour cloning sat at the majority-class accuracy of 6% no matter how long
    it trained. The rollout buffer copies into preallocated storage so it was never
    affected, which is exactly why the bug was invisible in A0 and A1.

    The copy is 207 floats per step. It is not worth optimising away.
    """
    return np.array(obs_2d, dtype=np.float32).ravel()


def is_invalid(info: Dict[str, Any]) -> bool:
    """Structural rejection by the simulator (see module docstring)."""
    return bool(info.get("connection_error", False) or info.get("permission_error", False))


class BeliefTracker:
    """Accumulates the agent's own observations into a belief state.

    WHY THIS EXISTS (deviation from the guide, recorded in README.md).
    NASim's partial observation is per-action, not cumulative: `get_observation` returns
    only what the chosen action revealed. A failed exploit returns an observation in
    which every host row is zero, so the previous step's "host 0 is reachable" is gone.

    Consequences if the raw observation were used directly:
      * the policy would be near-blind, and every arm would look equally bad, so the
        comparison would measure nothing;
      * the A1 mask would mask every action (nothing appears reachable) and fall back to
        all-True, silently turning A1 into A0.

    So the agent maintains its own belief, which is standard for POMDP work on NASim.
    This adds no information the agent was not given: the belief is a running maximum
    over observations the simulator already returned. Nothing reads `current_state`.

    Host rows accumulate element-wise maximum (compromised / reachable / discovered /
    access / service and OS bits only ever turn on). The auxiliary row is NOT
    accumulated -- it carries the latest action's success and error flags, which are
    about the last action and would be meaningless as a running maximum.
    """

    def __init__(self, obs_shape):
        self.shape = tuple(obs_shape)
        self.belief = np.zeros(self.shape, dtype=np.float32)

    def reset(self, obs_2d: np.ndarray) -> np.ndarray:
        self.belief = np.array(obs_2d, dtype=np.float32, copy=True)
        return self.belief

    def update(self, obs_2d: np.ndarray) -> np.ndarray:
        obs = np.asarray(obs_2d, dtype=np.float32)
        self.belief[:-1] = np.maximum(self.belief[:-1], obs[:-1])
        self.belief[-1] = obs[-1]          # aux row: latest outcome, not a maximum
        return self.belief


class ActionMask:
    """A1's mask: which actions could possibly help, given only what the agent knows.

    Implements the three categories in Li and Wu [9]:
      * target not yet discovered or not reachable      -> mask every action on it
      * host already at the access level sought          -> mask that escalation/exploit
      * a scan whose result the agent already has        -> mask that scan

    Information sources, all agent-side:
      * the agent's own partial observation tensor (reachable / access / compromised bits)
      * the agent's memory of which actions it has already run this episode

    The second is the agent's own action history, not simulator state. It is needed for
    the redundant-scan rule because a scan of a host with no services and an unscanned
    host look identical in the observation -- so the observation alone cannot express
    "I already did this".
    """

    # NASim action classes, resolved by name so we do not import private symbols.
    SCAN_TYPES = ("ServiceScan", "OSScan", "SubnetScan", "ProcessScan")
    NEEDS_ACCESS = ("SubnetScan", "ProcessScan", "PrivilegeEscalation")

    def __init__(self, env, knowledge: Dict[str, Any]):
        self.n_actions = int(env.action_space.n)
        self.address_space: List[Tuple[int, int]] = list(env.unwrapped.scenario.address_space)
        self.row_of = {addr: i for i, addr in enumerate(self.address_space)}

        # Per-action static facts: its type and which observation row it targets.
        space = env.action_space
        self.act_type: List[str] = []
        self.act_row: List[int] = []
        for i in range(self.n_actions):
            a = space.get_action(i)
            self.act_type.append(type(a).__name__)
            self.act_row.append(self.row_of[a.target])

        # Observation feature indices, read from NASim rather than hardcoded.
        self.i_compromised = HostVector._compromised_idx
        self.i_reachable = HostVector._reachable_idx
        self.i_discovered = HostVector._discovered_idx
        self.i_access = HostVector._access_idx

        self.cfg = knowledge or {}
        self.mask_undiscovered = bool(self.cfg.get("mask_undiscovered", True))
        self.mask_already_owned = bool(self.cfg.get("mask_already_owned", True))
        self.mask_redundant_scans = bool(self.cfg.get("mask_redundant_scans", True))

        self.fallback_count = 0
        self.reset()

    def reset(self) -> None:
        """Clear the per-episode action memory. Call on every env reset."""
        self._done_scans: set = set()

    def record(self, action: int, info: Dict[str, Any]) -> None:
        """Remember a scan the agent has already resolved, so it is not repeated.

        Only a scan that actually reached the host (no connection/permission error)
        counts as resolved -- a scan that was refused tells the agent nothing, so
        masking it afterwards would hide a still-useful action.
        """
        if self.act_type[action] in self.SCAN_TYPES and not is_invalid(info):
            self._done_scans.add(action)

    def build(self, obs_2d: np.ndarray) -> np.ndarray:
        """Return a boolean mask over actions. True = selectable."""
        obs = np.asarray(obs_2d)
        mask = np.ones(self.n_actions, dtype=bool)

        for i in range(self.n_actions):
            row = obs[self.act_row[i]]
            kind = self.act_type[i]
            reachable = row[self.i_reachable] > 0
            discovered = row[self.i_discovered] > 0
            access = float(row[self.i_access])
            compromised = row[self.i_compromised] > 0

            # (1) nothing to do on a host the agent has neither reached nor discovered
            if self.mask_undiscovered and not (reachable or discovered):
                mask[i] = False
                continue

            # (2a) actions that require a foothold on the target
            if self.mask_already_owned and kind in self.NEEDS_ACCESS and access <= 0:
                mask[i] = False
                continue

            # (2b) no point exploiting a host already compromised
            if self.mask_already_owned and kind == "Exploit" and compromised:
                mask[i] = False
                continue

            # (2c) no point escalating a host already at the maximum access level
            if self.mask_already_owned and kind == "PrivilegeEscalation" and access >= 2:
                mask[i] = False
                continue

            # (3) a scan the agent has already resolved this episode
            if self.mask_redundant_scans and i in self._done_scans:
                mask[i] = False
                continue

        if not mask.any():
            # Never hand the policy an all-masked state: softmax over all -inf is NaN.
            # This should be unreachable (a compromised host always has some action), so
            # we count it and the runner logs it rather than failing silently.
            self.fallback_count += 1
            mask[:] = True
        return mask


class NullMask:
    """The no-masking case, as the same interface so PPO has ONE code path.

    A0/A2/A3 run through identical code to A1 with an all-True mask, so masking cannot
    accidentally change anything else about the algorithm.
    """

    def __init__(self, env, knowledge=None):
        self.n_actions = int(env.action_space.n)
        self.fallback_count = 0

    def reset(self) -> None:
        pass

    def record(self, action: int, info: Dict[str, Any]) -> None:
        pass

    def build(self, obs_2d: np.ndarray) -> np.ndarray:
        return np.ones(self.n_actions, dtype=bool)


def make_mask(env, cfg: Dict[str, Any]):
    """A1/A4 get a real mask; every other arm gets the all-True mask."""
    knowledge = cfg.get("knowledge", {}) or {}
    if knowledge.get("kind") in ("action_mask", "mask_plus_demos"):
        return ActionMask(env, knowledge)
    return NullMask(env, knowledge)
